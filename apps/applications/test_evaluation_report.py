import json
from types import SimpleNamespace
from unittest.mock import patch

import pymupdf
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.accounts.models import SecurityEvent, UserRole
from apps.applications.models import Application, ApplicationStatus
from apps.companies.models import Company
from apps.jobs.models import Job
from apps.resumes.models import MatchResult, Resume
from apps.resumes.evaluation_snapshot import record_calculation
from apps.resumes.services import process_resume_and_calculate_match


class EvaluationReportTests(TestCase):
    def setUp(self):
        self.company = Company.objects.create(name='Acme Engineering')
        self.job = Job.objects.create(
            company=self.company, title='Backend Engineer', department='Engineering',
            description='Develop dependable systems.', required_skills=['Python', 'PostgreSQL'],
            preferred_skills=['Docker'], minimum_experience='2 years',
            rubric_weights={'required_skills': 50, 'experience': 20, 'education': 10, 'preferred_skills': 10, 'projects': 10},
        )
        self.app = Application.objects.create(job=self.job, first_name='Jane', last_name='Reyes', email='jane@example.test')
        self.resume = Resume.objects.create(
            application=self.app, original_filename='resume.txt', processing_status='COMPLETED',
            extracted_text='Developed Python APIs and tools.', redacted_text='Developed Python APIs and tools.',
            extracted_skills=['Python'], extracted_education=['BS Computer Science'], extracted_experience_years=2,
            redacted_data={'schema_version': '2.2', 'skills': ['Python'], 'education': ['BS Computer Science'], 'total_experience_years': 2},
        )
        self.recruiter = self.create_recruiter('recruiter', self.company)
        self.client = APIClient()
        self.url = f'/api/applications/{self.app.pk}/evaluation-report/'

    def create_recruiter(self, username, company):
        user = User.objects.create_user(username=username)
        user.role = 'recruiter'
        UserRole.objects.create(user=user, company=company, role='recruiter')
        return user

    def get_pdf(self):
        self.client.force_authenticate(self.recruiter)
        response = self.client.post(self.url, {}, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertIn('private, no-store', response['Cache-Control'])
        self.assertIn(self.app.candidate_code, response['Content-Disposition'])
        with pymupdf.open(stream=response.content, filetype='pdf') as doc:
            return ' '.join(' '.join(page.get_text().split()) for page in doc), len(doc)

    def test_permissions_and_no_completed_result(self):
        self.assertEqual(self.client.post(self.url).status_code, 401)
        applicant = User.objects.create_user(username='applicant')
        self.client.force_authenticate(applicant)
        self.assertEqual(self.client.post(self.url).status_code, 403)
        other = self.create_recruiter('other', Company.objects.create(name='Other'))
        self.client.force_authenticate(other)
        self.assertEqual(self.client.post(self.url).status_code, 404)
        self.client.force_authenticate(self.recruiter)
        self.assertEqual(self.client.post(self.url).status_code, 409)
        self.assertFalse(SecurityEvent.objects.filter(action='application.evaluation_report_export').exists())

    def test_legacy_zero_score_and_abridged_evidence(self):
        match = MatchResult.objects.create(
            application=self.app, match_score=0, ai_insights={
                'band': 'Strong', 'must_have_breakdown': [
                    {'skill': 'Python', 'status': 'met', 'evidence': 'Developed Python APIs and tools.', 'source': 'Experience'},
                    {'skill': 'PostgreSQL', 'status': 'unclear', 'evidence': 'Unsupported quotation <tag> & evidence'},
                    {'skill': 'Extended requirement', 'status': 'unclear', 'evidence': 'Extended evidence statement ' * 250 + 'End of extended evidence'},
                ], 'other_evidence': ['Long stored evidence ' * 500],
                'strengths': [{'skill': 'Python', 'evidence': 'Developed Python APIs and tools.', 'source': 'Experience'}],
                'key_pinpoints': [{'headline': 'Python project', 'evidence': 'Developed Python APIs and tools.', 'source': 'Experience'}],
                'reference_calculation': {'raw_score': 80, 'final_match': 80},
            },
        )
        Resume.objects.filter(pk=self.resume.pk).update(processing_status='PROCESSING')
        before = match.updated_at
        with patch('apps.resumes.services.process_resume_and_calculate_match') as evaluate:
            text, pages = self.get_pdf()
        evaluate.assert_not_called()
        self.assertLessEqual(pages, 2)
        for value in ('Jane Reyes', '0%', 'Weak match', 'Historical calculation unavailable', 'Saved reference calculation (unverified)',
                      'Excerpt located in currently stored resume text', 'Excerpt not located', 'Unsupported quotation <tag> & evidence', 'Selected findings only'):
            self.assertIn(value, text)
        self.assertEqual(text.count('Developed Python APIs and tools.'), 1)
        self.assertIn('...', text)
        self.assertNotIn('End of extended evidence', text)
        self.assertNotIn('Long stored evidence', text)
        self.assertNotIn('jane@example.test', text)
        match.refresh_from_db()
        self.assertEqual(match.updated_at, before)
        self.assertEqual(match.match_score, 0)
        event = SecurityEvent.objects.get(action='application.evaluation_report_export')
        self.assertEqual(event.object_id, str(self.app.pk))
        self.assertTrue(event.details['identity_disclosed'])
        self.app.refresh_from_db()
        self.assertEqual(self.app.status, ApplicationStatus.SUBMITTED)

    @override_settings(ENABLE_GEMINI_PROCESSING=False)
    def test_deterministic_snapshot_preserves_custom_calculation_after_job_edit(self):
        with (
            patch('apps.resumes.services.match_skills_flexibly', return_value=(['Python'], ['PostgreSQL'], 80, 60)),
            patch('apps.resumes.services.calculate_capped_experience_score', return_value=70),
            patch('apps.resumes.services.evaluate_education_relevance', return_value=90),
            patch('apps.resumes.services.evaluate_project_relevance', return_value=50),
            patch('apps.resumes.services.calculate_semantic_content_score', return_value=90),
        ):
            match = process_resume_and_calculate_match(self.app)
        self.assertEqual(match.match_score, 71.8)
        calculation = match.evaluation_snapshot['calculation']
        self.assertEqual(calculation['components'][0]['weight'], 0.5)
        self.assertEqual(calculation['components'][0]['contribution'], 40)
        self.assertEqual(calculation['raw_score'], 75.6)
        self.assertEqual(calculation['penalty_multiplier'], 0.95)
        self.assertEqual(calculation['final_score'], match.match_score)
        Job.objects.filter(pk=self.job.pk).update(title='Edited job', required_skills=['New requirement'], rubric_weights={})
        text, pages = self.get_pdf()
        self.assertEqual(pages, 1)
        for value in ('Backend Engineer', 'PostgreSQL', '50%', '75.6%', '0.95', '71.8%', 'Deterministic fallback'):
            self.assertIn(value, text)
        self.assertNotIn('Edited job', text)
        self.assertNotIn('New requirement', text)

    @override_settings(ENABLE_GEMINI_PROCESSING=True)
    def test_ai_snapshot_includes_model_and_service_eligibility_gate(self):
        # AI calculation has a positive rubric result, but the service imposes
        # its additional eligibility gate when the first three scores are zero.
        model_result = {
            'required_skill_score': 0, 'experience_score': 0, 'education_score': 0,
            'preferred_skill_score': 100, 'project_score': 100, 'semantic_match_score': 100,
            'matched_skills': ['Python'], 'missing_skills': [],
            'must_have_breakdown': [{'skill': 'Python', 'status': 'met', 'evidence': 'Developed Python APIs and tools.', 'source': 'Experience'}],
        }
        with (
            patch('apps.resumes.gemini_service.get_gemini_client', return_value=object()),
            patch('apps.resumes.gemini_service.generate_content_with_retry', return_value=SimpleNamespace(text=json.dumps(model_result))),
        ):
            match = process_resume_and_calculate_match(self.app)
        calculation = match.evaluation_snapshot['calculation']
        self.assertEqual(calculation['method'], 'AI-assisted rubric')
        self.assertEqual(calculation['model'], 'gemini-2.5-flash-lite')
        self.assertEqual(calculation['raw_score'], 28)
        self.assertEqual(calculation['post_penalty_score'], 28)
        self.assertEqual(calculation['final_score'], 0)
        self.assertEqual(match.match_score, 0)
        self.assertIn('Required skills, experience and education scores are all zero', calculation['gates'])
        self.assertTrue(match.evaluation_snapshot['source_checks']['Developed Python APIs and tools.'])
        text, pages = self.get_pdf()
        self.assertLessEqual(pages, 2)
        self.assertIn('gemini-2.5-flash-lite', text)
        self.assertIn('Eligibility gates', text)
        self.assertIn('Excerpt located at evaluation time', text)

    def test_extensive_report_is_limited_to_two_pages(self):
        long_qualification = 'Advanced technical capability ' * 30
        long_excerpt = 'Quantified achievement ' * 80
        required = [f'Requirement {i}: {long_qualification}' for i in range(20)]
        Application.objects.filter(pk=self.app.pk).update(first_name='W' * 100, last_name='W' * 100)
        Job.objects.filter(pk=self.job.pk).update(title='W' * 255, description='EXHAUSTIVE JOB DESCRIPTION ' * 100)
        Company.objects.filter(pk=self.company.pk).update(name='W' * 255)
        MatchResult.objects.create(application=self.app, match_score=72.5, ai_insights={
            'why_this_score': 'Candidate demonstrates relevant qualifications. ' * 100,
            'must_have_breakdown': [
                {'skill': skill, 'status': 'met' if i < 10 else 'missing', 'evidence': f'{i} {long_excerpt}', 'note': 'Detailed finding ' * 100}
                for i, skill in enumerate(required)
            ],
            'interview_guide': [{'question': 'UNNECESSARY INTERVIEW GUIDANCE ' * 500}],
        })
        text, pages = self.get_pdf()
        self.assertLessEqual(pages, 2)
        self.assertIn('72.5%', text)
        self.assertIn('Key strengths', text)
        self.assertIn('Important gaps & checks', text)
        self.assertIn('Selected findings only', text)
        self.assertNotIn('EXHAUSTIVE JOB DESCRIPTION', text)
        self.assertNotIn('UNNECESSARY INTERVIEW GUIDANCE', text)

    def test_extensive_snapshot_retains_calculation_and_eligibility_gates(self):
        Application.objects.filter(pk=self.app.pk).update(first_name='W' * 100, last_name='M' * 100)
        Company.objects.filter(pk=self.company.pk).update(name='W' * 255)
        gate = 'Regulated role requires a nonzero required skills and education score'
        requirements = [f'Mandatory credential {i} ' + 'W' * 260 for i in range(12)]
        strengths = [f'Qualification {i} ' + 'W' * 260 for i in range(12)]
        calculation = record_calculation(
            scores=(0, 80, 0, 90, 90), weights=(0.4, 0.25, 0.15, 0.1, 0.1), preset='Regulated',
            method='AI-assisted rubric', model='gemini-2.5-flash-lite', semantic_score=80,
            rubric_total=38, blended_score=42.2, raw_score=42.2, penalty_multiplier=0.85,
            missing_requirements=requirements, gates=[gate], final_score=0,
        )
        MatchResult.objects.create(application=self.app, match_score=0, ai_insights={
            'why_this_score': 'W' * 3500,
            'must_have_breakdown': [{'skill': item, 'status': 'missing', 'evidence': 'W' * 5000, 'note': 'W' * 5000} for item in requirements],
            'preferred_breakdown': [{'skill': item, 'status': 'met', 'evidence': f'{i}' + 'W' * 5000} for i, item in enumerate(strengths)],
            'action_needed': 'Request the mandatory license.',
        }, evaluation_snapshot={
            'job': {'title': 'W' * 255, 'required_skills': requirements},
            'candidate_profile': {'education': ['W' * 1000], 'certifications': ['W' * 1000], 'total_experience_years': 8},
            'calculation': calculation,
        })
        text, pages = self.get_pdf()
        self.assertLessEqual(pages, 2)
        for value in (gate, 'Official final score', '0%', '42.2%', '0.85', 'gemini-2.5-flash-lite', 'Selected findings only'):
            self.assertIn(value, text)
