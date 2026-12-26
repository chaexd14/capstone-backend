"""Applicant-only discovery ratings based on public requirements and resume evidence."""

from dataclasses import dataclass
import hashlib
import logging
from math import isfinite
import re

from django.core.cache import cache
from google.genai import types
import numpy as np

from apps.resumes.config import get_scoring_config
from apps.resumes.gemini_service import embed_content_with_retry, get_gemini_client
from apps.resumes.models import ProcessingStatus
from apps.resumes.redaction_service import redact_candidate_fields, redact_raw_resume_text
from apps.resumes.services import (
    PASSIVE_AWARENESS_PATTERNS,
    WORD_NUMBER_MAP,
    calculate_semantic_content_score,
    evaluate_requirement_details,
    extract_education_from_text,
    extract_experience_years,
    extract_licenses_from_text,
    match_term_in_text,
    parse_resume_evidence_units,
)


logger = logging.getLogger(__name__)

EMBEDDING_DIMS = 768
EMBEDDING_CACHE_TTL = 60 * 60 * 24  # 24 hours
EMBEDDING_FAILURE_COOLDOWN = 60  # 60 seconds circuit breaker on network/API failure
EMBEDDING_BATCH_SIZE = 100
EMBEDDING_CACHE_VERSION = 'rec_emb:v1'
EMBEDDING_FAILURE_KEY = f'{EMBEDDING_CACHE_VERSION}:unavailable'


# These credentials need affirmative resume evidence before suggesting the role.
CREDENTIAL_ALIASES = (
    ('registered nurse', 'prc registered nurse', 'rn'),
    ('certified public accountant', 'prc cpa', 'cpa'),
    ('licensed professional teacher', 'lpt'),
    ('licensed civil engineer', 'prc civil engineer'),
    ('registered electrical engineer', 'prc registered electrical engineer', 'ree'),
    ('licensed mechanical engineer', 'prc mechanical engineer'),
    ('registered pharmacist', 'prc registered pharmacist', 'rph'),
    ('registered medical technologist', 'prc registered medical technologist', 'rmt'),
    ('registered master electrician', 'rme'),
    ('ccna',),
    ('ccnp',),
    ('basic life support', 'bls'),
    ('advanced cardiac life support', 'acls'),
    ('project management professional', 'pmp'),
)
CREDENTIAL_NEGATION = re.compile(
    r'\b(?:not\s+(?:yet\s+)?(?:an?\s+)?(?:licensed|registered|certified)|'
    r'no\s+(?:\w+\s+){0,2}(?:license|certification)|non.licensed|expired|'
    r'in\s+progress|pursuing|preparing\s+for|candidate\s+for)\b',
    re.I,
)
PREFERRED_CLAUSE_RE = re.compile(
    r'\b(?:strongly\s+preferred|is\s+preferred|preferred|nice\s+to\s+have|'
    r'advantage|is\s+a\s+plus|bonus|optional|or\s+equivalent)\b',
    re.I,
)
DEGREE_ALIASES = {
    'bscs': 'Bachelor Computer Science', 'bsit': 'Bachelor Information Technology',
    'bsn': 'Bachelor Nursing', 'bsa': 'Bachelor Accountancy', 'bsba': 'Bachelor Business Administration',
    'bsce': 'Bachelor Civil Engineering', 'bsee': 'Bachelor Electrical Engineering',
    'bsme': 'Bachelor Mechanical Engineering', 'beed': 'Bachelor Elementary Education',
    'bsed': 'Bachelor Secondary Education', 'bshm': 'Bachelor Hospitality Management',
}

# Recommendation-only cross-industry synonyms and stems for compound job requirements.
RECOMMENDATION_SYNONYMS: dict[str, tuple[str, ...]] = {
    'microsoft excel': ('excel', 'ms excel', 'spreadsheets', 'vlookup', 'pivot tables', 'google sheets'),
    'excel': ('microsoft excel', 'ms excel', 'spreadsheets', 'vlookup', 'pivot tables'),
    'troubleshooting': ('troubleshoot', 'troubleshot', 'issue resolution', 'diagnostics', 'debugging', 'problem solving'),
    'general ledger': ('general ledger', 'ledger reconciliation', 'journal entries', 'gl accounting'),
    'bookkeeping': ('bookkeeper', 'journal entries', 'general ledger', 'ledger', 'vouchers'),
    'accounts payable': ('accounts payable', 'vendor bills', 'disbursements', 'ap/ar'),
    'accounts receivable': ('accounts receivable', 'sales invoices', 'billing', 'collections', 'ap/ar'),
    'bank reconciliation': ('bank reconciliation', 'bank reconciliations', 'reconciled bank', 'ledger reconciliation'),
    'bir tax': ('bir', 'withholding tax', 'vat', 'tax filing', 'tax returns', 'tax preparation', 'tax compliance', 'ebirforms'),
    'financial reporting': ('financial statements', 'pfrs', 'ifrs', 'financial reports', 'management reporting'),
    'external audit': ('audit', 'auditing', 'auditors', 'audit schedules', 'audit readiness'),
    'erp': ('sap', 'netsuite', 'oracle', 'quickbooks', 'xero', 'erp'),
    'financial modeling': ('financial model', 'forecasting', 'budgeting', 'variance analysis', 'p&l'),
    'csat': ('csat', 'customer satisfaction'),
    'fcr': ('fcr', 'first-call resolution', 'first contact resolution'),
    'aht': ('aht', 'average handle time'),
    'ticketing': ('zendesk', 'freshdesk', 'jira', 'servicenow', 'intercom', 'tickets', 'ticket resolution'),
    'crm': ('salesforce', 'hubspot', 'zendesk', 'crm', 'service cloud'),
    'api': ('rest api', 'restful', 'web services', 'endpoints', 'webhooks', 'postman', 'graphql'),
    'linux': ('linux', 'ubuntu', 'centos', 'debian', 'bash', 'shell scripting'),
    'docker': ('docker', 'dockerfile', 'container', 'containers', 'containerized', 'containerization'),
    'ci/cd': ('ci/cd', 'github actions', 'gitlab ci', 'jenkins', 'deployment pipeline', 'continuous integration'),
    'aws': ('aws', 'amazon web services', 'ec2', 's3', 'lambda', 'cloud infrastructure'),
    'sql': ('sql', 'postgresql', 'postgres', 'mysql', 'sqlite', 'oracle', 'relational database'),
    'autocad': ('autocad', 'cad drafting', '2d drafting', 'shop drawings', 'blueprints'),
    'patient care': ('patient care', 'bedside care', 'nursing care', 'clinical care', 'patient assessment'),
    'iv therapy': ('iv therapy', 'iv cannulation', 'intravenous', 'medication administration'),
    'vital signs': ('vital signs', 'triage', 'patient monitoring'),
    'ehr': ('ehr', 'emr', 'clinical documentation', 'charting', 'nursing notes'),
    'lead generation': ('lead generation', 'prospecting', 'cold calling', 'outbound', 'b2b sales'),
    'account management': ('account management', 'client relations', 'client retention', 'b2b sales', 'consultative sales'),
    'quality assurance': ('quality assurance', 'qa/qc', 'quality audits', 'calibration'),
    'team leadership': ('team lead', 'team leadership', 'supervised', 'mentored', 'coaching', 'people management'),
    'escalation management': ('escalation', 'escalations', 'escalated', 'conflict resolution', 'de-escalation'),
    'technical documentation': ('technical documentation', 'documentation', 'runbooks', 'troubleshooting guides', 'specifications'),
    'written & verbal communication': ('communication', 'english', 'correspondence', 'presentations', 'client communication'),
}

REQUIREMENT_MODIFIERS_RE = re.compile(
    r'\b(?:advanced|basic|basics|fundamentals?|core|senior|junior|tier\s*[123]|'
    r'issue|issues|enterprise|executive|hospital|clinical|corporate|omnichannel|'
    r'system\s+administration|administration|development|management|compliance|'
    r'accounting|systems?|platforms?|tools?|protocols?|procedures?|techniques?|'
    r'standards?|skills?|fluency|proficiency|familiarity|support|operations?|'
    r'analytics|controls?|coordination|preparation|planning|strategy|leadership|'
    r'diagnostics|reporting|analysis|automation|infrastructure|architecture|'
    r'version\s+control)\b',
    re.I,
)

TITLE_STOPWORDS = {
    'junior', 'senior', 'sr', 'jr', 'lead', 'staff', 'principal', 'associate',
    'intern', 'trainee', 'entry', 'level', 'mid', 'head', 'chief', 'assistant',
    'specialist', 'representative', 'officer', 'coordinator', 'manager',
    'director', 'engineer', 'developer', 'analyst', 'consultant', 'technician',
    'general', 'ward', 'tier', 'and', 'the', 'for', 'with', 'in', 'of', 'to',
}

SKILL_TOKEN_STOPWORDS = {
    'and', 'or', 'the', 'of', 'in', 'for', 'to', 'with', 'by', 'on', 'at', 'as',
    'basic', 'basics', 'advanced', 'strong', 'solid', 'good', 'prior', 'experience',
    'knowledge', 'skills', 'skill', 'ability', 'proficient', 'proficiency',
    'management', 'systems', 'system', 'operations', 'operation', 'controls',
    'control', 'compliance', 'support', 'services', 'service', 'solutions',
    'analysis', 'analytics', 'reporting', 'planning', 'strategy', 'development',
    'administration', 'coordination', 'preparation', 'protocols', 'procedures',
    'processes', 'process', 'tools', 'platforms', 'techniques', 'standards',
    'enterprise', 'corporate', 'executive', 'general', 'hospital', 'clinical',
    'technical', 'tier', 'issue', 'issues', 'written', 'verbal', 'active', 'valid',
    'account', 'accounts', 'present', 'client', 'clients', 'team', 'people',
}

HANDS_ON_VERBS = (
    'built', 'developed', 'designed', 'implemented', 'maintained', 'deployed',
    'authored', 'containerized', 'optimized', 'managed', 'handled', 'resolved',
    'troubleshot', 'performed', 'administered', 'prepared', 'reconciled',
    'audited', 'supervised', 'led', 'certified', 'certificate', 'proficient',
)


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
    match = re.search(
        r'\b(\d+(?:\.\d+)?|one|two|three|four|five|six|seven|eight|nine|ten|twelve)'
        r'(?:\s*\(\d+\))?(?:\s*[-–]\s*\d+(?:\.\d+)?)?\s*\+?\s*(years?|yrs?|months?)\b',
        text,
    )
    if not match:
        return None
    amount, unit = match.groups()
    years = WORD_NUMBER_MAP.get(amount) if amount.isalpha() else float(amount)
    return years / 12 if unit.startswith('month') else years


def _phrase_in(phrase, text):
    if not phrase or not text:
        return False
    return bool(re.search(r'(?<!\w)' + re.escape(phrase) + r'(?!\w)', text, re.I))


def _is_passive_only(line):
    lowered = line.lower()
    if len(lowered) >= 220:
        return False
    if any(re.search(pattern, lowered) for pattern in PASSIVE_AWARENESS_PATTERNS):
        return not any(verb in lowered for verb in HANDS_ON_VERBS)
    return False


def _credential_requirement(requirement):
    if any(_phrase_in(alias, requirement) for group in CREDENTIAL_ALIASES for alias in group):
        return True
    return bool(re.search(
        r'\b(?:licen[cs]ed|licensure|prc|driver[’\']?s?\s+licen[cs]e|'
        r'(?:valid|active|current|mandatory|required|professional)\s+(?:\w+\s+){0,2}(?:licen[cs]e|certification)|'
        r'(?:licen[cs]e|certification)\s+(?:is\s+)?required)\b',
        requirement,
        re.I,
    ))


def _split_education_credential_clauses(requirement):
    """Separate mandatory vs preferred credential clauses in education requirements."""
    clauses = [part.strip() for part in re.split(r'[;\.]', requirement) if part.strip()]
    mandatory_cred = []
    preferred_cred = []
    degree_clauses = []
    for clause in clauses:
        if _credential_requirement(clause):
            if PREFERRED_CLAUSE_RE.search(clause):
                preferred_cred.append(clause)
            else:
                mandatory_cred.append(clause)
                # Clause may combine degree and license, e.g. "BS in Nursing with active PRC RN License".
                degree_part = re.split(r'\b(?:with|and)\b|,', clause, maxsplit=1, flags=re.I)[0].strip()
                if degree_part and _degree_level(degree_part):
                    degree_clauses.append(degree_part)
        else:
            degree_clauses.append(clause)
    return degree_clauses, mandatory_cred, preferred_cred


def _credential_matches(requirement, credentials):
    relevant_aliases = [group for group in CREDENTIAL_ALIASES if any(_phrase_in(alias, requirement) for alias in group)]
    if relevant_aliases:
        matches = [any(_phrase_in(alias, credential) for alias in group for credential in credentials) for group in relevant_aliases]
        return any(matches) if re.search(r'\bor\b|/', requirement, re.I) else all(matches)
    # Generic licensing requirements still need a stated credential, not an
    # incidental mention of a license in the applicant's work duties.
    normalized = re.sub(
        r'\b(?:must|have|hold|possess|valid|active|current|mandatory|required|is|a|an|the|prc)\b',
        '',
        requirement,
        flags=re.I,
    )
    normalized = ' '.join(normalized.split()).strip(' .:')
    return bool(normalized and any(_phrase_in(normalized, credential) for credential in credentials))


def _degree_level(text):
    for level, pattern in (
        (5, r'\b(?:doctorate|phd|doctor\s+of|md)\b'),
        (4, r'\b(?:master|mba|msc|ms|ma)\b'),
        (3, r'\b(?:bachelor|bs|ba|bsn|bsa|bsce|bsit|bscs|bsba|beed|bsed|college\s+graduate)\b'),
        (2, r'\b(?:associate|diploma|vocational|tesda|at\s+least\s+2\s+years\s+of\s+college)\b'),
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
    if re.search(r'\b(?:any\s+field|college\s+graduate|equivalent|high\s+school)\b', requirement, re.I) and not re.search(
        r'\b(?:nursing|accountancy|pharmacy|medical\s+technology|civil\s+engineering|electrical\s+engineering)\b',
        requirement,
        re.I,
    ):
        return 1.0
    # Remove generic education words, leaving any specific field to compare.
    field = re.sub(
        r'\b(?:doctorate|doctor\s+of|phd|master(?:[’\']s)?|bachelor(?:[’\']s)?|associate|diploma|'
        r'degree|high\s+school|senior\s+high\s+school|secondary|college\s+graduate|graduate|'
        r'vocational|currently\s+pursuing|completed|of\s+science|of\s+arts|bs|ba|ms|ma|in|any|'
        r'or\s+higher|or\s+related\s+field|related\s+field|related\s+technical\s+discipline|'
        r'related\s+commercial\s+field|or\s+equivalent|equivalent\s+practical\s+.*|equivalent\s+.*)\b',
        ' ',
        requirement,
        flags=re.I,
    )
    field = ' '.join(field.split()).strip(' /,;-')
    if not field:
        return 1.0 if any(_degree_level(degree) > 0 for degree in acceptable) else 0.0
    sub_fields = [part.strip() for part in re.split(r',|/|\bor\b', field, flags=re.I) if part.strip()]
    if any(match_term_in_text(sub, degree) or _phrase_in(sub, degree) for sub in sub_fields for degree in acceptable):
        return 1.0
    # A higher education level alone does not establish an aligned specialty.
    return 0.45 if level else 0.0


def _match_candidate_term(term, units, full_text):
    """Match a concrete skill/tool term against structured evidence units with tier credit."""
    cleaned = term.strip(' .,;:-()')
    if len(cleaned) < 2:
        return 0.0, ''
    lowered = cleaned.lower()
    if lowered in SKILL_TOKEN_STOPWORDS:
        return 0.0, ''

    candidates = [cleaned]
    for canon, aliases in RECOMMENDATION_SYNONYMS.items():
        if canon == lowered or _phrase_in(canon, lowered):
            candidates.extend(aliases)
    candidates = list(dict.fromkeys(candidates))

    def matches_line(line):
        if _is_passive_only(line):
            return False
        return any(match_term_in_text(cand, line) or _phrase_in(cand, line) for cand in candidates)

    for tier_key, tier_credit in (('duty', 1.0), ('project', 0.95), ('certification', 0.95), ('vague_duty', 0.5)):
        for line in units.get(tier_key, []):
            if matches_line(line):
                return tier_credit, line

    for tier_key in ('skills_list', 'summary', 'languages'):
        for line in units.get(tier_key, []):
            if matches_line(line):
                return 0.85, line

    if full_text and not _is_passive_only(full_text):
        for cand in candidates:
            if _phrase_in(cand, full_text):
                return 0.80, cand

    return 0.0, ''


def _decompose_requirement_credit(requirement, units, full_text):
    """
    Fallback matcher for real-world compound requirements such as:
    - "Ticketing Systems (Zendesk)"
    - "KPI & SLA Analytics (CSAT / FCR / AHT)"
    - "Zendesk & Jira Escalations"
    - "Advanced Microsoft Excel"
    - "General Ledger Accounting"
    - "Linux System Administration"
    """
    # 1. Parenthetical tools / acronyms (e.g. "(Zendesk)", "(CSAT / FCR / AHT)", "(Postman / DevTools)")
    paren_groups = re.findall(r'\(([^)]+)\)', requirement)
    paren_credits = []
    paren_evidence = ''
    for group in paren_groups:
        items = [part.strip() for part in re.split(r'[/,&]|\bor\b', group, flags=re.I) if part.strip()]
        for item in items:
            credit, evidence = _match_candidate_term(item, units, full_text)
            if credit > 0:
                paren_credits.append(credit)
                if not paren_evidence:
                    paren_evidence = evidence

    base = re.sub(r'\([^)]*\)', ' ', requirement)
    base = ' '.join(base.split()).strip()

    # 2. Compound clauses split on "&", "/", or " or "
    # Expand shorthand like "Accounts Payable & Receivable" -> ["Accounts Payable", "Accounts Receivable"].
    if re.search(r'\baccounts\s+payable\s*(?:&|and|/)\s*receivable\b', base, re.I):
        clauses = ['Accounts Payable', 'Accounts Receivable']
    elif re.search(r'[&/]', base) and not re.search(r'\b(?:ci/cd|tcp/ip|lan/wan|qa/qc|p&l)\b', base, re.I):
        # Keep trailing shared noun phrase attached if slash-separated prefixes precede a shared topic
        # (e.g., "SSO / OAuth / SAML Troubleshooting" -> check SSO, OAuth, SAML rather than bare "Troubleshooting").
        if '/' in base and '&' not in base:
            parts = [part.strip() for part in base.split('/') if part.strip()]
            last_words = parts[-1].split() if parts else []
            if len(parts) >= 2 and len(last_words) >= 2 and len(parts[0].split()) == 1:
                clauses = parts[:-1] + [last_words[0]]
            else:
                clauses = parts
        else:
            clauses = [part.strip() for part in re.split(r'\s*[&/]\s*', base) if part.strip()]
    else:
        clauses = [base] if base else []

    clause_scores = []
    clause_evidence = ''
    for clause in clauses:
        credit, evidence = _match_candidate_term(clause, units, full_text)
        if credit == 0.0:
            stripped = ' '.join(REQUIREMENT_MODIFIERS_RE.sub(' ', clause).split()).strip(' ,-/&')
            if stripped and stripped.casefold() != clause.casefold():
                credit, evidence = _match_candidate_term(stripped, units, full_text)
                credit *= 0.90
        if credit == 0.0:
            # Check individual meaningful tokens/bigrams inside a multi-word clause.
            tokens = [
                tok for tok in re.findall(r'[a-zA-Z0-9\+\#\.]{2,}', clause)
                if tok.lower() not in SKILL_TOKEN_STOPWORDS and not tok.isdigit()
            ]
            if len(tokens) == 1 and len(tokens[0]) >= 3:
                tok_credit, evidence = _match_candidate_term(tokens[0], units, full_text)
                credit = tok_credit * 0.80
            elif len(tokens) >= 2:
                hits = []
                for tok in tokens:
                    if len(tok) < 3 and tok.lower() not in ('go', 'r', 'c#', 'bi', 'gl', 'iv', 'qa', 'qc', 'rn', 'ap', 'ar'):
                        continue
                    tok_credit, tok_ev = _match_candidate_term(tok, units, full_text)
                    if tok_credit > 0:
                        hits.append(tok_credit)
                        if not evidence:
                            evidence = tok_ev
                if hits:
                    coverage = len(hits) / len(tokens)
                    if coverage >= 0.5:
                        credit = (sum(hits) / len(hits)) * min(1.0, coverage + 0.15) * 0.85
                    elif len(clauses) > 1 and max(hits) >= 0.8:
                        credit = max(hits) * 0.55
        if credit > 0 and not clause_evidence:
            clause_evidence = evidence
        clause_scores.append(credit)

    best_clause_credit = 0.0
    if clause_scores:
        matched_clauses = [score for score in clause_scores if score > 0]
        if matched_clauses:
            avg_all = sum(clause_scores) / len(clause_scores)
            best_clause_credit = max(avg_all, max(matched_clauses) * (0.55 if len(clause_scores) > 1 else 1.0))

    best_paren_credit = 0.0
    if paren_credits:
        # Matching a named tool in parentheses (e.g. Zendesk in "Ticketing Systems (Zendesk)") is strong evidence.
        best_paren_credit = max(paren_credits) * (0.90 if len(paren_credits) >= 1 else 0.0)

    final_credit = round(min(max(best_clause_credit, best_paren_credit), 0.95), 2)
    final_evidence = paren_evidence if best_paren_credit >= best_clause_credit and paren_evidence else clause_evidence
    return final_credit, final_evidence


def _title_alignment(job_title, profile):
    """Fuzzy role-title similarity against past roles and headline/summary."""
    if not job_title:
        return 0.0, False

    past_titles = [str(exp.get('title') or exp.get('job_title') or '') for exp in profile.data.get('experience', [])]
    if any(_phrase_in(job_title, title) for title in past_titles if title):
        return 1.0, True

    job_tokens = {
        tok.lower() for tok in re.findall(r'[a-zA-Z0-9\+\#]{2,}', job_title)
        if tok.lower() not in TITLE_STOPWORDS
    }
    if not job_tokens:
        return 0.0, False

    candidate_titles = [t for t in past_titles if t.strip()] + profile.units.get('summary', [])[:3]
    best_ratio = 0.0
    for candidate_title in candidate_titles:
        cand_tokens = {
            tok.lower() for tok in re.findall(r'[a-zA-Z0-9\+\#]{2,}', candidate_title)
            if tok.lower() not in TITLE_STOPWORDS
        }
        if not cand_tokens:
            continue
        overlap = job_tokens & cand_tokens
        if not overlap:
            continue
        ratio = len(overlap) / len(job_tokens)
        if ratio > best_ratio:
            best_ratio = ratio

    return round(min(best_ratio, 1.0), 2), best_ratio >= 0.75


def _lexical_context_credit(job, profile):
    """Score holistic overlap of job overview, description, and department against resume."""
    overview = (getattr(job, 'job_overview', None) or '').strip()
    description = (getattr(job, 'description', None) or '').strip()
    if not overview and not description:
        return None
    job_body = '\n'.join(part for part in (getattr(job, 'department', '') or '', overview, description) if part)
    resume_corpus = profile.text or ' '.join(
        profile.data.get('skills', [])
        + [f"{e.get('title', '')} {e.get('duties', '')}" for e in profile.data.get('experience', [])]
        + profile.degrees
        + profile.credentials
    )
    if not resume_corpus.strip():
        return None
    raw_score = calculate_semantic_content_score(job.title or '', job_body, resume_corpus)
    if raw_score <= 0:
        return 0.0
    # Calibrate calculate_semantic_content_score (which adds a +15 base above 5% coverage)
    # so weak lexical overlap stays low while strong domain alignment reaches 0.7-1.0.
    return round(max(0.0, min((raw_score - 22.0) / 58.0, 1.0)), 3)


def _profile_embedding_text(profile):
    parts = []
    if profile.data.get('skills'):
        parts.append('Skills: ' + ', '.join(profile.data['skills'][:30]))
    exp_lines = []
    for exp in profile.data.get('experience', [])[:6]:
        title = (exp.get('title') or '').strip()
        duties = (exp.get('duties') or '').strip()
        line = f'{title}: {duties}' if title and duties else (title or duties)
        if line:
            exp_lines.append(line[:250])
    if exp_lines:
        parts.append('Experience: ' + ' | '.join(exp_lines))
    if profile.degrees:
        parts.append('Education: ' + ', '.join(profile.degrees[:5]))
    if profile.credentials:
        parts.append('Credentials: ' + ', '.join(profile.credentials[:8]))
    if profile.text:
        parts.append(profile.text[:1000])
    summary = '\n'.join(parts).strip()
    return redact_raw_resume_text(summary)[:1600]


def _job_embedding_text(job):
    parts = [f"Title: {job.title or ''}"]
    if getattr(job, 'department', None):
        parts.append(f"Department: {job.department}")
    if getattr(job, 'job_overview', None):
        parts.append(f"Overview: {job.job_overview[:400]}")
    req = _strings(getattr(job, 'required_skills', None))
    if req:
        parts.append('Required skills: ' + ', '.join(req[:20]))
    pref = _strings(getattr(job, 'preferred_skills', None))
    if pref:
        parts.append('Preferred skills: ' + ', '.join(pref[:15]))
    if getattr(job, 'description', None):
        parts.append(f"Responsibilities: {job.description[:600]}")
    return '\n'.join(parts).strip()[:1600]


def _cached_embeddings(texts):
    """
    Fetch normalized Gemini embeddings backed by Django's shared cache (Redis / LocMem).
    Returns a dict mapping index -> numpy 1D vector, or {} if Gemini is disabled/unavailable.
    """
    if not texts:
        return {}
    if cache.get(EMBEDDING_FAILURE_KEY):
        return {}
    client = get_gemini_client()
    if client is None:
        return {}

    config = get_scoring_config()
    model_name = config.get('models', {}).get('embedding_model', 'gemini-embedding-001')

    keys_by_idx = {}
    for idx, text in enumerate(texts):
        cleaned = (text or '').strip()
        if not cleaned:
            continue
        digest = hashlib.sha256(f'{model_name}|{EMBEDDING_DIMS}|{cleaned}'.encode('utf-8')).hexdigest()
        keys_by_idx[idx] = f'{EMBEDDING_CACHE_VERSION}:{model_name}:{EMBEDDING_DIMS}:{digest}'

    if not keys_by_idx:
        return {}

    cached = cache.get_many(list(keys_by_idx.values()))
    vectors = {}
    misses = []
    for idx, key in keys_by_idx.items():
        raw_vec = cached.get(key)
        if raw_vec is not None:
            vectors[idx] = np.asarray(raw_vec, dtype='float32')
        else:
            misses.append((idx, key, texts[idx].strip()))

    if misses:
        to_store = {}
        try:
            for start in range(0, len(misses), EMBEDDING_BATCH_SIZE):
                chunk = misses[start:start + EMBEDDING_BATCH_SIZE]
                response = embed_content_with_retry(
                    client=client,
                    model=model_name,
                    contents=[item[2] for item in chunk],
                    config=types.EmbedContentConfig(
                        task_type='SEMANTIC_SIMILARITY',
                        output_dimensionality=EMBEDDING_DIMS,
                    ),
                    max_retries=2,
                    initial_delay=0.5,
                )
                for (orig_idx, cache_key, _), emb_obj in zip(chunk, response.embeddings):
                    vec = np.asarray(emb_obj.values, dtype='float32')
                    norm = float(np.linalg.norm(vec))
                    if norm > 0:
                        vec = vec / norm
                    vectors[orig_idx] = vec
                    to_store[cache_key] = vec.tolist()
            if to_store:
                cache.set_many(to_store, timeout=EMBEDDING_CACHE_TTL)
        except Exception as exc:
            cache.set(EMBEDDING_FAILURE_KEY, True, timeout=EMBEDDING_FAILURE_COOLDOWN)
            logger.warning('Recommendation embedding batch failed; deterministic fallback active. error=%s', type(exc).__name__)
            return {}

    return vectors


def _compute_semantic_credits_batch(profiles, jobs):
    """Compute calibrated semantic similarity credit in [0.0, 1.0] per job id for 1..N profiles in one batch."""
    if not jobs or not profiles:
        return [{} for _ in profiles]

    profile_texts = [_profile_embedding_text(profile) for profile in profiles]
    if not any(profile_texts):
        return [{} for _ in profiles]

    job_texts = [_job_embedding_text(job) for job in jobs]
    vectors = _cached_embeddings(profile_texts + job_texts)
    profile_count = len(profiles)

    results = []
    for p_idx in range(profile_count):
        profile_vec = vectors.get(p_idx)
        if profile_vec is None:
            results.append({})
            continue
        credits = {}
        for j_offset, job in enumerate(jobs):
            job_vec = vectors.get(profile_count + j_offset)
            if job_vec is None or job_vec.shape != profile_vec.shape:
                continue
            cosine_sim = float(np.dot(profile_vec, job_vec))
            # Map meaningful semantic cosine similarity [0.55, 0.85] -> [0.0, 1.0]
            credits[job.pk] = round(max(0.0, min((cosine_sim - 0.55) / 0.30, 1.0)), 3)
        results.append(credits)
    return results


def _compute_semantic_credits(profile, jobs):
    """Compute calibrated semantic similarity credit in [0.0, 1.0] per job id."""
    return _compute_semantic_credits_batch([profile], jobs)[0]


@dataclass
class DiscoveryProfile:
    data: dict
    text: str
    units: dict
    degrees: list[str]
    credentials: list[str]
    years: float | None

    @classmethod
    def _build_from_saved_profile(cls, saved_profile, raw_redacted_text, applicant_info):
        text = redact_raw_resume_text(raw_redacted_text or '', applicant_info)
        relevant_fields = (
            'skills', 'education', 'experience', 'experiences', 'certifications',
            'licenses_and_certifications', 'projects', 'awards', 'languages', 'total_experience_years',
        )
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
        raw_redacted_text = resume.redacted_text or ''
        if isinstance(snapshot, dict) and saved_profile is snapshot.get('candidate_profile') and resume.processing_status != ProcessingStatus.COMPLETED:
            # A retry may have started replacing the extraction; use the completed snapshot.
            raw_redacted_text = ''
        return cls._build_from_saved_profile(saved_profile, raw_redacted_text, applicant_info)

    @classmethod
    def from_profile_resume(cls, profile_resume, applicant_info=None):
        """Build a DiscoveryProfile from a processed ApplicantResume in the user's profile library."""
        if profile_resume is None or profile_resume.processing_status in (ProcessingStatus.PURGED, ProcessingStatus.FAILED):
            return None
        if profile_resume.processing_status != ProcessingStatus.COMPLETED and not profile_resume.processed_at:
            return None
        saved_profile = profile_resume.redacted_data if isinstance(profile_resume.redacted_data, dict) else {}
        saved_profile = {
            **saved_profile,
            'skills': saved_profile.get('skills') or profile_resume.extracted_skills,
            'education': saved_profile.get('education') or profile_resume.extracted_education,
            'total_experience_years': saved_profile.get('total_experience_years', profile_resume.extracted_experience_years),
        }
        return cls._build_from_saved_profile(
            saved_profile,
            profile_resume.redacted_text or '',
            applicant_info or {},
        )

    @classmethod
    def from_applicant_applications(cls, applications):
        """Return (application, DiscoveryProfile) for the newest application with a usable profile."""
        for application in applications:
            profile = cls.from_application(application)
            if profile is not None:
                return application, profile
        return None, None


@dataclass(frozen=True)
class SuggestedJob:
    job: object
    rating: str
    reasons: list[str]
    considerations: list[str]
    rank: float
    matched_resume_id: int | None = None
    matched_resume_label: str | None = None


def _format_list(items, limit=3):
    unique = list(dict.fromkeys(items))
    shown = unique[:limit]
    if len(unique) > limit:
        return f"{', '.join(shown)}, and {len(unique) - limit} more"
    return ', '.join(shown)


def recommend_jobs(profile, jobs, *, precomputed_semantic_credits=None):
    """Rank all suitable vacancies; return only categorical ratings to the caller."""
    job_list = list(jobs)
    if not job_list:
        return []

    details_cache = {}
    semantic_credits = (
        precomputed_semantic_credits
        if precomputed_semantic_credits is not None
        else _compute_semantic_credits(profile, job_list)
    )

    def details(requirement):
        key = requirement.casefold()
        if key not in details_cache:
            detail = evaluate_requirement_details(
                req=requirement, units=profile.units, resume_text=profile.text,
                parsed_data=profile.data, exp_years=profile.years or 0.0,
                education_list=profile.degrees,
            )
            if detail['status'] not in ('verify_in_screening',) and (not detail.get('evidence') or detail['credit'] == 0.0):
                decomp_credit, decomp_evidence = _decompose_requirement_credit(requirement, profile.units, profile.text)
                if decomp_credit > 0:
                    detail = {
                        **detail,
                        'credit': decomp_credit,
                        'evidence': decomp_evidence,
                        'status': 'met' if decomp_credit >= 0.65 else 'partial',
                    }
            details_cache[key] = detail
        return details_cache[key]

    def score_job(job):
        reasons = []
        considerations = []
        core = []
        preferred = []
        matched_core_skills = []
        missing_core_skills = []
        matched_pref_skills = []
        credential_reasons = []
        credential_considerations = []
        screening_considerations = []

        if _credential_requirement(job.title) and not details(job.title)['is_bonus_clause'] and not _credential_matches(job.title, profile.credentials):
            return None

        required = _strings(job.required_skills)
        required_keys = {requirement.casefold() for requirement in required}
        preferred_requirements = [
            requirement for requirement in _strings(job.preferred_skills)
            if requirement.casefold() not in required_keys
        ]

        for requirement in required + preferred_requirements:
            detail = details(requirement)
            is_core = requirement.casefold() in required_keys and not detail['is_bonus_clause']
            if is_core and _credential_requirement(requirement):
                if not _credential_matches(requirement, profile.credentials):
                    return None
                core.append(1.0)
                credential_reasons.append(f'Resume states a credential aligned with {requirement}.')
                credential_considerations.append(f'Confirm credential validity: {requirement}.')
                continue
            if detail['status'] == 'verify_in_screening':
                screening_considerations.append(f'Confirm during screening: {requirement}.')
                continue
            evidence = detail.get('evidence')
            credit = detail['credit'] if evidence else 0.0
            if is_core:
                core.append(credit)
                if credit >= 0.45:
                    matched_core_skills.append(requirement)
                else:
                    missing_core_skills.append(requirement)
            else:
                preferred.append(credit)
                if credit >= 0.45:
                    matched_pref_skills.append(requirement)

        core_credit = sum(core) / len(core) if core else None
        pref_credit = sum(preferred) / len(preferred) if preferred else None

        title_credit, strong_title_match = _title_alignment(job.title, profile)
        lexical_credit = _lexical_context_credit(job, profile)
        semantic_credit = semantic_credits.get(job.pk)

        if lexical_credit is not None and semantic_credit is not None:
            context_credit = round(max(semantic_credit * 0.85, 0.35 * lexical_credit + 0.65 * semantic_credit), 3)
        elif semantic_credit is not None:
            context_credit = semantic_credit
        else:
            context_credit = lexical_credit

        has_skill_signal = any(credit >= 0.45 for credit in core + preferred)
        has_title_signal = title_credit >= 0.50
        has_transferable_context = context_credit is not None and context_credit >= 0.48 and bool(required or getattr(job, 'description', None))
        if not has_skill_signal and not has_title_signal and not has_transferable_context:
            return None

        experience_requirement = (job.minimum_experience or '').strip()
        minimum = _minimum_years(experience_requirement)
        experience_credit = None
        experience_reason = None
        experience_consideration = None
        if minimum is not None and minimum > 0:
            relevant_years = sum(
                _years(exp.get('duration_years')) or 0.0
                for exp in profile.data['experience']
                if any(
                    match_term_in_text(req, f"{exp.get('title', '')} {exp.get('duties', '')}")
                    or _decompose_requirement_credit(req, {'duty': [f"{exp.get('title', '')} {exp.get('duties', '')}"]}, '')[0] >= 0.5
                    for req in required
                )
            )
            if profile.years is not None:
                relevant_years = min(relevant_years, profile.years)
            if relevant_years > 0:
                experience_credit = min(relevant_years / minimum, 1.0)
                if experience_credit >= 0.8:
                    experience_reason = f'Recorded work history meets the listed experience requirement ({experience_requirement}).'
            else:
                base_factor = 0.75 if (has_skill_signal or (context_credit or 0.0) >= 0.55) else 0.60
                experience_credit = min((profile.years or 0.0) / minimum, 1.0) * base_factor
                if experience_credit >= 0.75 and (profile.years or 0.0) >= minimum:
                    experience_reason = f'Your experience aligns with the listed level ({experience_requirement}).'
            if experience_credit < 0.75:
                experience_consideration = f'Confirm relevant experience: {experience_requirement}.'
        elif experience_requirement and minimum is None and experience_requirement.casefold() not in (
            'none', 'not required', 'n/a', 'any', 'no specific requirement',
        ):
            experience_credit = 0.5 if (strong_title_match or profile.years) else 0.0
            experience_consideration = f'Check experience requirement: {experience_requirement}.'

        education_requirement = (job.education_requirement or '').strip()
        education_credit = None
        education_reason = None
        education_consideration = None
        if education_requirement and education_requirement.lower() not in (
            'none', 'not required', 'n/a', 'any', 'no specific requirement',
        ):
            degree_clauses, mandatory_cred_clauses, preferred_cred_clauses = _split_education_credential_clauses(education_requirement)
            for cred_clause in mandatory_cred_clauses:
                if not _credential_matches(cred_clause, profile.credentials):
                    return None
                credential_reasons.append('Resume states a credential required by the listed qualification.')
                credential_considerations.append(f'Confirm credential validity: {cred_clause}.')

            if degree_clauses:
                education_credit = max(_education_credit(clause, profile.degrees) for clause in degree_clauses)
            elif mandatory_cred_clauses:
                education_credit = 1.0

            if preferred_cred_clauses:
                if any(_credential_matches(clause, profile.credentials) for clause in preferred_cred_clauses):
                    education_credit = min(1.0, (education_credit or 0.8) + 0.15)
                    credential_reasons.append('Resume includes a preferred credential listed for this role.')
                else:
                    credential_considerations.append(f'Preferred qualification to note: {preferred_cred_clauses[0]}.')

            if education_credit is not None and education_credit >= 0.95 and not mandatory_cred_clauses:
                education_reason = 'Recorded education aligns with the listed qualification.'
            elif education_credit is not None and education_credit < 0.85:
                education_consideration = f'Check education requirement: {education_requirement}.'

        context_weight = 0.35 if (semantic_credit is not None and semantic_credit >= 0.60) else 0.25
        components = [
            (core_credit, 0.45),
            (context_credit, context_weight),
            (pref_credit, 0.10),
            (experience_credit, 0.10),
            (education_credit, 0.10),
        ]
        if title_credit > 0:
            components.append((title_credit, 0.10))
        available = [(credit, weight) for credit, weight in components if credit is not None]
        rank = sum(credit * weight for credit, weight in available) / sum(weight for _, weight in available)
        if rank < 0.28:
            return None

        # Build clear, specific, privacy-safe reasons (max 4).
        if matched_core_skills:
            reasons.append(f'Matches core requirements: {_format_list(matched_core_skills, limit=3)}.')
        if credential_reasons:
            reasons.append(credential_reasons[0])
        if strong_title_match:
            reasons.append('Your resume includes experience in a closely related role title.')
        elif title_credit >= 0.50:
            reasons.append('Previous role titles align with this position.')
        if matched_pref_skills:
            reasons.append(f'Also matches preferred skills: {_format_list(matched_pref_skills, limit=3)}.')
        if context_credit is not None and context_credit >= 0.45:
            dept = (getattr(job, 'department', None) or '').strip()
            if not matched_core_skills:
                reasons.append(
                    f'Transferable skills from your background align with this {dept} role.' if dept
                    else 'Transferable skills from your background align with this role’s responsibilities.'
                )
            elif dept:
                reasons.append(f'Resume duties align well with this {dept} role’s responsibilities.')
        if experience_reason:
            reasons.append(experience_reason)
        if education_reason:
            reasons.append(education_reason)

        # Build concise, actionable considerations (max 3).
        if credential_considerations:
            considerations.append(credential_considerations[0])
        if missing_core_skills:
            considerations.append(f'Requirements not highlighted on your resume: {_format_list(missing_core_skills, limit=3)}.')
        if experience_consideration:
            considerations.append(experience_consideration)
        if education_consideration:
            considerations.append(education_consideration)
        for note in screening_considerations:
            considerations.append(note)

        # Deduplicate while preserving order.
        reasons = list(dict.fromkeys(reasons))[:4]
        considerations = list(dict.fromkeys(considerations))[:3]

        effective_core = core_credit if core_credit is not None else (context_credit or 0.0)
        if (
            effective_core >= 0.65
            and rank >= 0.72
            and all(credit is None or credit >= 0.70 for credit in (experience_credit, education_credit))
        ):
            rating = 'STRONG'
        elif (effective_core >= 0.35 or (context_credit or 0.0) >= 0.65) and rank >= 0.48:
            rating = 'GOOD'
        else:
            rating = 'POTENTIAL'

        return SuggestedJob(job, rating, reasons, considerations, round(rank, 4))

    results = [suggestion for job in job_list if (suggestion := score_job(job)) is not None]
    rating_order = {'STRONG': 0, 'GOOD': 1, 'POTENTIAL': 2}
    return sorted(results, key=lambda item: (rating_order[item.rating], -item.rank, -item.job.pk))


def recommend_jobs_for_profiles(named_profiles, jobs):
    """
    Evaluate 1..N saved applicant resumes against open jobs in a single batched embedding pass,
    merging results so each job retains whichever resume achieved the strongest match.

    Each item in `named_profiles` is a tuple: (resume_id, resume_label, is_default, DiscoveryProfile).
    """
    job_list = list(jobs)
    if not job_list or not named_profiles:
        return []

    profiles = [entry[3] for entry in named_profiles]
    semantic_batches = _compute_semantic_credits_batch(profiles, job_list)
    rating_order = {'STRONG': 0, 'GOOD': 1, 'POTENTIAL': 2}

    best_by_job = {}
    for (resume_id, resume_label, is_default, profile), semantic_credits in zip(named_profiles, semantic_batches):
        suggestions = recommend_jobs(profile, job_list, precomputed_semantic_credits=semantic_credits)
        for item in suggestions:
            candidate_key = (rating_order[item.rating], -item.rank, 0 if is_default else 1)
            existing = best_by_job.get(item.job.pk)
            if existing is None or candidate_key < existing[0]:
                tagged = SuggestedJob(
                    job=item.job,
                    rating=item.rating,
                    reasons=item.reasons,
                    considerations=item.considerations,
                    rank=item.rank,
                    matched_resume_id=resume_id,
                    matched_resume_label=resume_label,
                )
                best_by_job[item.job.pk] = (candidate_key, tagged)

    merged = [entry[1] for entry in best_by_job.values()]
    return sorted(merged, key=lambda item: (rating_order[item.rating], -item.rank, -item.job.pk))
