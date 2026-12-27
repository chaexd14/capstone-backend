from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.companies.models import Company
from apps.jobs.models import ArchivedJob, Job, JobStatus
from apps.jobs.serializers import JobSerializer
from apps.jobs.services import lint_job_requisition


AUREVIA_SEED_JOBS = [
    # =========================================================================
    # 1. Linux Systems and Network Engineer (Tactical & Enterprise Transport)
    # =========================================================================
    {
        "title": "Linux Systems and Network Engineer (Tactical & Enterprise Transport)",
        "department": "Information Technology",
        "employment_type": "Full-time",
        "location": "Makati City / Willing to Travel",
        "minimum_experience": "4+ years",
        "education_requirement": "BS in Information Technology, Computer Science, Computer Engineering, or equivalent hands-on experience",
        "salary_min": None,
        "salary_max": None,
        "job_overview": (
            "Priority hiring (1 open position). We are looking for a hands-on Linux Systems and Network Engineer "
            "to design, deploy, and maintain Linux-based systems and tactical/enterprise transport networks that "
            "support mission-critical operations. Work location is Makati City, Philippines with local and "
            "international travel."
        ),
        "description": (
            "• Design, deploy, and maintain Linux systems and network transport infrastructure.\n"
            "• Implement and manage tactical and enterprise connectivity (e.g., VPN, SD-WAN, BGP/OSPF).\n"
            "• Perform system hardening, security configuration, and patch management.\n"
            "• Monitor network and system performance, troubleshoot issues, and ensure high availability and reliability.\n"
            "• Support integration of field/tactical networks with enterprise and cloud environments.\n"
            "• Document configurations, changes, and operational procedures.\n"
            "• What We Offer: Competitive compensation, challenging and high-impact projects, career growth "
            "opportunities, and collaboration with an international technology team."
        ),
        "required_skills": [
            "Linux Systems Administration (RHEL / Debian / Ubuntu)",
            "Network Engineering (TCP/IP, BGP, OSPF)",
            "VPN & SD-WAN Connectivity",
            "Tactical & Enterprise Transport Networks",
            "System & Network Hardening",
            "Scripting & Automation (Bash, Python)",
            "Monitoring & Diagnostics (Zabbix, Prometheus, Grafana, Wireshark)",
        ],
        "preferred_skills": [
            "RHCE / RHCSA Certification",
            "CompTIA Security+",
            "CCNP / CCNA Certification",
            "Enterprise & Cloud Network Integration",
        ],
        "rubric_weights": {
            "required_skills": 40,
            "experience": 25,
            "education": 10,
            "preferred_skills": 15,
            "projects": 10,
        },
        "status": JobStatus.PUBLISHED,
    },
    # =========================================================================
    # 2. Sales Executive – Showroom-Based Sales (MCARS PH)
    # =========================================================================
    {
        "title": "Sales Executive – Showroom-Based Sales (MCARS PH)",
        "department": "Sales & Business Development",
        "employment_type": "Full-time",
        "location": "Malabon / Pasig (Ortigas)",
        "minimum_experience": "0-1 year",
        "education_requirement": "At least High School Graduate",
        "salary_min": None,
        "salary_max": None,
        "job_overview": (
            "Recruiting for MCARS PH. Join a growing team as a showroom-based Sales Executive with the drive to "
            "promote and sell products and services directly to walk-in and prospective clients. Office location "
            "is Cyberscape Gamma (Ardent Office), Ortigas Center, Pasig City, with showroom assignment in Malabon."
        ),
        "description": (
            "• Promote and sell automotive products and services in a professional showroom environment.\n"
            "• Engage walk-in and referred customers, understand client requirements, and recommend suitable options.\n"
            "• Deliver attentive customer service throughout the inquiry, presentation, and closing process.\n"
            "• Achieve individual and team showroom sales targets while maintaining accurate client follow-ups.\n"
            "• Participate in product training and coordinate with the sales support team on Malabon showroom assignments.\n"
            "• Exciting Benefits: Competitive compensation package (to be determined by the client), attractive "
            "incentive program and performance rewards, career growth and professional development, product training "
            "and sales support, and a dynamic, collaborative, and supportive team."
        ),
        "required_skills": [
            "Showroom-Based Sales",
            "Product Promotion & Consultative Selling",
            "Customer Service Skills",
            "Verbal & Interpersonal Communication",
            "Target-Oriented Sales Execution",
        ],
        "preferred_skills": [
            "Automotive Industry Sales Experience",
            "Retail or Showroom Sales Experience",
            "Client Relationship Management",
            "Sales Negotiation",
        ],
        "rubric_weights": {
            "required_skills": 35,
            "experience": 25,
            "education": 10,
            "preferred_skills": 15,
            "projects": 15,
        },
        "status": JobStatus.PUBLISHED,
    },
    # =========================================================================
    # 3. BPO Opportunities (Collections, RCM, Financial, Patient Care Coordinator)
    # =========================================================================
    {
        "title": "BPO Opportunities (Collections, RCM, Financial, Patient Care Coordinator)",
        "department": "BPO & Customer Support",
        "employment_type": "Shifting",
        "location": "Pasig (Ortigas) / On-site, Hybrid, or WFH",
        "minimum_experience": "6+ months",
        "education_requirement": "High School / Senior High School Diploma or College Level",
        "salary_min": None,
        "salary_max": None,
        "job_overview": (
            "Hiring experienced BPO professionals (minimum 6 months BPO experience) across four specialized tracks: "
            "Collections, Revenue Cycle Management (RCM), Financial Operations, and Patient Care Coordinator. "
            "Based at iSquare Building, Ortigas Business Center, Pasig City with on-site, hybrid, or WFH setups "
            "depending on account requirements."
        ),
        "description": (
            "• Collections Track: Handle in-house or third-party collections accounts with professionalism and accuracy.\n"
            "• RCM (Revenue Cycle Management) Track: Process billing, claims, and insurance coordination workflows.\n"
            "• Financial Track: Support finance operations and customer account inquiries.\n"
            "• Patient Care Coordinator Track: Deliver Healthcare BPO and responsive patient support services.\n"
            "• Maintain strong communication, customer service standards, and readiness for training and shifting "
            "schedules (including graveyard shifts as needed).\n"
            "• What We Offer: Competitive pay, performance incentives, Healthcare Benefits, career growth "
            "opportunities, and a supportive work environment."
        ),
        "required_skills": [
            "BPO Experience (Voice, Non-Voice, or Healthcare Account)",
            "Customer Service & Account Support",
            "Strong Verbal & Written Communication",
            "Shifting & Graveyard Schedule Readiness",
            "Collections, RCM, Financial Operations, or Patient Support",
        ],
        "preferred_skills": [
            "In-House or Third-Party Collections",
            "Revenue Cycle Management (Billing, Claims, Insurance)",
            "Finance Operations",
            "Healthcare BPO & Patient Care Coordination",
        ],
        "rubric_weights": {
            "required_skills": 35,
            "experience": 30,
            "education": 5,
            "preferred_skills": 20,
            "projects": 10,
        },
        "status": JobStatus.PUBLISHED,
    },
    # =========================================================================
    # 4. KERNOS Trainer
    # =========================================================================
    {
        "title": "KERNOS Trainer",
        "department": "Information Technology",
        "employment_type": "Full-time",
        "location": "Makati City / Willing to Travel",
        "minimum_experience": "2+ years",
        "education_requirement": "Bachelor's degree in Information Technology, Education, Communications, or equivalent training experience",
        "salary_min": None,
        "salary_max": None,
        "job_overview": (
            "Priority hiring (1 open position). We are looking for a qualified KERNOS Trainer to conduct user "
            "training, capacity building, and hands-on instruction on the KERNOS platform for military, government, "
            "and enterprise users. Work location is Makati City, Philippines with local and international travel."
        ),
        "description": (
            "• Conduct hands-on training and demonstrations on the KERNOS platform for end-users (military, law "
            "enforcement, and government partners).\n"
            "• Design and deliver training materials, user guides, and practical exercises.\n"
            "• Prepare training environments, user accounts, and class scenarios.\n"
            "• Provide on-site and online training, coaching, and technical guidance.\n"
            "• Collect user feedback, answer how-to questions, and escalate technical issues to the support team.\n"
            "• Maintain training records, attendance, certificates, and training reports.\n"
            "• What We Offer: Competitive compensation, challenging and high-impact projects, career growth "
            "opportunities, and collaboration with an international technology team."
        ),
        "required_skills": [
            "Technical & User Systems Training (2+ Years)",
            "Training Material & User Guide Development",
            "Presentation & Facilitation Skills",
            "Computer Applications & Platform Operation",
            "English & Filipino (Tagalog) Written & Spoken Fluency",
            "On-Site & Online Coaching & Deployment Readiness",
        ],
        "preferred_skills": [
            "GIS Systems Experience",
            "Operations-Center or Command-and-Control Systems",
            "Armed Forces, Coast Guard, or Law-Enforcement Experience",
            "Training Module Design & Practical Exercises",
        ],
        "rubric_weights": {
            "required_skills": 35,
            "experience": 25,
            "education": 15,
            "preferred_skills": 15,
            "projects": 10,
        },
        "status": JobStatus.PUBLISHED,
    },
    # =========================================================================
    # 5. Kubernetes Platform and DevSecOps Engineer
    # =========================================================================
    {
        "title": "Kubernetes Platform and DevSecOps Engineer",
        "department": "Information Technology",
        "employment_type": "Full-time",
        "location": "Makati City / Willing to Travel",
        "minimum_experience": "4+ years",
        "education_requirement": "BS in Computer Science, Information Technology, Computer Engineering, or equivalent DevSecOps experience",
        "salary_min": None,
        "salary_max": None,
        "job_overview": (
            "Priority hiring (1 open position). We are looking for a hands-on Kubernetes Platform and DevSecOps "
            "Engineer to own container orchestration, CI/CD delivery, and security posture for our client's "
            "mission-critical platforms. Work location is Makati City, Philippines with local and international travel."
        ),
        "description": (
            "• Deploy, operate, and maintain Kubernetes clusters (e.g., K8s, RKE2) for production and tactical environments.\n"
            "• Design and implement secure, automated CI/CD pipelines (GitLab CI / GitHub Actions).\n"
            "• Enforce DevSecOps practices including container image scanning, vulnerability management, and SBOM.\n"
            "• Harden and maintain cluster security (RBAC, NetworkPolicies, secrets management, and compliance to DISA STIG/NIST).\n"
            "• Manage cluster networking and service exposure (e.g., NGINX ingress, MetalLB, CoreDNS, TLS/cert-manager).\n"
            "• Implement observability, logging, and monitoring (e.g., Prometheus, Grafana, Loki/ELK).\n"
            "• What We Offer: Competitive compensation, challenging and high-impact projects, career growth "
            "opportunities, and collaboration with an international technology team."
        ),
        "required_skills": [
            "Kubernetes Operations (K8s, RKE2, Control Plane, etcd, CNI/CSI)",
            "CI/CD Pipelines (GitLab CI / GitHub Actions)",
            "DevSecOps & Container Security (Trivy, SAST/DAST, SBOM)",
            "Cluster Security Hardening (RBAC, NetworkPolicies, DISA STIG / NIST)",
            "Infrastructure as Code (Helm, Kustomize, Terraform, Ansible)",
            "Cluster Networking (NGINX Ingress, MetalLB, CoreDNS, TLS/cert-manager)",
            "Observability & Logging (Prometheus, Grafana, Loki / ELK)",
            "Scripting & Automation (Bash, Python)",
        ],
        "preferred_skills": [
            "CKA / CKS / CKAD Certification",
            "WebRTC / Media Streaming",
            "Kafka / NATS / Redis",
            "High-Throughput or Tactical / COP Environments",
        ],
        "rubric_weights": {
            "required_skills": 40,
            "experience": 25,
            "education": 10,
            "preferred_skills": 15,
            "projects": 10,
        },
        "status": JobStatus.PUBLISHED,
    },
]

# Backwards-compatible alias for tests/importers referencing MULTI_INDUSTRY_JOBS
MULTI_INDUSTRY_JOBS = AUREVIA_SEED_JOBS


class Command(BaseCommand):
    help = "Seed validated Aurevia Business Solutions Inc. job postings extracted from hiring posters"

    def add_arguments(self, parser):
        parser.add_argument(
            "--reset",
            action="store_true",
            help="Delete all existing Job and ArchivedJob records before seeding.",
        )
        parser.add_argument(
            "--company-id",
            type=int,
            default=None,
            help="Company ID to own the seeded jobs (defaults to the first existing Company).",
        )

    def _resolve_company(self, company_id):
        if company_id is not None:
            company = Company.objects.filter(pk=company_id).first()
            if not company:
                raise CommandError(f"Company with id={company_id} does not exist.")
            return company

        company = Company.objects.order_by("id").first()
        if company:
            return company

        return Company.objects.create(
            name="Aurevia Business Solutions Inc.",
            description=(
                "Recruitment, staffing, business development, training, and consulting solutions provider "
                "serving technology, sales, and BPO clients in the Philippines."
            ),
            website="https://aureviabusinesssolutions.com",
        )

    def _validate_catalog(self, company):
        errors = []
        for idx, entry in enumerate(AUREVIA_SEED_JOBS, start=1):
            payload = {**entry, "company": company.id}
            serializer = JobSerializer(data=payload)
            if not serializer.is_valid():
                errors.append(f"Job #{idx} ({entry['title']}): serializer errors: {serializer.errors}")
                continue

            lint_result = lint_job_requisition(
                title=entry["title"],
                description=entry["description"],
                required_skills=entry["required_skills"],
                education=entry["education_requirement"],
                job_overview=entry["job_overview"],
            )
            if not lint_result["is_clean"]:
                errors.append(f"Job #{idx} ({entry['title']}): linter flags: {lint_result['flags']}")

        if errors:
            raise CommandError("Seed catalog validation failed:\n" + "\n".join(errors))

    def handle(self, *args, **options):
        company = self._resolve_company(options["company_id"])
        self._validate_catalog(company)

        with transaction.atomic():
            if options["reset"]:
                archived_deleted, _ = ArchivedJob.objects.all().delete()
                jobs_deleted, cascade_details = Job.objects.all().delete()
                self.stdout.write(
                    self.style.WARNING(
                        f"Reset complete: deleted {archived_deleted} ArchivedJob row(s) and "
                        f"{jobs_deleted} Job/cascade row(s) ({cascade_details})."
                    )
                )

            created_count = 0
            updated_count = 0
            for data in AUREVIA_SEED_JOBS:
                defaults = {**data, "company": company}
                _, created = Job.objects.update_or_create(
                    company=company,
                    title=data["title"],
                    defaults=defaults,
                )
                if created:
                    created_count += 1
                else:
                    updated_count += 1

        self.stdout.write(
            self.style.SUCCESS(
                f"Seeded {len(AUREVIA_SEED_JOBS)} jobs for company '{company.name}' (id={company.id}): "
                f"{created_count} created, {updated_count} updated."
            )
        )
