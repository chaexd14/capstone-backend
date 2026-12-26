"""Evidence and arithmetic captured from the actual completed evaluation."""

from uuid import uuid4


RUBRIC_COMPONENTS = ('required_skills', 'experience', 'education', 'preferred_skills', 'projects')
EVIDENCE_SECTIONS = ('must_have_breakdown', 'preferred_breakdown', 'strengths', 'key_pinpoints', 'must_have_checklist')
PROFILE_FIELDS = ('skills', 'experience', 'total_experience_years', 'education', 'certifications', 'projects', 'awards', 'languages')


def record_calculation(*, scores, weights, preset, method, model, semantic_score,
                       rubric_total, blended_score, raw_score, penalty_multiplier,
                       missing_requirements, gates, final_score, raw_bounds=None):
    """Record points and fractional weights before any display rounding."""
    blended = semantic_score > 0 and rubric_total > 0
    return {
        'method': method,
        'model': model,
        'preset': preset,
        'components': [
            {'key': key, 'score': score, 'weight': weight, 'contribution': score * weight}
            for key, score, weight in zip(RUBRIC_COMPONENTS, scores, weights)
        ],
        'rubric_total': rubric_total,
        'rubric_factor': 0.9 if blended else 1.0,
        'semantic_score': semantic_score,
        'semantic_factor': 0.1 if blended else 0.0,
        'blended_score': blended_score,
        'raw_bounds': raw_bounds,
        'raw_rounding_places': 1,
        'raw_score': raw_score,
        'penalty_multiplier': penalty_multiplier,
        'missing_requirements': list(missing_requirements),
        'post_penalty_score': round(raw_score * penalty_multiplier, 1),
        'gates': list(gates),
        'final_score': final_score,
    }


def quote_in_source(quote, source):
    """Check literal text, allowing only case and whitespace normalization."""
    if not isinstance(quote, str) or not quote.strip() or not source:
        return None
    return ' '.join(quote.casefold().split()) in ' '.join(source.casefold().split())


def build_evaluation_snapshot(job_data, profile, source, insights, calculation, config_version):
    # Store the source checks, not a second copy of the resume text.
    source_checks = {}
    for section in EVIDENCE_SECTIONS:
        items = insights.get(section)
        for item in items if isinstance(items, list) else []:
            quote = item.get('evidence') if isinstance(item, dict) else None
            if isinstance(quote, str) and quote.strip():
                source_checks[quote] = quote_in_source(quote, source)

    return {
        'version': 1,
        'evaluation_id': str(uuid4()),
        'scoring_config_version': config_version,
        'job': {key: job_data.get(key) for key in (
            'title', 'department', 'required_skills', 'preferred_skills',
            'minimum_experience', 'education_requirement', 'description',
        )},
        'candidate_profile': {key: profile[key] for key in PROFILE_FIELDS if key in profile},
        'source_checks': source_checks,
        'calculation': calculation,
    }
