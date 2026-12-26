from uuid import uuid4

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from apps.accounts.models import UserRole
from apps.applications.models import Application, ApplicationStatus
from apps.companies.models import Company
from apps.jobs.models import Job, JobStatus
from apps.resumes.models import MatchResult, ProcessingStatus, Resume


class JobRecommendationTests(TestCase):
    def setUp(self):
        cache.clear()
        self.company = Company.objects.create(name='Original Company')
        self.other_company = Company.objects.create(name='Another Company')
        self.owner = self.applicant()
        self.original_job = self.create_job('Original opening', ['Python'])
        self.application = Application.objects.create(
            job=self.original_job, user_id=self.owner.supabase_id, first_name='Alex', last_name='Morgan',
            email='alex@example.test', phone='09123456789', status=ApplicationStatus.REJECTED,
            rejection_note='Internal hiring decision',
        )
        self.resume = Resume.objects.create(
            application=self.application, original_filename='resume.txt', processing_status=ProcessingStatus.COMPLETED,
            redacted_text='EXPERIENCE\nDeveloped Python and Django services.\nEDUCATION\nBS Computer Science',
            extracted_skills=['Python', 'Django'], extracted_education=['BS Computer Science'], extracted_experience_years=3,
            redacted_data={'skills': ['Python', 'Django'], 'education': ['BS Computer Science'], 'total_experience_years': 3},
            extracted_text='Alex Morgan alex@example.test 09123456789',
        )
        self.match = MatchResult.objects.create(
            application=self.application, match_score=12.7, explanation='Internal AI explanation',
            ai_insights={'hidden': 'private recruiter analysis'},
            evaluation_snapshot={'candidate_profile': {
                'skills': ['Python', 'Django'], 'education': ['BS Computer Science'], 'total_experience_years': 3,
                'experience': [{'title': 'Backend Engineer', 'duration_years': 3, 'duties': 'Developed Python and Django services.'}],
            }},
        )
        self.client = APIClient()
        self.url = f'/api/applications/{self.application.pk}/suggested-jobs/'

    def applicant(self):
        identity = uuid4()
        user = User.objects.create_user(username=str(identity))
        user.role = 'applicant'
        user.supabase_id = str(identity)
        UserRole.objects.create(user=user, supabase_user_id=identity, role='applicant')
        return user

    def create_job(self, title, required, *, company=None, **kwargs):
        return Job.objects.create(
            title=title, company=company or self.company, department='Engineering', required_skills=required,
            **{'minimum_experience': 'No experience required', 'education_requirement': '', **kwargs},
        )

    def get_results(self, query=''):
        self.client.force_authenticate(self.owner)
        response = self.client.get(self.url + query)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn('private, no-store', response['Cache-Control'])
        return response.data

    def test_owner_and_rejected_status_required(self):
        self.assertEqual(self.client.get(self.url).status_code, 401)
        self.client.force_authenticate(self.applicant())
        self.assertEqual(self.client.get(self.url).status_code, 404)
        recruiter = User.objects.create_user(username='recruiter')
        recruiter.role = 'recruiter'
        UserRole.objects.create(user=recruiter, role='recruiter', company=self.company)
        self.client.force_authenticate(recruiter)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.client.force_authenticate(self.owner)
        Application.objects.filter(pk=self.application.pk).update(status=ApplicationStatus.SHORTLISTED)
        self.assertEqual(self.client.get(self.url).status_code, 409)

    def test_platform_wide_ranked_paginated_public_results_exclude_ineligible_jobs(self):
        strongest = self.create_job('Backend Engineer', ['Python', 'Django'], company=self.other_company,
                                    minimum_experience='2 years', education_requirement='BS Computer Science')
        good = self.create_job('Web Developer', ['Python', 'PostgreSQL'], preferred_skills=['Django'])
        potential = self.create_job('Automation Developer', ['Python', 'Terraform', 'Kubernetes'])
        already_applied = self.create_job('Already applied', ['Python', 'Django'])
        Application.objects.create(job=already_applied, user_id=self.owner.supabase_id, first_name='Alex', last_name='Morgan', email='alex@example.test')
        for status in (JobStatus.DRAFT, JobStatus.CLOSED, JobStatus.ARCHIVED):
            self.create_job(f'Unavailable {status}', ['Python'], status=status)
        self.create_job('Mandatory nursing credentials', ['Python', 'Registered Nurse'])
        self.create_job('Registered Nurse', ['Python'])
        self.create_job('No evidence', ['Pharmacy', 'Floristry'])
        self.create_job('No requirements', [])
        for i in range(25):
            self.create_job(f'Unrelated newer position {i}', ['Welding', 'Scaffolding'])
        before_count = Application.objects.count()
        before_matches = MatchResult.objects.count()

        data = self.get_results('?page_size=1')
        self.assertEqual(data['count'], 3)
        self.assertTrue(data['profile_available'])
        first = data['results'][0]
        self.assertEqual(first['job']['id'], strongest.pk)
        self.assertEqual(first['job']['company_name'], self.other_company.name)
        self.assertEqual(first['fit_rating'], 'STRONG')
        self.assertIn('Python', str(first['reasons']))
        self.assertTrue(data['next'])
        second = self.get_results('?page=2&page_size=1')['results'][0]
        self.assertEqual(second['job']['id'], good.pk)
        self.assertEqual(second['fit_rating'], 'GOOD')
        self.assertIn('PostgreSQL', str(second['considerations']))
        third = self.get_results('?page=3&page_size=1')['results'][0]
        self.assertEqual(third['job']['id'], potential.pk)
        self.assertEqual(third['fit_rating'], 'POTENTIAL')
        self.assertEqual(set(first), {'job', 'fit_rating', 'reasons', 'considerations'})
        for secret in ('match_score', 'rubric_weights', 'evaluation_snapshot', '12.7', 'private recruiter analysis', 'Internal hiring decision', 'alex@example.test', '09123456789'):
            self.assertNotIn(secret, str(data))
        self.assertEqual(Application.objects.count(), before_count)
        self.assertEqual(MatchResult.objects.count(), before_matches)
        self.match.refresh_from_db()
        self.assertEqual(self.match.match_score, 12.7)

    def test_snapshot_available_during_retry_but_purged_resume_unavailable(self):
        job = self.create_job('Python Engineer', ['Python'])
        Resume.objects.filter(pk=self.resume.pk).update(processing_status=ProcessingStatus.PROCESSING, redacted_text='Changing resume extraction')
        data = self.get_results()
        self.assertIn(job.pk, [item['job']['id'] for item in data['results']])
        Resume.objects.filter(pk=self.resume.pk).update(processing_status=ProcessingStatus.PURGED)
        data = self.get_results()
        self.assertFalse(data['profile_available'])
        self.assertEqual(data['count'], 0)

    def test_legacy_processed_resume_and_missing_credential(self):
        MatchResult.objects.filter(pk=self.match.pk).update(evaluation_snapshot={})
        job = self.create_job('Python Engineer', ['Python'])
        credential_job = self.create_job('Nursing role', ['Python', 'Registered Nurse'])
        data = self.get_results()
        self.assertIn(job.pk, [item['job']['id'] for item in data['results']])
        self.assertNotIn(credential_job.pk, [item['job']['id'] for item in data['results']])

        Resume.objects.filter(pk=self.resume.pk).update(
            redacted_text='EXPERIENCE\nDeveloped Python reports.\nCERTIFICATIONS\nNot a registered nurse.',
            redacted_data={'skills': ['Python'], 'certifications': ['Registered Nurse']},
        )
        data = self.get_results()
        self.assertNotIn(credential_job.pk, [item['job']['id'] for item in data['results']])

    def test_no_profile_and_no_matching_jobs_are_distinct(self):
        self.assertEqual(self.get_results()['count'], 0)
        self.assertTrue(self.get_results()['profile_available'])
        self.match.delete()
        Resume.objects.filter(pk=self.resume.pk).update(processing_status=ProcessingStatus.FAILED, redacted_data={}, redacted_text='', extracted_skills=[], extracted_education=[])
        data = self.get_results()
        self.assertFalse(data['profile_available'])
        self.assertEqual(data['results'], [])

    def test_different_qualification_profiles_produce_different_recommendations(self):
        developer = self.create_job('Software Engineer', ['Python', 'Django'])
        nurse = self.create_job('Registered Nurse', ['Registered Nurse', 'Patient care'],
                                company=self.other_company, education_requirement='BS Nursing')
        developer_ids = [item['job']['id'] for item in self.get_results()['results']]
        self.assertIn(developer.pk, developer_ids)
        self.assertNotIn(nurse.pk, developer_ids)

        other = self.applicant()
        nursing_application = Application.objects.create(
            job=self.original_job, user_id=other.supabase_id, first_name='Sam', last_name='Lee',
            email='sam@example.test', status=ApplicationStatus.REJECTED,
        )
        Resume.objects.create(
            application=nursing_application, processing_status=ProcessingStatus.COMPLETED,
            redacted_text='EXPERIENCE\nProvided patient care.\nCERTIFICATIONS\nRegistered Nurse\nEDUCATION\nBS Nursing',
            redacted_data={'skills': ['Patient care'], 'certifications': ['Registered Nurse'], 'education': ['BS Nursing']},
        )
        self.client.force_authenticate(other)
        data = self.client.get(f'/api/applications/{nursing_application.pk}/suggested-jobs/').data
        ids = [item['job']['id'] for item in data['results']]
        self.assertIn(nurse.pk, ids)
        self.assertNotIn(developer.pk, ids)
        nursing_result = next(item for item in data['results'] if item['job']['id'] == nurse.pk)
        self.assertIn('Confirm credential validity', str(nursing_result['considerations']))
