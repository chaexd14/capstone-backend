import tempfile
import uuid
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from rest_framework import status
from rest_framework.test import APITestCase

from apps.accounts.models import RoleChoices, UserRole
from apps.applications.models import Application
from apps.companies.models import Company
from apps.jobs.models import Job, JobStatus
from apps.resumes.models import (
    ApplicantResume,
    MAX_SAVED_RESUMES_PER_APPLICANT,
    ProcessingStatus,
    Resume,
    ResumeWork,
)
from apps.resumes.tasks import evaluate_resume, run_next_resume_work


BACKEND_RESUME_TEXT = (
    b"Alex Santos\n"
    b"Senior Python Backend Engineer\n"
    b"EXPERIENCE\n"
    b"Backend Software Engineer (Jan 2021 - Present)\n"
    b"- Built REST APIs with Python, Django, PostgreSQL, and Docker containers.\n"
    b"- Deployed microservices on AWS and wrote automated unit testing with pytest.\n"
    b"EDUCATION\n"
    b"Bachelor of Science in Computer Science\n"
    b"SKILLS\n"
    b"Python, Django, PostgreSQL, SQL, REST API, Docker, AWS, Git\n"
)

SUPPORT_RESUME_TEXT = (
    b"Alex Santos\n"
    b"Customer Support Specialist\n"
    b"EXPERIENCE\n"
    b"Customer Service Representative (Jan 2020 - Present)\n"
    b"- Resolved inbound customer inquiries and live chat tickets using Zendesk and Salesforce CRM.\n"
    b"- Maintained 96% CSAT and can type up to 70 WPM.\n"
    b"EDUCATION\n"
    b"Bachelor of Arts in Communication\n"
    b"SKILLS\n"
    b"Customer Service, Zendesk, Salesforce, Live Chat, Email Support, Microsoft Office\n"
)

EXTRA_RESUME_TEXT = (
    b"Alex Santos\n"
    b"Data Analyst\n"
    b"EXPERIENCE\n"
    b"Data Analyst (Jan 2022 - Present)\n"
    b"- Built SQL dashboards and Excel financial models.\n"
    b"EDUCATION\n"
    b"Bachelor of Science in Statistics\n"
    b"SKILLS\n"
    b"SQL, Excel, Financial Modeling\n"
)


def _fake_gemini_extraction(text: str) -> dict:
    lower = text.lower()
    if "zendesk" in lower:
        return {
            "industry_category": "Customer Service",
            "skills": ["Customer Service", "Zendesk", "Salesforce", "Live Chat", "Microsoft Office"],
            "skills_with_evidence": [
                {"name": "Zendesk", "evidence": "Resolved inbound customer inquiries using Zendesk"}
            ],
            "licenses_and_certifications": [],
            "experiences": [
                {
                    "job_title": "Customer Service Representative",
                    "duration_months": 48,
                    "responsibilities": "Resolved inbound customer inquiries and live chat tickets using Zendesk and Salesforce CRM.",
                }
            ],
            "total_experience_years": 4.0,
            "education": ["Bachelor of Arts in Communication"],
            "projects": ["Maintained 96% CSAT across live chat and email support"],
            "awards": [],
            "languages": ["English"],
            "is_fresh_graduate": False,
        }
    return {
        "industry_category": "IT",
        "skills": ["Python", "Django", "PostgreSQL", "SQL", "REST API", "Docker", "AWS", "Git"],
        "skills_with_evidence": [
            {"name": "Python", "evidence": "Built REST APIs with Python, Django, PostgreSQL, and Docker"}
        ],
        "licenses_and_certifications": [],
        "experiences": [
            {
                "job_title": "Backend Software Engineer",
                "duration_months": 48,
                "responsibilities": "Built REST APIs with Python, Django, PostgreSQL, and Docker containers.",
            }
        ],
        "total_experience_years": 4.0,
        "education": ["Bachelor of Science in Computer Science"],
        "projects": ["Deployed microservices on AWS with pytest coverage"],
        "awards": [],
        "languages": ["English"],
        "is_fresh_graduate": False,
    }


def _fake_unified_match(job_data, redacted_profile, redacted_text):
    return (
        {
            "overall_score": 88.0,
            "required_skill_score": 90.0,
            "experience_score": 90.0,
            "education_score": 95.0,
            "preferred_skill_score": 80.0,
            "project_score": 85.0,
            "semantic_match_score": 88.0,
            "matched_skills": list(job_data.get("required_skills", []))[:2],
            "missing_skills": [],
            "calculation": {
                "method": "Gemini unified",
                "model": "gemini-2.5-flash-lite",
                "gates": [],
                "final_score": 88.0,
            },
        },
        {
            "band": "Strong",
            "review_priority": "High",
            "why_this_score": "Strong merit match.",
            "summary": "Strong merit match.",
            "executive_headline": "Strong alignment with core role requirements.",
            "fit_level": "HIGH_ALIGNMENT",
        },
    )


class ProfileResumeLibraryTests(APITestCase):
    def setUp(self):
        self.temp_media = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_media.cleanup)
        self.settings_override = override_settings(
            MEDIA_ROOT=self.temp_media.name,
            STORAGES={
                "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
                "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
            },
            REQUIRE_RESUME_SCAN=False,
            ENABLE_GEMINI_PROCESSING=True,
        )
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)

        self.company = Company.objects.create(name="Acme Corp")
        self.applicant_uuid = uuid.uuid4()
        self.user = User.objects.create_user(
            username=str(self.applicant_uuid),
            email="alex@example.test",
            first_name="Alex",
            last_name="Santos",
        )
        self.role_profile = UserRole.objects.create(
            user=self.user,
            supabase_user_id=self.applicant_uuid,
            email="alex@example.test",
            role=RoleChoices.APPLICANT,
        )
        self.user.role = "applicant"
        self.user.supabase_id = str(self.applicant_uuid)
        self.user.supabase_email = "alex@example.test"

        self.other_uuid = uuid.uuid4()
        self.other_user = User.objects.create_user(
            username=str(self.other_uuid),
            email="jamie@example.test",
            first_name="Jamie",
            last_name="Reyes",
        )
        UserRole.objects.create(
            user=self.other_user,
            supabase_user_id=self.other_uuid,
            email="jamie@example.test",
            role=RoleChoices.APPLICANT,
        )
        self.other_user.role = "applicant"
        self.other_user.supabase_id = str(self.other_uuid)
        self.other_user.supabase_email = "jamie@example.test"

        self.recruiter_uuid = uuid.uuid4()
        self.recruiter = User.objects.create_user(
            username=str(self.recruiter_uuid),
            email="recruiter@acme.test",
            first_name="Dana",
            last_name="Recruiter",
        )
        UserRole.objects.create(
            user=self.recruiter,
            supabase_user_id=self.recruiter_uuid,
            email="recruiter@acme.test",
            role=RoleChoices.RECRUITER,
            company=self.company,
        )
        self.recruiter.role = "recruiter"
        self.recruiter.supabase_id = str(self.recruiter_uuid)

        self.backend_job = Job.objects.create(
            company=self.company,
            title="Python Backend Engineer",
            department="Information Technology",
            description="Build Django REST APIs backed by PostgreSQL and Docker.",
            job_overview="Join our backend platform team to build reliable Python and Django APIs.",
            location="Remote",
            employment_type="Full-time",
            minimum_experience="2 years",
            education_requirement="Bachelor's degree in Computer Science or IT",
            required_skills=["Python", "Django", "PostgreSQL", "REST API"],
            preferred_skills=["Docker", "AWS"],
            salary_min=70000,
            salary_max=100000,
            status=JobStatus.PUBLISHED,
        )
        self.backend_job_2 = Job.objects.create(
            company=self.company,
            title="Django API Developer",
            department="Information Technology",
            description="Maintain Python and SQL microservices.",
            job_overview="Build and maintain Python API services for our core SaaS platform.",
            location="Hybrid",
            employment_type="Full-time",
            minimum_experience="2 years",
            education_requirement="Bachelor's degree",
            required_skills=["Python", "SQL", "REST API"],
            preferred_skills=["Git"],
            salary_min=65000,
            salary_max=90000,
            status=JobStatus.PUBLISHED,
        )
        self.support_job = Job.objects.create(
            company=self.company,
            title="Customer Support Specialist",
            department="BPO & Customer Support",
            description="Assist customers via live chat and email using Zendesk and Salesforce CRM.",
            job_overview="Deliver outstanding customer service across live chat and email support channels.",
            location="Remote",
            employment_type="Full-time",
            minimum_experience="1 year",
            education_requirement="High school graduate or higher",
            required_skills=["Customer Service", "Zendesk", "Live Chat"],
            preferred_skills=["Salesforce"],
            salary_min=30000,
            salary_max=45000,
            status=JobStatus.PUBLISHED,
        )

        self.client.force_authenticate(self.user)

    def _upload_profile_resume(self, content: bytes, filename: str, label: str = "", replace: bool = False):
        uploaded = SimpleUploadedFile(filename, content, content_type="text/plain")
        payload = {"resume": uploaded}
        if label:
            payload["label"] = label
        if replace:
            payload["replace"] = "true"
        return self.client.post("/api/profile/resumes/", payload, format="multipart")

    @patch("apps.resumes.tasks._schedule_background_drain")
    def test_single_resume_cap_duplicate_detection_and_atomic_replace(self, _mock_drain):
        self.assertEqual(MAX_SAVED_RESUMES_PER_APPLICANT, 1)

        r1 = self._upload_profile_resume(BACKEND_RESUME_TEXT, "backend.txt")
        self.assertEqual(r1.status_code, status.HTTP_201_CREATED)
        self.assertTrue(r1.data["is_default"])
        self.assertEqual(r1.data["original_filename"], "backend.txt")

        # Duplicate SHA-256 rejected with 409 even when replace=true (0 wasted AI calls)
        dup = self._upload_profile_resume(BACKEND_RESUME_TEXT, "backend-copy.txt", replace=True)
        self.assertEqual(dup.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(dup.data["code"], "DUPLICATE_RESUME")
        self.assertEqual(dup.data["existing_resume_id"], r1.data["id"])

        # Second distinct resume without replace=true blocked by 1-resume cap
        blocked = self._upload_profile_resume(SUPPORT_RESUME_TEXT, "support.txt")
        self.assertEqual(blocked.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(blocked.data["code"], "RESUME_LIMIT_REACHED")

        # One-step atomic replace succeeds cleanly and maintains 1 saved resume
        replaced = self._upload_profile_resume(SUPPORT_RESUME_TEXT, "support.txt", replace=True)
        self.assertEqual(replaced.status_code, status.HTTP_201_CREATED)
        self.assertTrue(replaced.data["is_default"])
        self.assertEqual(replaced.data["original_filename"], "support.txt")
        self.assertEqual(ApplicantResume.objects.filter(user_id=self.applicant_uuid).count(), 1)
        self.assertFalse(ApplicantResume.objects.filter(pk=r1.data["id"]).exists())

        # Remove saved resume cleanly
        deleted = self.client.delete(f"/api/profile/resumes/{replaced.data['id']}/")
        self.assertEqual(deleted.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(ApplicantResume.objects.filter(user_id=self.applicant_uuid).count(), 0)

    @patch("apps.jobs.views.account_email_is_confirmed", return_value=True)
    @patch("apps.resumes.tasks._schedule_background_drain")
    @patch("apps.resumes.services.evaluate_and_generate_insights_with_gemini", side_effect=_fake_unified_match)
    @patch("apps.resumes.services.analyze_resume_with_gemini", side_effect=_fake_gemini_extraction)
    def test_profile_resume_skips_call_1_across_multiple_applications(
        self, mock_extract, mock_match, _mock_drain, _mock_confirmed
    ):
        # 1. Upload profile resume & drain PARSE_PROFILE work
        upload = self._upload_profile_resume(BACKEND_RESUME_TEXT, "backend.txt", label="Backend CV")
        self.assertEqual(upload.status_code, status.HTTP_201_CREATED)
        while run_next_resume_work():
            pass

        saved = ApplicantResume.objects.get(pk=upload.data["id"])
        self.assertEqual(saved.processing_status, ProcessingStatus.COMPLETED)
        self.assertEqual(mock_extract.call_count, 1)

        # 2. Apply to 3 different jobs using saved_resume_id
        for job in (self.backend_job, self.backend_job_2, self.support_job):
            resp = self.client.post(
                f"/api/jobs/{job.id}/apply/",
                {
                    "first_name": "Alex",
                    "last_name": "Santos",
                    "email": "alex@example.test",
                    "phone": "+63 917 555 0101",
                    "saved_resume_id": saved.pk,
                },
                format="multipart",
            )
            self.assertEqual(resp.status_code, status.HTTP_201_CREATED)

        # Drain all 3 EVALUATE jobs
        while run_next_resume_work():
            pass

        # AI Call #1 still ran ONLY ONCE; AI Call #2 ran 3 times (once per job)
        self.assertEqual(mock_extract.call_count, 1)
        self.assertEqual(mock_match.call_count, 3)

        # Phone was auto-saved on UserRole
        self.role_profile.refresh_from_db()
        self.assertEqual(self.role_profile.phone, "+63 917 555 0101")

    @patch("apps.jobs.views.account_email_is_confirmed", return_value=True)
    @patch("apps.resumes.tasks._schedule_background_drain")
    @patch("apps.resumes.services.evaluate_and_generate_insights_with_gemini", side_effect=_fake_unified_match)
    @patch("apps.resumes.services.analyze_resume_with_gemini", side_effect=_fake_gemini_extraction)
    def test_in_flight_profile_resume_backfills_cache_on_first_apply(
        self, mock_extract, mock_match, _mock_drain, _mock_confirmed
    ):
        upload = self._upload_profile_resume(BACKEND_RESUME_TEXT, "backend.txt", label="Backend CV")
        saved_id = upload.data["id"]
        # Simulate applicant applying BEFORE PARSE_PROFILE has run
        ResumeWork.objects.filter(kind=ResumeWork.Kind.PARSE_PROFILE).delete()

        app1 = self.client.post(
            f"/api/jobs/{self.backend_job.id}/apply/",
            {
                "first_name": "Alex",
                "last_name": "Santos",
                "email": "alex@example.test",
                "phone": "+63 917 555 0102",
                "saved_resume_id": saved_id,
            },
            format="multipart",
        )
        self.assertEqual(app1.status_code, status.HTTP_201_CREATED)
        evaluate_resume(app1.data["id"])

        saved = ApplicantResume.objects.get(pk=saved_id)
        self.assertEqual(saved.processing_status, ProcessingStatus.COMPLETED)
        self.assertEqual(mock_extract.call_count, 1)

        # Second application immediately reuses backfilled cache -> zero extra Call #1!
        app2 = self.client.post(
            f"/api/jobs/{self.backend_job_2.id}/apply/",
            {
                "first_name": "Alex",
                "last_name": "Santos",
                "email": "alex@example.test",
                "phone": "+63 917 555 0102",
                "saved_resume_id": saved_id,
            },
            format="multipart",
        )
        self.assertEqual(app2.status_code, status.HTTP_201_CREATED)
        evaluate_resume(app2.data["id"])

        self.assertEqual(mock_extract.call_count, 1)
        self.assertEqual(mock_match.call_count, 2)

    @patch("apps.jobs.views.account_email_is_confirmed", return_value=True)
    @patch("apps.resumes.tasks._schedule_background_drain")
    def test_reference_counted_r2_deletion_preserves_application_snapshots(self, _mock_drain, _mock_confirmed):
        upload = self._upload_profile_resume(BACKEND_RESUME_TEXT, "backend.txt", label="Backend CV")
        saved = ApplicantResume.objects.get(pk=upload.data["id"])
        shared_key = saved.file.name

        resp1 = self.client.post(
            f"/api/jobs/{self.backend_job.id}/apply/",
            {
                "first_name": "Alex",
                "last_name": "Santos",
                "email": "alex@example.test",
                "phone": "+63 917 555 0103",
                "saved_resume_id": saved.pk,
            },
            format="multipart",
        )
        resp2 = self.client.post(
            f"/api/jobs/{self.backend_job_2.id}/apply/",
            {
                "first_name": "Alex",
                "last_name": "Santos",
                "email": "alex@example.test",
                "phone": "+63 917 555 0103",
                "saved_resume_id": saved.pk,
            },
            format="multipart",
        )
        self.assertEqual(resp1.status_code, status.HTTP_201_CREATED)
        self.assertEqual(resp2.status_code, status.HTTP_201_CREATED)

        app1 = Application.objects.get(pk=resp1.data["id"])
        app2 = Application.objects.get(pk=resp2.data["id"])
        self.assertEqual(app1.resume.file.name, shared_key)
        self.assertEqual(app2.resume.file.name, shared_key)

        # Delete saved profile resume -> must NOT queue DELETE because 2 applications still reference shared_key
        self.assertEqual(self.client.delete(f"/api/profile/resumes/{saved.pk}/").status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(ResumeWork.objects.filter(kind=ResumeWork.Kind.DELETE, target=shared_key).exists())

        # Recruiter can still download app1's resume
        self.client.force_authenticate(self.recruiter)
        dl = self.client.get(f"/api/resumes/{app1.resume.pk}/download/")
        self.assertEqual(dl.status_code, status.HTTP_200_OK)
        dl.close()

        # Delete app1 -> STILL referenced by app2
        app1.delete()
        self.assertFalse(ResumeWork.objects.filter(kind=ResumeWork.Kind.DELETE, target=shared_key).exists())

        # Delete app2 -> zero references left -> DELETE is finally queued!
        app2.delete()
        self.assertTrue(ResumeWork.objects.filter(kind=ResumeWork.Kind.DELETE, target=shared_key).exists())

    @patch("apps.jobs.views.account_email_is_confirmed", return_value=True)
    @patch("apps.resumes.tasks._schedule_background_drain")
    def test_inline_apply_auto_saves_first_and_supports_one_off_or_replace(self, _mock_drain, _mock_confirmed):
        # 1st inline apply with no saved resume auto-saves to profile
        r1 = self.client.post(
            f"/api/jobs/{self.backend_job.id}/apply/",
            {
                "first_name": "Alex",
                "last_name": "Santos",
                "email": "alex@example.test",
                "phone": "+63 917 555 0104",
                "resume": SimpleUploadedFile("backend.txt", BACKEND_RESUME_TEXT, content_type="text/plain"),
                "save_to_profile": "true",
            },
            format="multipart",
        )
        self.assertEqual(r1.status_code, status.HTTP_201_CREATED)
        saved_1 = ApplicantResume.objects.get(user_id=self.applicant_uuid)
        self.assertEqual(saved_1.original_filename, "backend.txt")

        # 2nd inline apply with replace_profile_resume=false leaves saved profile resume untouched (one-off)
        r2 = self.client.post(
            f"/api/jobs/{self.support_job.id}/apply/",
            {
                "first_name": "Alex",
                "last_name": "Santos",
                "email": "alex@example.test",
                "phone": "+63 917 555 0104",
                "resume": SimpleUploadedFile("support.txt", SUPPORT_RESUME_TEXT, content_type="text/plain"),
                "save_to_profile": "false",
                "replace_profile_resume": "false",
            },
            format="multipart",
        )
        self.assertEqual(r2.status_code, status.HTTP_201_CREATED)
        self.assertEqual(ApplicantResume.objects.filter(user_id=self.applicant_uuid).count(), 1)
        self.assertEqual(ApplicantResume.objects.get(user_id=self.applicant_uuid).original_filename, "backend.txt")

        # 3rd inline apply with replace_profile_resume=true replaces the saved profile resume cleanly
        r3 = self.client.post(
            f"/api/jobs/{self.backend_job_2.id}/apply/",
            {
                "first_name": "Alex",
                "last_name": "Santos",
                "email": "alex@example.test",
                "phone": "+63 917 555 0104",
                "resume": SimpleUploadedFile("extra.txt", EXTRA_RESUME_TEXT, content_type="text/plain"),
                "replace_profile_resume": "true",
            },
            format="multipart",
        )
        self.assertEqual(r3.status_code, status.HTTP_201_CREATED)
        self.assertEqual(ApplicantResume.objects.filter(user_id=self.applicant_uuid).count(), 1)
        self.assertEqual(ApplicantResume.objects.get(user_id=self.applicant_uuid).original_filename, "extra.txt")

    @patch("apps.jobs.views.account_email_is_confirmed", return_value=True)
    @patch("apps.resumes.tasks._schedule_background_drain")
    def test_authorization_isolation_for_profile_resumes(self, _mock_drain, _mock_confirmed):
        upload = self._upload_profile_resume(BACKEND_RESUME_TEXT, "backend.txt", label="Private CV")
        saved_id = upload.data["id"]

        # Another applicant cannot view, rename, delete, download, or apply with saved_id
        self.client.force_authenticate(self.other_user)
        self.assertEqual(self.client.get(f"/api/profile/resumes/{saved_id}/").status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(self.client.patch(f"/api/profile/resumes/{saved_id}/", {"label": "Hacked"}, format="json").status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(self.client.delete(f"/api/profile/resumes/{saved_id}/").status_code, status.HTTP_404_NOT_FOUND)
        apply_hijack = self.client.post(
            f"/api/jobs/{self.backend_job.id}/apply/",
            {
                "first_name": "Jamie",
                "last_name": "Reyes",
                "email": "jamie@example.test",
                "phone": "+63 917 555 0199",
                "saved_resume_id": saved_id,
            },
            format="multipart",
        )
        self.assertEqual(apply_hijack.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("saved_resume_id", apply_hijack.data)

        # Recruiter cannot access /api/profile/resumes/
        self.client.force_authenticate(self.recruiter)
        self.assertEqual(self.client.get("/api/profile/resumes/").status_code, status.HTTP_403_FORBIDDEN)

    @patch("apps.applications.job_recommendations._cached_embeddings", return_value={})
    @patch("apps.resumes.tasks._schedule_background_drain")
    @patch("apps.resumes.services.analyze_resume_with_gemini", side_effect=_fake_gemini_extraction)
    def test_single_profile_resume_recommendations_before_any_application_and_after_replace(
        self, _mock_extract, _mock_drain, _mock_embeddings
    ):
        # Upload Backend resume with 0 applications submitted
        r1 = self._upload_profile_resume(BACKEND_RESUME_TEXT, "backend.txt")
        self.assertEqual(r1.status_code, status.HTTP_201_CREATED)

        # While still PENDING, recommended-jobs reports has_pending_profile_resumes=True
        pending_resp = self.client.get("/api/applications/recommended-jobs/")
        self.assertEqual(pending_resp.status_code, status.HTTP_200_OK)
        self.assertFalse(pending_resp.data["profile_available"])
        self.assertTrue(pending_resp.data["has_pending_profile_resumes"])

        # Drain PARSE_PROFILE worker
        while run_next_resume_work():
            pass

        rec_resp = self.client.get("/api/applications/recommended-jobs/")
        self.assertEqual(rec_resp.status_code, status.HTTP_200_OK)
        self.assertTrue(rec_resp.data["profile_available"])
        self.assertEqual(rec_resp.data["source_type"], "profile_resume")
        self.assertEqual(rec_resp.data["source_resume"]["original_filename"], "backend.txt")
        self.assertFalse(rec_resp.data["has_pending_profile_resumes"])

        job_ids = {item["job"]["id"] for item in rec_resp.data["results"]}
        self.assertIn(self.backend_job.id, job_ids)

        # Replace profile resume with Support CV -> recommendations switch immediately
        r2 = self._upload_profile_resume(SUPPORT_RESUME_TEXT, "support.txt", replace=True)
        self.assertEqual(r2.status_code, status.HTTP_201_CREATED)
        while run_next_resume_work():
            pass

        rec_resp_2 = self.client.get("/api/applications/recommended-jobs/")
        self.assertEqual(rec_resp_2.status_code, status.HTTP_200_OK)
        self.assertEqual(rec_resp_2.data["source_type"], "profile_resume")
        self.assertEqual(rec_resp_2.data["source_resume"]["original_filename"], "support.txt")
        job_ids_2 = {item["job"]["id"] for item in rec_resp_2.data["results"]}
        self.assertIn(self.support_job.id, job_ids_2)
