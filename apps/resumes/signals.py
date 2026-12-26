from django.db.models.signals import post_delete
from django.dispatch import receiver

from apps.resumes.models import ApplicantResume, Resume, ResumeWork


def is_resume_file_referenced(file_name: str, *, using: str = 'default') -> bool:
    if not file_name:
        return False
    return (
        Resume.objects.using(using).filter(file=file_name).exists()
        or ApplicantResume.objects.using(using).filter(file=file_name).exists()
    )


def queue_resume_file_deletion_if_unreferenced(file_name: str, *, using: str = 'default') -> bool:
    if not file_name:
        return False
    if is_resume_file_referenced(file_name, using=using):
        return False
    ResumeWork.objects.using(using).get_or_create(
        kind=ResumeWork.Kind.DELETE,
        target=file_name,
    )
    return True


@receiver(post_delete, sender=Resume)
def queue_deleted_resume_file(sender, instance, using, **kwargs):
    if instance.file:
        queue_resume_file_deletion_if_unreferenced(instance.file.name, using=using)


@receiver(post_delete, sender=ApplicantResume)
def queue_deleted_profile_resume_file(sender, instance, using, **kwargs):
    if instance.file:
        queue_resume_file_deletion_if_unreferenced(instance.file.name, using=using)
