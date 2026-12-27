from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from apps.accounts.models import UserRole
from apps.applications.job_recommendations import DiscoveryProfile, recommend_jobs
from apps.applications.models import Application, ApplicationStatus
from apps.companies.models import Company
from apps.jobs.management.commands.seed_data import MULTI_INDUSTRY_JOBS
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
        defaults = {
            'department': 'Engineering',
            'minimum_experience': 'No experience required',
            'education_requirement': '',
            **kwargs,
        }
        return Job.objects.create(
            title=title, company=company or self.company, required_skills=required, **defaults,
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

    def test_compound_skills_and_preferred_credentials_match_accurately(self):
        bpo_user = self.applicant()
        bpo_app = Application.objects.create(
            job=self.original_job, user_id=bpo_user.supabase_id, first_name='Andrea', last_name='Reyes',
            email='andrea@example.test', status=ApplicationStatus.REJECTED,
        )
        Resume.objects.create(
            application=bpo_app, processing_status=ProcessingStatus.COMPLETED,
            redacted_text=(
                'PROFESSIONAL SUMMARY\nCustomer Support Specialist with 2+ years of experience. Consistently achieved 95%+ CSAT.\n'
                'KEY SKILLS\nCustomer Service, Troubleshooting, Zendesk, Salesforce Service Cloud, English Fluency\n'
                'EXPERIENCE\nCustomer Support Specialist (Jan 2024 - Present)\n'
                '• Handled inbound voice and chat support calls and logged tickets in Zendesk.\n'
                '• Troubleshot billing and account access issues with 96% first-call resolution rate.\n'
                'EDUCATION\nBachelor of Arts in Communication'
            ),
            redacted_data={
                'skills': ['Customer Service', 'Troubleshooting', 'Zendesk', 'Salesforce'],
                'education': ['Bachelor of Arts in Communication'],
                'total_experience_years': 2.5,
            },
        )
        support_job = self.create_job(
            'Omnichannel Customer Support Representative',
            [
                'Customer Service & Empathy',
                'Inbound Voice & Chat Support',
                'English Written & Verbal Fluency',
                'Ticketing Systems (Zendesk)',
                'Issue Troubleshooting',
            ],
            department='BPO & Customer Support',
            minimum_experience='0-1 year',
            education_requirement='High School Diploma or completed at least 2 years of college',
            description='Respond to inbound voice and chat inquiries, troubleshoot billing issues, and log tickets in Zendesk.',
        )
        tier2_job = self.create_job(
            'Technical Support Specialist (Tier 2 SaaS)',
            [
                'Tier 2 Technical Troubleshooting',
                'Zendesk & Jira Escalations',
                'SaaS Application Support',
                'SLA Management',
            ],
            department='BPO & Customer Support',
            minimum_experience='1-2 years',
            education_requirement='College graduate or equivalent technical support experience',
            description='Diagnose escalated technical support tickets in Zendesk and troubleshoot customer issues.',
        )
        self.client.force_authenticate(bpo_user)
        data = self.client.get(f'/api/applications/{bpo_app.pk}/suggested-jobs/').data
        by_id = {item['job']['id']: item for item in data['results']}
        self.assertIn(support_job.pk, by_id)
        self.assertEqual(by_id[support_job.pk]['fit_rating'], 'STRONG')
        self.assertIn(tier2_job.pk, by_id)

        # Preferred credential in education_requirement should NOT exclude a non-CPA finance applicant,
        # whereas a mandatory PRC CPA requirement MUST still exclude them.
        finance_user = self.applicant()
        finance_app = Application.objects.create(
            job=self.original_job, user_id=finance_user.supabase_id, first_name='Marco', last_name='Cruz',
            email='marco@example.test', status=ApplicationStatus.REJECTED,
        )
        Resume.objects.create(
            application=finance_app, processing_status=ProcessingStatus.COMPLETED,
            redacted_text=(
                'EXPERIENCE\nFinancial Analyst (2020 - Present)\n'
                '• Built three-statement financial models, annual budgets, and P&L variance reports in Excel.\n'
                '• Prepared general ledger reconciliations and executive financial reporting packs.\n'
                'EDUCATION\nBachelor of Science in Finance'
            ),
            redacted_data={
                'skills': ['Financial Modeling', 'Budgeting', 'Variance Analysis', 'Excel', 'General Ledger'],
                'education': ['BS Finance'],
                'total_experience_years': 5.0,
            },
        )
        fpa_preferred_cpa = self.create_job(
            'Senior FP&A Manager',
            ['Financial Modeling & Forecasting', 'Budgeting & Variance Analysis', 'Advanced Microsoft Excel'],
            department='Finance & Accounting',
            minimum_experience='5+ years',
            education_requirement='BS in Accountancy, Finance, or Economics; active PRC CPA or CFA charter strongly preferred',
        )
        mandatory_cpa_job = self.create_job(
            'General Ledger Accountant',
            ['General Ledger Accounting', 'Advanced Microsoft Excel'],
            department='Finance & Accounting',
            minimum_experience='2-3 years',
            education_requirement='BS in Accountancy with active PRC Certified Public Accountant (CPA) License',
        )
        self.client.force_authenticate(finance_user)
        finance_data = self.client.get(f'/api/applications/{finance_app.pk}/suggested-jobs/').data
        finance_ids = [item['job']['id'] for item in finance_data['results']]
        self.assertIn(fpa_preferred_cpa.pk, finance_ids)
        self.assertNotIn(mandatory_cpa_job.pk, finance_ids)

    def test_seeded_multi_industry_catalog_accuracy_and_isolation(self):
        seeded_jobs = [SimpleNamespace(pk=idx + 1, **entry) for idx, entry in enumerate(MULTI_INDUSTRY_JOBS)]
        regulated_fixtures = [
            SimpleNamespace(
                pk=1001,
                title='Registered Staff Nurse (ICU / General Ward)',
                department='Healthcare & Medical',
                description='Deliver bedside nursing care and administer IV medications.',
                minimum_experience='1-2 years',
                education_requirement='BS in Nursing with active PRC Registered Nurse (RN) License',
                required_skills=['PRC Registered Nurse', 'Bedside Patient Care', 'IV Therapy'],
                preferred_skills=['BLS / ACLS Certified'],
                status=JobStatus.PUBLISHED,
            ),
            SimpleNamespace(
                pk=1002,
                title='Certified Public Accountant (CPA) – General Ledger',
                department='Finance & Accounting',
                description='Prepare PFRS/IFRS financial statements and BIR tax returns.',
                minimum_experience='2-3 years',
                education_requirement='BS in Accountancy with active PRC Certified Public Accountant (CPA) License',
                required_skills=['PRC CPA', 'General Ledger Accounting', 'BIR Tax Preparation'],
                preferred_skills=['SAP'],
                status=JobStatus.PUBLISHED,
            ),
        ]
        dev_user = self.applicant()
        dev_app = Application.objects.create(
            job=self.original_job, user_id=dev_user.supabase_id, first_name='Juan', last_name='Dela Cruz',
            email='juan@example.test', status=ApplicationStatus.REJECTED,
        )
        Resume.objects.create(
            application=dev_app, processing_status=ProcessingStatus.COMPLETED,
            redacted_text=(
                'SUMMARY\nLinux Systems and Kubernetes DevSecOps Engineer with 5+ years of hands-on experience.\n'
                'SKILLS\nLinux, RHEL, Ubuntu, TCP/IP, BGP, OSPF, VPN, SD-WAN, Kubernetes, RKE2, Helm, Terraform, '
                'Ansible, GitLab CI, GitHub Actions, Trivy, RBAC, Prometheus, Grafana, Bash, Python, Wireshark\n'
                'EXPERIENCE\nInfrastructure & DevSecOps Engineer (2020 - Present)\n'
                '• Designed, deployed, and hardened Linux systems and BGP/OSPF/VPN/SD-WAN transport networks.\n'
                '• Deployed and maintained Kubernetes clusters (K8s, RKE2), NGINX ingress, RBAC, and GitHub Actions CI/CD pipelines.\n'
                '• Built monitoring and logging dashboards with Prometheus, Grafana, and Zabbix.\n'
                'EDUCATION\nBachelor of Science in Information Technology (BSIT)'
            ),
            redacted_data={
                'skills': [
                    'Linux', 'RHEL', 'Ubuntu', 'TCP/IP', 'BGP', 'OSPF', 'VPN', 'SD-WAN',
                    'Kubernetes', 'Helm', 'Terraform', 'Ansible', 'GitLab CI', 'GitHub Actions',
                    'Trivy', 'RBAC', 'Prometheus', 'Grafana', 'Bash', 'Python',
                ],
                'education': ['BS Information Technology'],
                'total_experience_years': 5.0,
            },
        )
        profile = DiscoveryProfile.from_application(dev_app)
        results = recommend_jobs(profile, seeded_jobs + regulated_fixtures)
        by_title = {item.job.title: item for item in results}

        self.assertIn('Linux Systems and Network Engineer (Tactical & Enterprise Transport)', by_title)
        self.assertIn('Kubernetes Platform and DevSecOps Engineer', by_title)
        # Unrelated non-IT and regulated roles must remain excluded.
        for excluded_title in (
            'Sales Executive – Showroom-Based Sales (MCARS PH)',
            'Registered Staff Nurse (ICU / General Ward)',
            'Certified Public Accountant (CPA) – General Ledger',
        ):
            self.assertNotIn(excluded_title, by_title)

    def test_semantic_embeddings_boost_transferable_roles_and_use_cache(self):
        transferable = self.create_job(
            'Platform Reliability Associate',
            ['Incident Triage', 'Observability Dashboards'],
            department='Information Technology',
            description='Investigate backend service outages, review server logs, and collaborate with software developers.',
        )
        unrelated = self.create_job(
            'Pastry Chef',
            ['Sourdough Fermentation', 'Cake Decorating'],
            department='Culinary',
            description='Bake artisanal pastries and manage kitchen oven schedules.',
        )
        profile = DiscoveryProfile.from_application(self.application)

        def fake_embed_content(client, model, contents, config=None, **kwargs):
            embeddings = []
            for text in contents:
                if 'Pastry' in text or 'Sourdough' in text:
                    vec = [0.0, 1.0, 0.0]
                elif 'Platform Reliability' in text or 'Observability' in text:
                    vec = [0.82, 0.57, 0.0]
                else:
                    # Candidate profile vector
                    vec = [1.0, 0.0, 0.0]
                embeddings.append(SimpleNamespace(values=vec))
            return SimpleNamespace(embeddings=embeddings)

        cache.clear()
        with patch('apps.applications.job_recommendations.get_gemini_client', return_value=object()), \
             patch('apps.applications.job_recommendations.embed_content_with_retry', side_effect=fake_embed_content) as mock_embed:
            first_run = recommend_jobs(profile, [transferable, unrelated])
            second_run = recommend_jobs(profile, [transferable, unrelated])

        self.assertEqual([item.job.pk for item in first_run], [transferable.pk])
        self.assertEqual([item.job.pk for item in second_run], [transferable.pk])
        self.assertEqual(mock_embed.call_count, 1)

        # On embedding API error, engine falls back deterministically without raising and caches cooldown.
        cache.clear()
        direct_job = self.create_job('Python Backend Developer', ['Python', 'Django'])
        with patch('apps.applications.job_recommendations.get_gemini_client', return_value=object()), \
             patch('apps.applications.job_recommendations.embed_content_with_retry', side_effect=RuntimeError('offline')) as mock_fail:
            fallback_first = recommend_jobs(profile, [direct_job])
            fallback_second = recommend_jobs(profile, [direct_job])

        self.assertEqual([item.job.pk for item in fallback_first], [direct_job.pk])
        self.assertEqual([item.job.pk for item in fallback_second], [direct_job.pk])
        self.assertEqual(mock_fail.call_count, 1)

    def test_portal_recommended_jobs_endpoint_auth_latest_profile_and_privacy(self):
        portal_url = '/api/applications/recommended-jobs/'
        self.assertEqual(self.client.get(portal_url).status_code, 401)

        recruiter = User.objects.create_user(username='portal-recruiter')
        recruiter.role = 'recruiter'
        UserRole.objects.create(user=recruiter, role='recruiter', company=self.company)
        self.client.force_authenticate(recruiter)
        self.assertEqual(self.client.get(portal_url).status_code, 403)

        # Applicant with no applications yet gets profile_available=False.
        fresh_applicant = self.applicant()
        self.client.force_authenticate(fresh_applicant)
        empty_resp = self.client.get(portal_url)
        self.assertEqual(empty_resp.status_code, 200)
        self.assertIn('private, no-store', empty_resp['Cache-Control'])
        self.assertFalse(empty_resp.data['profile_available'])
        self.assertEqual(empty_resp.data['results'], [])

        # Applicant with a non-rejected (UNDER_REVIEW) application still gets portal recommendations,
        # and a newer PURGED resume falls back to the latest valid processed resume.
        Application.objects.filter(pk=self.application.pk).update(status=ApplicationStatus.UNDER_REVIEW)
        newer_job = self.create_job('Newer Applied Role', ['Python', 'Django'])
        newer_app = Application.objects.create(
            job=newer_job, user_id=self.owner.supabase_id, first_name='Alex', last_name='Morgan',
            email='alex@example.test', status=ApplicationStatus.UNDER_REVIEW,
        )
        Resume.objects.create(
            application=newer_app, original_filename='purged.pdf',
            processing_status=ProcessingStatus.PURGED,
        )
        target_job = self.create_job(
            'Backend Engineer', ['Python', 'Django'],
            company=self.other_company, minimum_experience='2 years', education_requirement='BS Computer Science',
        )

        self.client.force_authenticate(self.owner)
        resp = self.client.get(portal_url)
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertIn('private, no-store', resp['Cache-Control'])
        self.assertTrue(resp.data['profile_available'])
        self.assertEqual(resp.data['source_job_title'], self.original_job.title)
        returned_ids = [item['job']['id'] for item in resp.data['results']]
        self.assertIn(target_job.pk, returned_ids)
        self.assertNotIn(newer_job.pk, returned_ids)
        self.assertNotIn(self.original_job.pk, returned_ids)
        first = resp.data['results'][0]
        self.assertEqual(set(first), {'job', 'fit_rating', 'reasons', 'considerations'})
        for secret in ('match_score', 'rubric_weights', 'evaluation_snapshot', '12.7', 'private recruiter analysis', 'Internal hiring decision', 'alex@example.test', '09123456789'):
            self.assertNotIn(secret, str(resp.data))
