from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers
from apps.resumes.models import ApplicantResume, Resume, MatchResult
from apps.resumes.upload_validation import validate_resume_format


class ApplicantProfileResumeSerializer(serializers.ModelSerializer):
    """Applicant-safe serializer for saved profile resumes (excludes storage paths and raw text)."""
    display_label = serializers.CharField(read_only=True)
    extracted_skills_count = serializers.SerializerMethodField()

    class Meta:
        model = ApplicantResume
        fields = [
            'id',
            'label',
            'display_label',
            'is_default',
            'original_filename',
            'file_type',
            'file_size',
            'processing_status',
            'scan_passed',
            'extracted_skills_count',
            'uploaded_at',
            'processed_at',
            'updated_at',
        ]
        read_only_fields = fields

    def get_extracted_skills_count(self, obj):
        skills = getattr(obj, 'extracted_skills', None)
        return len(skills) if isinstance(skills, list) else 0


class ApplicantProfileResumeCreateSerializer(serializers.Serializer):
    resume = serializers.FileField(write_only=True, required=True)
    label = serializers.CharField(max_length=120, required=False, allow_blank=True, default='')
    is_default = serializers.BooleanField(required=False, default=False)
    replace = serializers.BooleanField(required=False, default=False)

    def validate_label(self, value):
        return (value or '').strip()

    def validate_resume(self, file_obj):
        if file_obj.size == 0:
            raise serializers.ValidationError(
                "The uploaded resume file is empty (0 bytes). Please upload a valid document."
            )

        max_size = getattr(settings, 'MAX_RESUME_UPLOAD_SIZE', 10 * 1024 * 1024)
        if file_obj.size > max_size:
            max_mb = max_size // (1024 * 1024)
            raise serializers.ValidationError(f"File size exceeds maximum limit of {max_mb}MB.")

        name = (file_obj.name or '').lower()
        if name.endswith('.doc'):
            raise serializers.ValidationError(
                "Legacy binary .doc files are not supported. Please save your resume as .docx or .pdf and upload again."
            )
        try:
            file_obj.content_type = validate_resume_format(file_obj, name)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return file_obj


class ApplicantProfileResumeUpdateSerializer(serializers.Serializer):
    label = serializers.CharField(max_length=120, required=False, allow_blank=True)
    is_default = serializers.BooleanField(required=False)

    def validate_label(self, value):
        return (value or '').strip()


class ApplicantResumeSerializer(serializers.ModelSerializer):
    is_purged = serializers.SerializerMethodField()

    class Meta:
        model = Resume
        fields = [
            'id',
            'original_filename',
            'file_type',
            'file_size',
            'processing_status',
            'is_purged',
            'uploaded_at',
        ]
        read_only_fields = ['id', 'uploaded_at']

    def get_is_purged(self, obj):
        return obj.processing_status == 'PURGED' or not bool(obj.file)


class RecruiterResumeSummarySerializer(serializers.ModelSerializer):
    """
    Lightweight recruiter resume serializer for application list, pipeline, talent pool,
    and mutation responses. Omits heavy raw/redacted text blobs which are fetched on demand
    via /api/resumes/{id}/ or /api/applications/{id}/ when inspecting a candidate.
    """
    is_purged = serializers.SerializerMethodField()

    class Meta:
        model = Resume
        fields = [
            'id',
            'application',
            'is_purged',
            'original_filename',
            'file_type',
            'file_size',
            'processing_status',
            'extracted_skills',
            'extracted_education',
            'extracted_experience_years',
            'uploaded_at',
            'processed_at',
        ]
        read_only_fields = ['id', 'uploaded_at', 'processed_at']

    def get_is_purged(self, obj):
        return obj.processing_status == 'PURGED' or not bool(obj.file)


class RecruiterResumeSerializer(serializers.ModelSerializer):
    is_purged = serializers.SerializerMethodField()

    class Meta:
        model = Resume
        fields = [
            'id',
            'application',
            'is_purged',
            'original_filename',
            'file_type',
            'file_size',
            'processing_status',
            'extracted_text',
            'extracted_skills',
            'extracted_education',
            'extracted_experience_years',
            'redacted_text',
            'redacted_data',
            'uploaded_at',
            'processed_at',
        ]
        read_only_fields = ['id', 'uploaded_at', 'processed_at']

    def get_is_purged(self, obj):
        return obj.processing_status == 'PURGED' or not bool(obj.file)


# Backward-compatible alias for existing imports
ResumeSerializer = RecruiterResumeSerializer

class MatchResultSerializer(serializers.ModelSerializer):
    class Meta:
        model = MatchResult
        fields = [
            'id',
            'match_score',
            'skill_match_score',
            'experience_match_score',
            'education_match_score',
            'semantic_match_score',
            'preferred_skill_match_score',
            'project_match_score',
            'matched_skills',
            'missing_skills',
            'ai_insights',
            'explanation',
            'created_at',
            'updated_at',
        ]
