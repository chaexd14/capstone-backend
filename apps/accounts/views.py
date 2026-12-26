import re
import unicodedata

from django.contrib.auth import logout
from django.db import transaction
from rest_framework import serializers
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated

from apps.accounts.models import RoleChoices, UserRole, record_security_event
from apps.accounts.staff_identity import update_identity_name

PHONE_CHARS_PATTERN = re.compile(r"^[+\d\s().-]+$")


def validate_profile_name(value):
    value = value.strip()
    if len(value) < 2:
        raise serializers.ValidationError('Use at least 2 characters.')
    allowed_punctuation = {" ", "'", ".", "-"}
    if any(not (unicodedata.category(char).startswith('L') or char in allowed_punctuation) for char in value):
        raise serializers.ValidationError(
            'Use letters, spaces, hyphens, apostrophes, or periods only.'
        )
    return value


def validate_profile_phone(value):
    cleaned = (value or '').strip()
    if not cleaned:
        return ''
    if not PHONE_CHARS_PATTERN.match(cleaned):
        raise serializers.ValidationError(
            'Phone number can only contain digits, spaces, "+", "-", and parentheses.'
        )
    digits = re.sub(r"\D", "", cleaned)
    if len(digits) < 7 or len(digits) > 15:
        raise serializers.ValidationError(
            'Enter a valid phone number containing 7 to 15 digits.'
        )
    return cleaned


class AccountProfileSerializer(serializers.Serializer):
    first_name = serializers.CharField(
        max_length=100, trim_whitespace=True, validators=[validate_profile_name],
    )
    last_name = serializers.CharField(
        max_length=100, trim_whitespace=True, validators=[validate_profile_name],
    )
    phone = serializers.CharField(
        max_length=50,
        required=False,
        allow_blank=True,
        trim_whitespace=True,
        validators=[validate_profile_phone],
    )


class LoginView(APIView):
    """
    Deprecated legacy login endpoint.
    All password authentication and credential verification is handled
    authoritatively through Supabase Auth.
    Hardcoded demo credentials and fake session tokens have been permanently removed.
    """
    permission_classes = [AllowAny]

    def post(self, request):
        return Response(
            {
                "error": "Direct credential login is disabled. Please authenticate via Supabase Auth.",
                "code": "AUTH_DEPRECATED"
            },
            status=status.HTTP_400_BAD_REQUEST
        )


class MeView(APIView):
    """
    Returns the currently authenticated user's identity and authoritative server-verified role.
    Requires valid Supabase JWT authentication.
    """
    permission_classes = [IsAuthenticated]

    def _get_role_profile(self, user):
        try:
            return user.role_profile
        except UserRole.DoesNotExist:
            return None

    def _response(self, user):
        role = getattr(user, 'role', 'applicant')
        first_name = (user.first_name or "").strip()
        last_name = (user.last_name or "").strip()
        full_name = f"{first_name} {last_name}".strip()
        role_profile = self._get_role_profile(user)
        company = getattr(role_profile, 'company', None) if role_profile else None
        phone = (getattr(role_profile, 'phone', '') or '').strip() if role_profile else ''
        return Response({
            "authenticated": True,
            "user": {
                "id": user.id,
                "supabase_id": getattr(user, 'supabase_id', str(user.username)),
                "username": user.username,
                "first_name": first_name,
                "last_name": last_name,
                "email": user.email,
                "phone": phone,
                "name": full_name,
                "role": role,
                "company_id": company.id if company else None,
                "company_name": company.name if company else None,
                "is_staff": user.is_staff,
                "is_superuser": user.is_superuser,
            }
        }, status=status.HTTP_200_OK)

    def get(self, request):
        return self._response(request.user)

    def patch(self, request):
        allowed_fields = {'first_name', 'last_name', 'phone'}
        unexpected_fields = set(request.data.keys()) - allowed_fields
        if unexpected_fields:
            return Response(
                {'detail': 'Only first_name, last_name, and phone can be changed here.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = AccountProfileSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = request.user
        first_name = serializer.validated_data['first_name']
        last_name = serializer.validated_data['last_name']
        phone_supplied = 'phone' in serializer.validated_data
        phone = serializer.validated_data.get('phone', '')

        role_profile = self._get_role_profile(user)
        current_phone = (getattr(role_profile, 'phone', '') or '').strip() if role_profile else ''

        name_changed_fields = [
            field
            for field, previous, current in (
                ('first_name', user.first_name, first_name),
                ('last_name', user.last_name, last_name),
            )
            if previous != current
        ]
        phone_changed = phone_supplied and phone != current_phone
        changed_fields = list(name_changed_fields) + (['phone'] if phone_changed else [])

        if not changed_fields:
            return self._response(user)

        identity = getattr(user, 'supabase_id', user.username)
        if name_changed_fields:
            update_identity_name(identity, first_name, last_name)

        with transaction.atomic():
            if name_changed_fields:
                user.first_name = first_name
                user.last_name = last_name
                user.save(update_fields=name_changed_fields)
            if phone_changed:
                if role_profile is None:
                    import uuid as _uuid
                    parsed_uuid = None
                    try:
                        parsed_uuid = _uuid.UUID(str(identity))
                    except (ValueError, TypeError, AttributeError):
                        parsed_uuid = None
                    role_profile = UserRole.objects.create(
                        user=user,
                        supabase_user_id=parsed_uuid,
                        email=(user.email or '').strip().lower(),
                        role=getattr(user, 'role', RoleChoices.APPLICANT) or RoleChoices.APPLICANT,
                        phone=phone,
                    )
                    user.role_profile = role_profile
                else:
                    role_profile.phone = phone
                    role_profile.save(update_fields=['phone', 'updated_at'])
            record_security_event(
                user,
                'account.profile',
                user.pk,
                fields=changed_fields,
            )

        return self._response(user)


class LogoutView(APIView):
    """
    Safe session teardown endpoint.
    """
    permission_classes = [AllowAny]

    def post(self, request):
        logout(request)
        return Response({"message": "Logged out successfully."}, status=status.HTTP_200_OK)
