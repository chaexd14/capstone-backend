import os
import uuid
from django.db import models
from django.utils import timezone
from apps.applications.models import Application

class ProcessingStatus(models.TextChoices):
    PENDING = 'PENDING', 'Pending'
    PROCESSING = 'PROCESSING', 'Processing'
    COMPLETED = 'COMPLETED', 'Completed'
    FAILED = 'FAILED', 'Failed'
    PURGED = 'PURGED', 'Purged'

ALLOWED_RESUME_EXTENSIONS = {'.pdf', '.docx', '.txt'}
MAX_SAVED_RESUMES_PER_APPLICANT = 1

def resume_upload_path(instance, filename):
    """
    Generates an opaque, unpredictable R2 storage key:
    resumes/{uuid4}.{ext}
    Prevents information leakage (no tracking tokens, email, or candidate names in path),
    guarantees overwrite protection, and eliminates path traversal/filename collisions.
    The original human filename is preserved separately in `instance.original_filename`.
    Uses POSIX forward slash format required by Cloudflare R2 / S3.
    """
    _, ext = os.path.splitext(filename)
    ext = ext.lower()
    if ext not in ALLOWED_RESUME_EXTENSIONS:
        ext = '.bin'
    opaque_name = f"{uuid.uuid4().hex}{ext}"
    return f"resumes/{opaque_name}"


class ApplicantResume(models.Model):
    """
    Applicant-owned reusable profile resume (up to MAX_SAVED_RESUMES_PER_APPLICANT per user).
    Pre-scanned, extracted, redacted, and AI-parsed once upon upload so repeat job applications
    reuse the cached extraction and multi-resume job recommendations work immediately.
    """
    user_id = models.UUIDField(db_index=True, help_text="Supabase auth.users UUID")
    label = models.CharField(max_length=120, blank=True, default='')
    is_default = models.BooleanField(default=False)
    file = models.FileField(upload_to=resume_upload_path)
    original_filename = models.CharField(max_length=255)
    file_type = models.CharField(max_length=50, blank=True, default='')
    file_size = models.PositiveIntegerField(default=0)
    file_sha256 = models.CharField(max_length=64, db_index=True)
    scan_passed = models.BooleanField(default=False)
    processing_status = models.CharField(
        max_length=20,
        choices=ProcessingStatus.choices,
        default=ProcessingStatus.PENDING,
    )
    extracted_text = models.TextField(blank=True, default='')
    extracted_skills = models.JSONField(default=list, blank=True)
    extracted_education = models.JSONField(default=list, blank=True)
    extracted_experience_years = models.FloatField(null=True, blank=True)
    redacted_text = models.TextField(blank=True, default='')
    redacted_data = models.JSONField(default=dict, blank=True)
    uploaded_at = models.DateTimeField(auto_now_add=True)
    processed_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-is_default', '-uploaded_at', '-id']
        constraints = [
            models.UniqueConstraint(
                fields=['user_id', 'file_sha256'],
                name='unique_applicant_resume_sha256',
            ),
            models.UniqueConstraint(
                fields=['user_id'],
                condition=models.Q(is_default=True),
                name='unique_applicant_default_resume',
            ),
        ]

    @property
    def display_label(self):
        cleaned = (self.label or '').strip()
        if cleaned:
            return cleaned
        stem, _ = os.path.splitext(self.original_filename or '')
        return (stem or self.original_filename or f'Resume #{self.pk}').strip()

    def __str__(self):
        return f"ProfileResume: {self.display_label} ({self.processing_status})"


class Resume(models.Model):
    application = models.OneToOneField(Application, on_delete=models.CASCADE, related_name='resume')
    source_profile_resume = models.ForeignKey(
        ApplicantResume,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='application_snapshots',
    )
    file = models.FileField(upload_to=resume_upload_path, null=True, blank=True)
    original_filename = models.CharField(max_length=255)
    file_type = models.CharField(max_length=50, blank=True, default='')
    file_size = models.PositiveIntegerField(default=0)
    file_sha256 = models.CharField(max_length=64, blank=True, default='')
    scan_passed = models.BooleanField(default=False)
    processing_status = models.CharField(
        max_length=20,
        choices=ProcessingStatus.choices,
        default=ProcessingStatus.PENDING
    )
    extracted_text = models.TextField(blank=True, default='')
    extracted_skills = models.JSONField(default=list, blank=True)
    extracted_education = models.JSONField(default=list, blank=True)
    extracted_experience_years = models.FloatField(null=True, blank=True)
    redacted_text = models.TextField(blank=True, default='')
    redacted_data = models.JSONField(default=dict, blank=True)
    uploaded_at = models.DateTimeField(auto_now_add=True)
    processed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-uploaded_at']

    def __str__(self):
        return f"Resume: {self.original_filename} ({self.processing_status})"

class MatchResult(models.Model):
    application = models.OneToOneField(Application, on_delete=models.CASCADE, related_name='match_result')
    match_score = models.FloatField(default=0.0, help_text='Overall percentage (0-100)')
    skill_match_score = models.FloatField(default=0.0, help_text='Required/Must-have skills fit')
    experience_match_score = models.FloatField(default=0.0, help_text='Relevant work experience fit')
    education_match_score = models.FloatField(default=0.0, help_text='Education level and credentials fit')
    semantic_match_score = models.FloatField(default=0.0, help_text='Contextual duties & responsibilities fit')
    preferred_skill_match_score = models.FloatField(default=0.0, help_text='Preferred/Nice-to-have skills fit')
    project_match_score = models.FloatField(default=0.0, help_text='Projects and achievement relevance')
    matched_skills = models.JSONField(default=list)
    missing_skills = models.JSONField(default=list)
    ai_insights = models.JSONField(default=dict, blank=True, help_text='Grounded AI Recruiter Insights JSON')
    evaluation_snapshot = models.JSONField(default=dict, blank=True, help_text='Evaluation-time score calculation and supporting evidence')
    explanation = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-match_score']

    def __str__(self):
        return f"Match: {self.application.candidate_code} -> {self.match_score:.1f}%"


class ResumeWork(models.Model):
    class Kind(models.TextChoices):
        EVALUATE = 'evaluate'
        PARSE_PROFILE = 'parse_profile'
        SCAN = 'scan'
        DELETE = 'delete'

    kind = models.CharField(max_length=16, choices=Kind.choices)
    target = models.CharField(max_length=255)
    attempts = models.PositiveSmallIntegerField(default=0)
    run_after = models.DateTimeField(default=timezone.now, db_index=True)
    failed = models.BooleanField(default=False)
    queued_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['kind', 'target'], name='unique_resume_work_target'),
        ]


class WorkerHeartbeat(models.Model):
    name = models.CharField(max_length=64, primary_key=True, default='resume-worker')
    updated_at = models.DateTimeField(auto_now=True, db_index=True)
    metadata = models.JSONField(default=dict, blank=True)
