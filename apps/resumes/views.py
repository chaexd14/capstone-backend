import base64
import hashlib
import logging
import os
import ipaddress
import uuid
from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.http import FileResponse
from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from apps.accounts.models import record_security_event
from apps.resumes.models import (
    ApplicantResume,
    MAX_SAVED_RESUMES_PER_APPLICANT,
    ProcessingStatus,
    Resume,
)
from apps.resumes.serializers import (
    ApplicantProfileResumeCreateSerializer,
    ApplicantProfileResumeSerializer,
    ApplicantProfileResumeUpdateSerializer,
    ResumeSerializer,
    ApplicantResumeSerializer,
    RecruiterResumeSerializer,
)
from apps.resumes.tasks import cache_resume_payload, enqueue_profile_resume_processing
from apps.resumes.upload_limits import ResumePayloadTooLarge, ResumeUploadLimit
from config.permissions import (
    IsApplicant, IsResumeOwnerOrRecruiter, is_recruiter, scope_recruiter_records,
)

logger = logging.getLogger(__name__)
audit_logger = logging.getLogger('security.audit')


def _parse_ip(ip_str):
    if not ip_str:
        return None
    cleaned = str(ip_str).strip()
    if not cleaned:
        return None
    if ':' in cleaned and not cleaned.startswith('['):
        if cleaned.count(':') == 1:
            cleaned = cleaned.split(':')[0]
    elif cleaned.startswith('[') and ']' in cleaned:
        cleaned = cleaned[1:cleaned.index(']')]
    try:
        return ipaddress.ip_address(cleaned)
    except (ValueError, TypeError):
        return None


def _is_ip_in_trusted_list(ip_obj, trusted_list):
    if not ip_obj or not trusted_list:
        return False
    for entry in trusted_list:
        try:
            network = ipaddress.ip_network(str(entry).strip(), strict=False)
            if ip_obj in network:
                return True
        except (ValueError, TypeError):
            continue
    return False


def get_trusted_client_ip(request):
    """
    Safely resolves the true client IP using secure right-to-left traversal of X-Forwarded-For.
    Only trusts X-Forwarded-For if REMOTE_ADDR matches an explicitly configured trusted proxy
    IP address or CIDR range. Prevents IP spoofing where untrusted clients prepend fake IPs.
    """
    remote_addr_str = request.META.get('REMOTE_ADDR', '').strip()
    remote_ip = _parse_ip(remote_addr_str)
    trusted_proxies = getattr(settings, 'TRUSTED_PROXY_IPS', ['127.0.0.1', '::1'])

    if not remote_ip or not _is_ip_in_trusted_list(remote_ip, trusted_proxies):
        return remote_addr_str

    x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR', '')
    if not x_forwarded_for:
        return remote_addr_str

    parts = [p.strip() for p in x_forwarded_for.split(',') if p.strip()]
    if not parts:
        return remote_addr_str

    # Walk from rightmost upstream proxy backwards to find the first untrusted IP
    resolved_ip = parts[-1]
    for part in reversed(parts):
        ip_obj = _parse_ip(part)
        if not ip_obj:
            resolved_ip = part
            break
        if not _is_ip_in_trusted_list(ip_obj, trusted_proxies):
            resolved_ip = str(ip_obj)
            break
        resolved_ip = str(ip_obj)

    return resolved_ip


class ResumeViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = ResumeSerializer
    permission_classes = [IsResumeOwnerOrRecruiter]

    def get_serializer_class(self):
        user = getattr(self.request, 'user', None)
        if not user or not user.is_authenticated:
            return ApplicantResumeSerializer
        if is_recruiter(user):
            return RecruiterResumeSerializer
        return ApplicantResumeSerializer

    def get_permissions(self):
        return [IsAuthenticated(), IsResumeOwnerOrRecruiter()]

    def get_queryset(self):
        user = self.request.user
        queryset = Resume.objects.select_related('application').all()

        if not user or not user.is_authenticated:
            return queryset.none()

        if is_recruiter(user):
            return scope_recruiter_records(queryset, user, 'application__job__company_id')

        # Applicants are strictly restricted to their own resumes
        user_uuid = getattr(user, 'supabase_id', str(user.username))
        return queryset.filter(application__user_id=user_uuid)

    @action(detail=True, methods=['get'])
    def download(self, request, pk=None):
        resume = self.get_object()
        user = request.user
        user_identifier = getattr(user, 'supabase_id', str(getattr(user, 'username', 'anonymous')))
        user_role = getattr(user, 'role', 'authenticated_user')
        app_id = getattr(resume, 'application_id', None)
        client_ip = get_trusted_client_ip(request)

        if not resume.file:
            try:
                audit_logger.warning(
                    f"[AUDIT:RESUME_DOWNLOAD] user_id={user_identifier} role={user_role} "
                    f"resume_id={resume.id} application_id={app_id} outcome=FILE_PURGED"
                )
            except Exception as log_err:
                logger.error("Audit logger failure on purged resume download: %s", type(log_err).__name__)

            return Response(
                {'error': 'Resume file has been deleted or purged in accordance with candidate data privacy policy.'},
                status=status.HTTP_410_GONE
            )

        if settings.REQUIRE_RESUME_SCAN and not resume.scan_passed:
            return Response(
                {'error': 'This resume has not passed upload security checks.'},
                status=status.HTTP_409_CONFLICT,
            )

        try:
            file = resume.file.open('rb')
            try:
                response = FileResponse(
                    file, as_attachment=True, filename=resume.original_filename,
                    content_type='application/octet-stream',
                )
            except Exception:
                file.close()
                raise
        except FileNotFoundError:
            return Response({'error': 'Resume file is unavailable.'}, status=status.HTTP_404_NOT_FOUND)
        except Exception as exc:
            logger.error("Unable to open resume_id=%s: error_type=%s", resume.id, type(exc).__name__)
            return Response(
                {'error': 'An internal storage error occurred while preparing your file download. Please try again later.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        try:
            record_security_event(user, 'resume.download', resume.pk, application_id=app_id)
        except Exception:
            response.close()
            raise

        try:
            audit_logger.info(
                f"[AUDIT:RESUME_DOWNLOAD] user_id={user_identifier} role={user_role} "
                f"resume_id={resume.id} application_id={app_id} outcome=FILE_PREPARED "
                f"client_ip={client_ip}"
            )
        except Exception as log_err:
            logger.error("Audit logger failure on resume download: %s", type(log_err).__name__)

        response['Referrer-Policy'] = 'no-referrer'
        response['X-Content-Type-Options'] = 'nosniff'
        return response

    @action(detail=True, methods=['get'])
    def preview(self, request, pk=None):
        """
        Renders an authenticated, CSP-safe document preview for recruiter/owner inspection.
        For PDF resumes, renders up to 10 pages at 150 DPI into base64 PNG data URLs
        via PyMuPDF so the frontend can display crisp page sheets using standard <img>
        tags (avoiding browser <iframe> / <embed> CSP blocks).
        """
        resume = self.get_object()
        user = request.user
        user_identifier = getattr(user, 'supabase_id', str(getattr(user, 'username', 'anonymous')))
        user_role = getattr(user, 'role', 'authenticated_user')
        app_id = getattr(resume, 'application_id', None)
        client_ip = get_trusted_client_ip(request)

        if not resume.file:
            return Response(
                {'error': 'Resume file has been deleted or purged in accordance with candidate data privacy policy.'},
                status=status.HTTP_410_GONE,
            )

        if settings.REQUIRE_RESUME_SCAN and not resume.scan_passed:
            return Response(
                {'error': 'This resume has not passed upload security checks.'},
                status=status.HTTP_409_CONFLICT,
            )

        filename = (resume.original_filename or resume.file.name or '').lower()
        _, ext = os.path.splitext(filename)
        ext = ext.lstrip('.') or 'pdf'

        if ext != 'pdf':
            record_security_event(user, 'resume.preview', resume.pk, application_id=app_id)
            return Response({
                'format': ext,
                'page_count': 1,
                'rendered_pages': 0,
                'pages': [],
            })

        max_preview_bytes = 10 * 1024 * 1024
        max_preview_pages = 10
        cache_version = (
            resume.processed_at.isoformat()
            if resume.processed_at
            else (resume.uploaded_at.isoformat() if resume.uploaded_at else '0')
        )
        preview_cache_key = f'resume-preview:v1:{resume.pk}:{cache_version}'
        cached_payload = cache.get(preview_cache_key)
        if cached_payload is not None:
            record_security_event(user, 'resume.preview', resume.pk, application_id=app_id)
            try:
                audit_logger.info(
                    f"[AUDIT:RESUME_PREVIEW] user_id={user_identifier} role={user_role} "
                    f"resume_id={resume.id} application_id={app_id} pages={cached_payload.get('rendered_pages', 0)} "
                    f"client_ip={client_ip} cache=hit"
                )
            except Exception as log_err:
                logger.error("Audit logger failure on resume preview: %s", type(log_err).__name__)
            return Response(cached_payload)

        try:
            with resume.file.open('rb') as file_obj:
                pdf_bytes = file_obj.read(max_preview_bytes + 1)
        except FileNotFoundError:
            return Response({'error': 'Resume file is unavailable.'}, status=status.HTTP_404_NOT_FOUND)
        except Exception as exc:
            logger.error("Unable to open resume_id=%s for preview: error_type=%s", resume.id, type(exc).__name__)
            return Response(
                {'error': 'Unable to read resume file for preview.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        if len(pdf_bytes) > max_preview_bytes:
            return Response(
                {'error': 'Resume file exceeds inline preview size limit.'},
                status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            )

        try:
            import pymupdf

            pages_payload = []
            with pymupdf.open(stream=pdf_bytes, filetype='pdf') as doc:
                if doc.needs_pass:
                    return Response(
                        {'error': 'Encrypted PDF cannot be previewed inline.'},
                        status=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    )
                total_pages = doc.page_count
                render_count = min(total_pages, max_preview_pages)
                matrix = pymupdf.Matrix(150.0 / 72.0, 150.0 / 72.0)

                for idx in range(render_count):
                    page = doc.load_page(idx)
                    pix = page.get_pixmap(matrix=matrix, alpha=False)
                    png_bytes = pix.tobytes('png')
                    b64_str = base64.b64encode(png_bytes).decode('ascii')
                    pages_payload.append({
                        'page_number': idx + 1,
                        'width': pix.width,
                        'height': pix.height,
                        'data_url': f'data:image/png;base64,{b64_str}',
                    })
        except Exception as exc:
            logger.error("PyMuPDF preview render failed for resume_id=%s: %s", resume.id, type(exc).__name__)
            return Response(
                {'error': 'Unable to render PDF pages for inline preview.'},
                status=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        response_payload = {
            'format': 'pdf',
            'page_count': total_pages,
            'rendered_pages': len(pages_payload),
            'pages': pages_payload,
        }
        cache.set(preview_cache_key, response_payload, timeout=900)

        record_security_event(user, 'resume.preview', resume.pk, application_id=app_id)
        try:
            audit_logger.info(
                f"[AUDIT:RESUME_PREVIEW] user_id={user_identifier} role={user_role} "
                f"resume_id={resume.id} application_id={app_id} pages={len(pages_payload)} "
                f"client_ip={client_ip}"
            )
        except Exception as log_err:
            logger.error("Audit logger failure on resume preview: %s", type(log_err).__name__)

        return Response(response_payload)


def _resolve_applicant_uuid(user):
    user_uuid = getattr(user, 'supabase_id', None)
    if not user_uuid and hasattr(user, 'role_profile') and user.role_profile and user.role_profile.supabase_user_id:
        user_uuid = str(user.role_profile.supabase_user_id)
    if not user_uuid:
        user_uuid = str(getattr(user, 'username', ''))
    try:
        return uuid.UUID(str(user_uuid))
    except (ValueError, TypeError, AttributeError):
        return None


class ApplicantResumeViewSet(viewsets.ModelViewSet):
    """
    Applicant-owned Profile Resume Library (up to MAX_SAVED_RESUMES_PER_APPLICANT=2).
    Handles eager scanning/parsing on upload, SHA-256 duplicate detection, default selection,
    renaming, downloading, previewing, retry, and safe deletion without breaking submitted applications.
    """
    serializer_class = ApplicantProfileResumeSerializer
    permission_classes = [IsAuthenticated, IsApplicant]
    http_method_names = ['get', 'post', 'patch', 'delete', 'head', 'options']
    pagination_class = None

    def get_queryset(self):
        user_uuid = _resolve_applicant_uuid(self.request.user)
        if user_uuid is None:
            return ApplicantResume.objects.none()
        return ApplicantResume.objects.filter(user_id=user_uuid).order_by('-is_default', '-uploaded_at', '-id')

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response['Cache-Control'] = 'private, no-store'
        return response

    def list(self, request, *args, **kwargs):
        queryset = list(self.get_queryset())
        serializer = self.get_serializer(queryset, many=True)
        count = len(queryset)
        return Response({
            'results': serializer.data,
            'count': count,
            'max_resumes': MAX_SAVED_RESUMES_PER_APPLICANT,
            'remaining_slots': max(0, MAX_SAVED_RESUMES_PER_APPLICANT - count),
        })

    def create(self, request, *args, **kwargs):
        user_uuid = _resolve_applicant_uuid(request.user)
        if user_uuid is None:
            return Response(
                {'detail': 'Authenticated user is missing a valid identity.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        try:
            content_length = int(request.META.get('CONTENT_LENGTH') or 0)
        except ValueError:
            return Response({'detail': 'Invalid upload request length.'}, status=status.HTTP_400_BAD_REQUEST)
        if content_length > settings.MAX_RESUME_UPLOAD_SIZE + 256 * 1024:
            raise ResumePayloadTooLarge()

        upload_limit = ResumeUploadLimit(request)
        request.upload_handlers.insert(0, upload_limit)
        data = request.data
        if upload_limit.exceeded:
            raise ResumePayloadTooLarge()

        serializer = ApplicantProfileResumeCreateSerializer(data=data)
        serializer.is_valid(raise_exception=True)

        resume_file = serializer.validated_data['resume']
        label = serializer.validated_data.get('label', '')
        requested_default = bool(serializer.validated_data.get('is_default', False))
        replace_existing = bool(serializer.validated_data.get('replace', False))

        resume_file.seek(0)
        raw_bytes = resume_file.read()
        resume_file.seek(0)
        file_sha256 = hashlib.sha256(raw_bytes).hexdigest()

        uploaded_file_name = None
        storage_backend = None
        was_replaced = False
        try:
            with transaction.atomic():
                # Serialize concurrent uploads for the same applicant to enforce the saved resume cap cleanly.
                User.objects.select_for_update().filter(pk=request.user.pk).first()

                existing_duplicate = ApplicantResume.objects.filter(
                    user_id=user_uuid,
                    file_sha256=file_sha256,
                ).first()
                if existing_duplicate is not None:
                    return Response(
                        {
                            'code': 'DUPLICATE_RESUME',
                            'detail': 'This exact resume is already saved in your profile.',
                            'existing_resume_id': existing_duplicate.pk,
                        },
                        status=status.HTTP_409_CONFLICT,
                    )

                existing_qs = ApplicantResume.objects.filter(user_id=user_uuid)
                existing_count = existing_qs.count()
                if existing_count >= MAX_SAVED_RESUMES_PER_APPLICANT:
                    if not replace_existing:
                        return Response(
                            {
                                'code': 'RESUME_LIMIT_REACHED',
                                'detail': (
                                    'You already have a saved resume in your profile. '
                                    'Replace or remove it to upload a new version.'
                                ),
                            },
                            status=status.HTTP_400_BAD_REQUEST,
                        )
                    # Atomic one-step swap: post_delete preserves old R2 file if still used by any application.
                    for old_resume in existing_qs:
                        old_resume.delete()
                    existing_count = 0
                    was_replaced = True

                make_default = existing_count == 0 or requested_default
                if make_default and existing_count > 0:
                    ApplicantResume.objects.filter(user_id=user_uuid, is_default=True).update(is_default=False)

                profile_resume = ApplicantResume(
                    user_id=user_uuid,
                    label=label,
                    is_default=make_default,
                    original_filename=resume_file.name,
                    file_type=getattr(resume_file, 'content_type', 'application/octet-stream') or 'application/octet-stream',
                    file_size=len(raw_bytes),
                    file_sha256=file_sha256,
                    processing_status=ProcessingStatus.PENDING,
                )
                profile_resume.file.save(resume_file.name, resume_file, save=False)
                uploaded_file_name = profile_resume.file.name
                storage_backend = profile_resume.file.storage
                profile_resume.save()

                cache_resume_payload(profile_resume.pk, raw_bytes, kind='profile')
                enqueue_profile_resume_processing(profile_resume.pk)
                record_security_event(
                    request.user,
                    'profile_resume.replace' if was_replaced else 'profile_resume.upload',
                    profile_resume.pk,
                    file_size=profile_resume.file_size,
                    is_default=profile_resume.is_default,
                )
        except IntegrityError:
            if uploaded_file_name and storage_backend:
                try:
                    storage_backend.delete(uploaded_file_name)
                except Exception:
                    pass
            existing_duplicate = ApplicantResume.objects.filter(
                user_id=user_uuid,
                file_sha256=file_sha256,
            ).first()
            if existing_duplicate is not None:
                return Response(
                    {
                        'code': 'DUPLICATE_RESUME',
                        'detail': f'You already saved this exact resume as "{existing_duplicate.display_label}".',
                        'existing_resume_id': existing_duplicate.pk,
                    },
                    status=status.HTTP_409_CONFLICT,
                )
            raise
        except Exception:
            if uploaded_file_name and storage_backend:
                try:
                    storage_backend.delete(uploaded_file_name)
                except Exception as cleanup_err:
                    logger.error(
                        "Failed to clean up orphaned profile resume object %s: %s",
                        uploaded_file_name,
                        type(cleanup_err).__name__,
                    )
            raise

        return Response(
            ApplicantProfileResumeSerializer(profile_resume).data,
            status=status.HTTP_201_CREATED,
        )

    def partial_update(self, request, *args, **kwargs):
        instance = self.get_object()
        serializer = ApplicantProfileResumeUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        user_uuid = instance.user_id
        update_fields = []
        with transaction.atomic():
            User.objects.select_for_update().filter(pk=request.user.pk).first()
            locked = ApplicantResume.objects.select_for_update().get(pk=instance.pk, user_id=user_uuid)

            if 'label' in serializer.validated_data:
                locked.label = serializer.validated_data['label']
                update_fields.append('label')

            if serializer.validated_data.get('is_default') is True and not locked.is_default:
                ApplicantResume.objects.filter(user_id=user_uuid, is_default=True).exclude(pk=locked.pk).update(
                    is_default=False
                )
                locked.is_default = True
                update_fields.append('is_default')

            if update_fields:
                update_fields.append('updated_at')
                locked.save(update_fields=update_fields)
                record_security_event(
                    request.user,
                    'profile_resume.update',
                    locked.pk,
                    fields=[f for f in update_fields if f != 'updated_at'],
                )

        return Response(ApplicantProfileResumeSerializer(locked).data)

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        user_uuid = instance.user_id
        with transaction.atomic():
            User.objects.select_for_update().filter(pk=request.user.pk).first()
            locked = ApplicantResume.objects.select_for_update().filter(pk=instance.pk, user_id=user_uuid).first()
            if locked is None:
                return Response(status=status.HTTP_404_NOT_FOUND)
            was_default = locked.is_default
            resume_id = locked.pk
            locked.delete()
            if was_default:
                replacement = (
                    ApplicantResume.objects.filter(user_id=user_uuid)
                    .order_by('-uploaded_at', '-id')
                    .first()
                )
                if replacement is not None:
                    replacement.is_default = True
                    replacement.save(update_fields=['is_default', 'updated_at'])
            record_security_event(request.user, 'profile_resume.delete', resume_id)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=['post'])
    def retry(self, request, pk=None):
        profile_resume = self.get_object()
        if profile_resume.processing_status != ProcessingStatus.FAILED:
            return Response(
                {'detail': 'Only failed resumes can be retried.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        profile_resume.processing_status = ProcessingStatus.PENDING
        profile_resume.save(update_fields=['processing_status', 'updated_at'])
        enqueue_profile_resume_processing(profile_resume.pk, retry_failed=True)
        record_security_event(request.user, 'profile_resume.retry', profile_resume.pk)
        return Response(
            ApplicantProfileResumeSerializer(profile_resume).data,
            status=status.HTTP_202_ACCEPTED,
        )

    @action(detail=True, methods=['get'])
    def download(self, request, pk=None):
        profile_resume = self.get_object()
        if not profile_resume.file:
            return Response({'error': 'Resume file is unavailable.'}, status=status.HTTP_404_NOT_FOUND)
        if settings.REQUIRE_RESUME_SCAN and not profile_resume.scan_passed:
            return Response(
                {'error': 'This resume has not passed upload security checks.'},
                status=status.HTTP_409_CONFLICT,
            )
        try:
            file_obj = profile_resume.file.open('rb')
            try:
                response = FileResponse(
                    file_obj,
                    as_attachment=True,
                    filename=profile_resume.original_filename,
                    content_type='application/octet-stream',
                )
            except Exception:
                file_obj.close()
                raise
        except FileNotFoundError:
            return Response({'error': 'Resume file is unavailable.'}, status=status.HTTP_404_NOT_FOUND)
        except Exception as exc:
            logger.error("Unable to open profile_resume_id=%s: error_type=%s", profile_resume.pk, type(exc).__name__)
            return Response(
                {'error': 'An internal storage error occurred while preparing your file download.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        try:
            record_security_event(request.user, 'profile_resume.download', profile_resume.pk)
        except Exception:
            response.close()
            raise

        response['Referrer-Policy'] = 'no-referrer'
        response['X-Content-Type-Options'] = 'nosniff'
        return response
