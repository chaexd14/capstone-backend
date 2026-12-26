"""Applicant-only discovery ratings based on public requirements and resume evidence."""

from dataclasses import dataclass
from math import isfinite
import re

from apps.resumes.models import ProcessingStatus
from apps.resumes.redaction_service import redact_candidate_fields, redact_raw_resume_text
from apps.resumes.services import (
    WORD_NUMBER_MAP, evaluate_requirement_details, extract_education_from_text,
    extract_experience_years, extract_licenses_from_text, match_term_in_text, parse_resume_evidence_units,
)


# These credentials need affirmative resume evidence before suggesting the role.
CREDENTIAL_ALIASES = (
    ('registered nurse', 'rn'), ('certified public accountant', 'cpa'),
    ('licensed professional teacher', 'lpt'), ('licensed civil engineer',),
    ('registered electrical engineer',), ('licensed mechanical engineer',),
    ('registered pharmacist',), ('registered medical technologist', 'rmt'),
    ('registered master electrician', 'rme'), ('ccna',), ('ccnp',),
    ('basic life support', 'bls'), ('advanced cardiac life support', 'acls'),
    ('project management professional', 'pmp'),
)
CREDENTIAL_NEGATION = re.compile(r'\b(?:not\s+(?:yet\s+)?(?:an?\s+)?(?:licensed|registered|certified)|no\s+(?:\w+\s+){0,2}(?:license|certification)|non.licensed|expired|in\s+progress|pursuing|preparing\s+for|candidate\s+for)\b', re.I)
DEGREE_ALIASES = {
    'bscs': 'Bachelor Computer Science', 'bsit': 'Bachelor Information Technology',
    'bsn': 'Bachelor Nursing', 'bsa': 'Bachelor Accountancy', 'bsba': 'Bachelor Business Administration',
    'bsce': 'Bachelor Civil Engineering', 'bsee': 'Bachelor Electrical Engineering',
    'bsme': 'Bachelor Mechanical Engineering', 'beed': 'Bachelor Elementary Education',
    'bsed': 'Bachelor Secondary Education', 'bshm': 'Bachelor Hospitality Management',
}


def _strings(values):
    return list(dict.fromkeys(item.strip() for item in values if isinstance(item, str) and item.strip())) if isinstance(values, list) else []


def _education(values):
    if not isinstance(values, list):
        return []
    return _strings([
        (item.get('credential_summary') or f"{item.get('level', '')} {item.get('field', '')}") if isinstance(item, dict) else item
        for item in values
    ])


def _years(value):
    try:
        years = float(value)
    except (TypeError, ValueError):
        return None
    return years if isfinite(years) and years >= 0 else None


def _experience(values):
    entries = []
    for item in values if isinstance(values, list) else []:
        if not isinstance(item, dict):
            continue
        duration = _years(item.get('duration_years'))
        months = _years(item.get('duration_months'))
        if duration is None and months is not None:
            duration = months / 12
        entries.append({
            'title': str(item.get('title') or item.get('job_title') or ''),
            'duties': str(item.get('duties') or item.get('responsibilities') or ''),
            'duration_years': duration,
        })
    return entries


def _minimum_years(requirement):
    text = requirement.lower()
    if re.search(r'\b(?:no\s+experience|fresh\s+graduates?|entry.level|none\s+required)\b', text):
        return 0.0
    match = re.search(r'\b(\d+(?:\.\d+)?|one|two|three|four|five|six|seven|eight|nine|ten|twelve)(?:\s*\(\d+\))?(?:\s*[-–]\s*\d+(?:\.\d+)?)?\s*\+?\s*(years?|yrs?|months?)\b', text)
    if not match:
        return None
    amount, unit = match.groups()
    years = WORD_NUMBER_MAP.get(amount) if amount.isalpha() else float(amount)
    return years / 12 if unit.startswith('month') else years


def _phrase_in(phrase, text):
    return bool(re.search(r'(?<!\w)' + re.escape(phrase) + r'(?!\w)', text, re.I))


def _credential_requirement(requirement):
    if any(_phrase_in(alias, requirement) for group in CREDENTIAL_ALIASES for alias in group):
        return True
    return bool(re.search(r'\b(?:licen[cs]ed|licensure|prc|driver[’\']?s?\s+licen[cs]e|(?:valid|active|current|mandatory|required|professional)\s+(?:\w+\s+){0,2}(?:licen[cs]e|certification)|(?:licen[cs]e|certification)\s+(?:is\s+)?required)\b', requirement, re.I))


def _credential_matches(requirement, credentials):
    relevant_aliases = [group for group in CREDENTIAL_ALIASES if any(_phrase_in(alias, requirement) for alias in group)]
    if relevant_aliases:
        matches = [any(_phrase_in(alias, credential) for alias in group for credential in credentials) for group in relevant_aliases]
        return any(matches) if re.search(r'\bor\b|/', requirement, re.I) else all(matches)
    # Generic licensing requirements still need a stated credential, not an
    # incidental mention of a license in the applicant's work duties.
    normalized = re.sub(r'\b(?:must|have|hold|possess|valid|active|current|mandatory|required|is|a|an|the)\b', '', requirement, flags=re.I)
    normalized = ' '.join(normalized.split()).strip(' .:')
    return bool(normalized and any(_phrase_in(normalized, credential) for credential in credentials))


def _degree_level(text):
    for level, pattern in (
        (5, r'\b(?:doctorate|phd|doctor\s+of|md)\b'),
        (4, r'\b(?:master|mba|msc|ms|ma)\b'),
        (3, r'\b(?:bachelor|bs|ba|bsn|bsa|bsce|bsit|bscs|bsba|beed|bsed|college\s+graduate)\b'),
        (2, r'\b(?:associate|diploma|vocational|tesda)\b'),
        (1, r'\b(?:high\s+school|secondary)\b'),
    ):
        if re.search(pattern, text, re.I):
            return level
    return 0


def _education_credit(requirement, degrees):
    if not degrees:
        return 0.0
    def expand(value):
        for acronym, degree in DEGREE_ALIASES.items():
            value = re.sub(r'\b' + acronym + r'\b', degree, value, flags=re.I)
        return re.sub(r'\bit\b', 'Information Technology', value, flags=re.I)

    requirement = expand(requirement)
    degrees = [expand(degree) for degree in degrees]
    level = _degree_level(requirement)
    acceptable = [degree for degree in degrees if _degree_level(degree) >= level]
    if not acceptable:
        return 0.0
    # Remove generic education words, leaving any specific field to compare.
    field = re.sub(r'\b(?:doctorate|doctor\s+of|phd|master(?:[’\']s)?|bachelor(?:[’\']s)?|associate|diploma|degree|high\s+school|secondary|college\s+graduate|graduate|vocational|of\s+science|of\s+arts|bs|ba|ms|ma|in|any|or\s+higher|or\s+related\s+field|related\s+field|or\s+equivalent)\b', ' ', requirement, flags=re.I)
    field = ' '.join(field.split()).strip(' /,-')
    if not field:
        return 1.0 if any(_degree_level(degree) > 0 for degree in acceptable) else 0.0
    if field and any(match_term_in_text(field, degree) for degree in acceptable):
        return 1.0
    # A higher education level alone does not establish an aligned specialty.
    return 0.4 if level else 0.0


@dataclass
class DiscoveryProfile:
    data: dict
    text: str
    units: dict
    degrees: list[str]
    credentials: list[str]
    years: float | None

    @classmethod
    def from_application(cls, application):
        resume = getattr(application, 'resume', None)
        if resume is None or resume.processing_status == ProcessingStatus.PURGED:
            return None
        result = getattr(application, 'match_result', None)
        snapshot = getattr(result, 'evaluation_snapshot', None)
        saved_profile = snapshot.get('candidate_profile') if isinstance(snapshot, dict) else None
        if not isinstance(saved_profile, dict) or not saved_profile:
            if resume.processing_status != ProcessingStatus.COMPLETED and not resume.processed_at and result is None:
                return None
            saved_profile = resume.redacted_data if isinstance(resume.redacted_data, dict) else {}
            saved_profile = {
                **saved_profile,
                'skills': saved_profile.get('skills') or resume.extracted_skills,
                'education': saved_profile.get('education') or resume.extracted_education,
                'total_experience_years': saved_profile.get('total_experience_years', resume.extracted_experience_years),
            }

        applicant_info = {
            'first_name': application.first_name, 'last_name': application.last_name,
            'applicant_name': application.applicant_name, 'email': application.email, 'phone': application.phone,
        }
        text = redact_raw_resume_text(resume.redacted_text or '', applicant_info)
        if isinstance(snapshot, dict) and saved_profile is snapshot.get('candidate_profile') and resume.processing_status != ProcessingStatus.COMPLETED:
            # A retry may have started replacing the extraction; use the completed snapshot.
            text = ''
        relevant_fields = ('skills', 'education', 'experience', 'experiences', 'certifications', 'licenses_and_certifications', 'projects', 'awards', 'languages', 'total_experience_years')
        profile = redact_candidate_fields({key: saved_profile.get(key) for key in relevant_fields}, applicant_info)
        profile['certifications'] = profile.get('certifications') or profile.get('licenses_and_certifications') or []
        profile['experience'] = profile.get('experience') or profile.get('experiences') or []
        profile = {key: _strings(profile.get(key)) for key in ('skills', 'projects', 'awards', 'languages', 'certifications')} | {
            'education': _education(profile.get('education')),
            'experience': _experience(profile.get('experience')),
            'total_experience_years': _years(profile.get('total_experience_years')),
        }
        if not profile['education']:
            profile['education'] = extract_education_from_text(text)
        positive_credential_text = '\n'.join(line for line in text.splitlines() if not CREDENTIAL_NEGATION.search(line))
        profile['certifications'] = list(dict.fromkeys(profile['certifications'] + extract_licenses_from_text(positive_credential_text)))
        # Legacy extraction can store licenses alongside education.
        profile['certifications'] += [degree[8:].strip() for degree in profile['education'] if degree.lower().startswith('license:')]
        profile['education'] = [degree for degree in profile['education'] if not degree.lower().startswith('license:')]
        units = parse_resume_evidence_units(text, profile, profile['skills'], profile['certifications'])
        credentials = [credential for credential in units['certification'] if not CREDENTIAL_NEGATION.search(credential)]
        negative_lines = [line for line in text.splitlines() if CREDENTIAL_NEGATION.search(line)]
        credentials = [credential for credential in credentials if not any(_phrase_in(credential, line) for line in negative_lines)]
        years = profile['total_experience_years']
        if years is None and text:
            years = extract_experience_years(text)
        if not any(units[key] for key in ('skills_list', 'duty', 'project', 'education', 'certification')) and not profile['education']:
            return None
        return cls(profile, text, units, profile['education'], credentials, years)


@dataclass(frozen=True)
class SuggestedJob:
    job: object
    rating: str
    reasons: list[str]
    considerations: list[str]
    rank: float


def recommend_jobs(profile, jobs):
    """Rank all suitable vacancies; return only categorical ratings to the caller."""
    details_cache = {}

    def details(requirement):
        key = requirement.casefold()
        if key not in details_cache:
            details_cache[key] = evaluate_requirement_details(
                req=requirement, units=profile.units, resume_text=profile.text,
                parsed_data=profile.data, exp_years=profile.years or 0.0,
                education_list=profile.degrees,
            )
        return details_cache[key]

    def score_job(job):
        reasons = []
        considerations = []
        core = []
        preferred = []
        if _credential_requirement(job.title) and not details(job.title)['is_bonus_clause'] and not _credential_matches(job.title, profile.credentials):
            return None
        required = _strings(job.required_skills)
        required_keys = {requirement.casefold() for requirement in required}
        preferred_requirements = [requirement for requirement in _strings(job.preferred_skills) if requirement.casefold() not in required_keys]
        for requirement in required + preferred_requirements:
            detail = details(requirement)
            is_core = requirement.casefold() in required_keys and not detail['is_bonus_clause']
            if is_core and _credential_requirement(requirement):
                if not _credential_matches(requirement, profile.credentials):
                    return None
                core.append(1.0)
                reasons.append(f'Resume states a credential relevant to {requirement}.')
                considerations.append(f'Confirm credential validity: {requirement}.')
                continue
            if detail['status'] == 'verify_in_screening':
                considerations.append(f'Confirm during screening: {requirement}.')
                continue
            evidence = detail.get('evidence')
            credit = detail['credit'] if evidence else 0.0
            (core if is_core else preferred).append(credit)
            if credit > 0:
                reasons.append(f'Resume evidence relates to {requirement}.')
            if is_core and detail['status'] != 'met':
                considerations.append(f'Check this requirement: {requirement}.')

        core_credit = sum(core) / len(core) if core else None
        pref_credit = sum(preferred) / len(preferred) if preferred else None
        title_matches = any(_phrase_in(job.title, str(exp.get('title') or exp.get('job_title') or '')) for exp in profile.data['experience'])
        if title_matches:
            reasons.append('Your resume includes experience in a role with this title.')
        if not title_matches and not any(credit > 0 for credit in core + preferred):
            return None

        experience_requirement = (job.minimum_experience or '').strip()
        minimum = _minimum_years(experience_requirement)
        experience_credit = None
        if minimum is not None and minimum > 0:
            # Total tenure alone cannot establish domain-specific experience.
            relevant_years = sum(
                _years(exp.get('duration_years')) or 0.0
                for exp in profile.data['experience']
                if any(match_term_in_text(req, f"{exp.get('title', '')} {exp.get('duties', '')}") for req in required)
            )
            if profile.years is not None:
                relevant_years = min(relevant_years, profile.years)
            if relevant_years > 0:
                experience_credit = min(relevant_years / minimum, 1.0)
                reasons.append('Resume records experience related to the role’s requirements.')
            else:
                experience_credit = min((profile.years or 0.0) / minimum, 1.0) * 0.6
            if experience_credit < 0.8:
                considerations.append(f'Confirm relevant experience: {experience_requirement}.')
        elif experience_requirement and minimum is None and experience_requirement.casefold() not in ('none', 'not required', 'n/a', 'any', 'no specific requirement'):
            experience_credit = 0.4 if title_matches or profile.years else 0.0
            considerations.append(f'Check experience requirement: {experience_requirement}.')

        education_requirement = (job.education_requirement or '').strip()
        education_credit = None
        if education_requirement and education_requirement.lower() not in ('none', 'not required', 'n/a', 'any', 'no specific requirement'):
            if _credential_requirement(education_requirement):
                if not _credential_matches(education_requirement, profile.credentials):
                    return None
                degree_part = re.split(r'\b(?:with|and)\b|[,;]', education_requirement, maxsplit=1, flags=re.I)[0]
                education_credit = _education_credit(degree_part, profile.degrees) if _degree_level(degree_part) else 1.0
                reasons.append('Resume states a credential relevant to the listed education requirement.')
                considerations.append(f'Confirm credential validity: {education_requirement}.')
            else:
                education_credit = _education_credit(education_requirement, profile.degrees)
            if education_credit == 1.0 and not _credential_requirement(education_requirement):
                reasons.append('Recorded education aligns with the listed qualification.')
            elif education_credit < 1.0:
                considerations.append(f'Check education requirement: {education_requirement}.')

        components = [(core_credit, 0.65), (pref_credit, 0.15), (experience_credit, 0.10), (education_credit, 0.10)]
        if title_matches:
            components.append((1.0, 0.15))
        available = [(credit, weight) for credit, weight in components if credit is not None]
        rank = sum(credit * weight for credit, weight in available) / sum(weight for _, weight in available)
        if rank < 0.30:
            return None
        if (core_credit or 0.0) >= 0.8 and rank >= 0.8 and all(credit is None or credit >= 0.8 for credit in (experience_credit, education_credit)):
            rating = 'STRONG'
        elif (core_credit or 0.0) >= 0.45 and rank >= 0.55:
            rating = 'GOOD'
        else:
            rating = 'POTENTIAL'
        return SuggestedJob(job, rating, reasons[:4], considerations[:3], rank)

    results = [suggestion for job in jobs if (suggestion := score_job(job)) is not None]
    rating_order = {'STRONG': 0, 'GOOD': 1, 'POTENTIAL': 2}
    return sorted(results, key=lambda item: (rating_order[item.rating], -item.rank, -item.job.pk))
