"""Concise, confidential applicant evaluation PDF for recruiter review."""

from datetime import timezone as utc_timezone
from html import escape
from io import BytesIO
from math import isfinite
import re

from django.utils import timezone
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from apps.applications.report_service import BLUE, BORDER, NAVY, PALE_BLUE, ROW_ALT, SLATE
from apps.resumes.evaluation_snapshot import quote_in_source


COMPONENTS = (
    ('required_skills', 'Required skills', 'skill_match_score'),
    ('experience', 'Experience', 'experience_match_score'),
    ('education', 'Education / credentials', 'education_match_score'),
    ('preferred_skills', 'Preferred skills', 'preferred_skill_match_score'),
    ('projects', 'Projects / achievements', 'project_match_score'),
    ('semantic', 'Semantic duty fit', 'semantic_match_score'),
)
UNAVAILABLE = 'Not recorded'


def _dict(value):
    return value if isinstance(value, dict) else {}


def _list(value):
    return value if isinstance(value, list) else []


def _number(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value):
        return value
    return None


def _points(value):
    number = _number(value)
    return f'{number:.4f}'.rstrip('0').rstrip('.') if number is not None else UNAVAILABLE


def _percent(value, scale=1):
    number = _number(value)
    return f'{_points(number * scale)}%' if number is not None else UNAVAILABLE


def _text(value):
    if value is None or value == '' or value == [] or value == {}:
        return ''
    if isinstance(value, list):
        return '; '.join(filter(None, (_text(item) for item in value)))
    if isinstance(value, dict):
        return '; '.join(f'{key.replace("_", " ").capitalize()}: {_text(item)}' for key, item in value.items() if _text(item))
    return str(value)


def _short(value, limit):
    """Bound narrative text without silently clipping a quotation."""
    text = ' '.join(_text(value).split())
    if len(text) <= limit:
        return text
    text = text[:limit - 3].rstrip()
    boundary = text.rfind(' ')
    if boundary > limit * 0.8:
        text = text[:boundary]
    return text + '...'


def _key(value):
    value = ' '.join(_text(value).casefold().split())
    value = re.sub(r'^(?:must.have|required skill|preferred skill|preferred)\s*:\s*', '', value)
    return re.sub(r'\s*\(preferred\)\s*$', '', value)


def _band(score):
    if score >= 85:
        return 'Strong'
    if score >= 70:
        return 'Good'
    if score >= 50:
        return 'Partial'
    return 'Weak'


def _qualification_summary(snapshot, resume):
    profile = _dict(snapshot.get('candidate_profile'))
    if not snapshot and resume:
        profile = _dict(resume.redacted_data).copy()
        profile.setdefault('education', resume.extracted_education)
        profile.setdefault('total_experience_years', resume.extracted_experience_years)
    parts = []
    years = _number(profile.get('total_experience_years'))
    if years is not None:
        parts.append(f'{_points(years)} years recorded experience')
    degrees = _list(profile.get('education'))
    if degrees:
        degree = degrees[0]
        if isinstance(degree, dict):
            degree = degree.get('credential_summary') or f"{degree.get('level') or ''} {degree.get('field') or ''}".strip()
        if _text(degree):
            parts.append(f'Education: {_short(degree, 95)}')
    certifications = _list(profile.get('certifications'))
    if certifications:
        parts.append(f'Credential stated: {_short(certifications[0], 85)}')
    return ' | '.join(parts)


def _saved_rationale(insights, explanation):
    rationale = insights.get('why_this_score') or insights.get('executive_headline') or insights.get('summary')
    if rationale:
        return _short(rationale, 280)
    # Legacy explanations may be Markdown dossiers. Keep the first useful line.
    for line in (explanation or '').splitlines():
        line = line.strip()
        if len(line) > 30 and not line.startswith(('#', '|', '---')):
            return _short(line.replace('**', ''), 280)
    return 'No evaluation rationale recorded.'


def _finding_status(value):
    status = _key(value).replace('_', ' ')
    if status in ('met', 'matched', 'pass', 'passed', 'direct', 'verified'):
        return 'Matched'
    if status in ('missing', 'not found', 'not met', 'unmet', 'fail', 'failed'):
        return 'Missing'
    if status in ('verify in screening', 'screening required'):
        return 'Verify in screening'
    if status in ('partial', 'unclear', 'needs review'):
        return 'Needs review'
    return 'Finding unavailable'


def _findings(job, insights, match, calculation):
    """Consolidate recorded findings; actual penalty reasons take priority."""
    rows = {}
    required = {_key(item) for item in _list(job.get('required_skills'))}
    preferred = {_key(item) for item in _list(job.get('preferred_skills'))}
    for kind, section in (('Required', 'must_have_breakdown'), ('Preferred', 'preferred_breakdown')):
        for item in _list(insights.get(section)):
            if isinstance(item, dict) and _key(item.get('skill')):
                rows.setdefault(_key(item['skill']), {
                    **item, 'label': item['skill'], 'kind': kind, 'status': _finding_status(item.get('status')),
                })

    for skills, status in ((match.matched_skills, 'Matched'), (match.missing_skills, 'Missing')):
        for skill in _list(skills):
            key = _key(skill)
            if not key:
                continue
            kind = 'Required' if key in required else 'Preferred' if key in preferred or _text(skill).casefold().endswith('(preferred)') else 'Recorded'
            rows.setdefault(key, {'label': skill, 'kind': kind, 'status': status})

    # Older evaluations may have evidence only in the checklist or insights.
    # A supplementary insight does not override a recorded requirement outcome.
    for section, label_field, fallback_status in (
        ('strengths', 'matched_requirement', 'Matched'), ('key_pinpoints', 'headline', 'Matched'),
        ('must_have_checklist', 'criterion', 'Finding unavailable'), ('gaps', 'skill', 'Needs review'),
    ):
        for item in _list(insights.get(section)):
            if not isinstance(item, dict):
                continue
            label = item.get(label_field) or item.get('skill')
            if not _key(label):
                continue
            key = _key(label)
            status = _finding_status(item.get('status')) if item.get('status') else fallback_status
            kind = 'Required' if key in required else 'Preferred' if key in preferred else 'Recorded'
            if key not in rows:
                if status == 'Matched' and not item.get('evidence'):
                    continue
                rows[key] = {**item, 'label': label, 'kind': kind, 'status': status}
            else:
                row = rows[key]
                if row['status'] == status and not row.get('evidence') and item.get('evidence'):
                    row['evidence'] = item['evidence']
                    row['source'] = item.get('source')

    for skill in _list(calculation.get('missing_requirements')):
        key = _key(skill)
        if not key:
            continue
        row = rows.setdefault(key, {'label': skill, 'kind': 'Required', 'status': 'Missing'})
        if row['status'] == 'Matched':
            row['note'] = 'Saved finding says matched, but the recorded calculation penalized this requirement.'
        row.update(status='Missing', kind='Required', penalized=True)

    credential = _text(insights.get('hard_requirement_status'))
    action = _text(insights.get('action_needed'))
    if action.casefold() in ('none', 'n/a', 'not applicable', 'none required'):
        action = ''
    flags = [flag for flag in _list(insights.get('flags')) if re.search(r'licen[cs]|credential|certif|eligib|mandatory|must.have', _text(flag), re.I)]
    if credential.casefold() not in ('', 'none required', 'verified', 'not applicable') or action or flags:
        note = action or '; '.join(_text(flag) for flag in flags) or credential
        rows['__credential_check__'] = {
            'label': 'Credential / eligibility check' if credential or flags else 'Recommended follow-up',
            'kind': 'Required', 'status': 'Needs review', 'note': note, 'important': True,
        }

    strengths = [row for row in rows.values() if row['status'] == 'Matched']
    gaps = [row for row in rows.values() if row['status'] != 'Matched' and (row['status'] != 'Finding unavailable' or row['kind'] == 'Required')]
    gaps.sort(key=lambda row: (
        0 if row.get('important') else 1 if row.get('penalized') else 2 if row['kind'] == 'Required' and row['status'] == 'Missing' else 3 if row['kind'] == 'Required' else 4,
        0 if row['status'] == 'Missing' else 1 if row['status'] == 'Needs review' else 2,
    ))
    return strengths, gaps


def _deduplicate(rows):
    """Group findings that cite the same supporting excerpt and outcome."""
    unique = []
    by_excerpt = {}
    for row in rows:
        quote_key = _key(row.get('evidence'))
        group_key = (quote_key, row['status'])
        if quote_key and group_key in by_excerpt:
            existing = by_excerpt[group_key]
            existing['label'] = f"{existing['label']}; {row['label']}"
            if row['kind'] == 'Required':
                existing['kind'] = 'Required'
        else:
            item = dict(row)
            unique.append(item)
            if quote_key:
                by_excerpt[group_key] = item
    return unique


def _reference_components(reference):
    result = {}
    for item in _list(reference.get('items')):
        if not isinstance(item, dict):
            continue
        label = _key(item.get('component'))
        for key, prefix in (('required_skills', 'required'), ('experience', 'experience'), ('education', 'education'), ('preferred_skills', 'preferred'), ('projects', 'achievements'), ('projects', 'projects')):
            if label.startswith(prefix):
                result.setdefault(key, item)
                break
    return result


def render_evaluation_pdf(application, match, *, generated_at=None):
    generated_at = generated_at or timezone.now()
    snapshot = _dict(match.evaluation_snapshot)
    job = _dict(snapshot.get('job'))
    calculation = _dict(snapshot.get('calculation'))
    insights = _dict(match.ai_insights)
    checks = _dict(snapshot.get('source_checks'))
    resume = getattr(application, 'resume', None)
    score = match.match_score
    legacy_source = getattr(resume, 'redacted_text', '') if not snapshot else ''

    output = BytesIO()
    doc = SimpleDocTemplate(
        output, pagesize=A4, title='Applicant AI Evaluation Report', author='TalentMatch',
        leftMargin=36, rightMargin=36, topMargin=53, bottomMargin=70,
    )
    width = doc.width - 12
    height = doc.height - 18
    navy, blue, slate = map(colors.HexColor, (NAVY, BLUE, SLATE))
    body = ParagraphStyle('SummaryBody', fontSize=9.5, leading=13, textColor=navy, spaceAfter=3)
    muted = ParagraphStyle('SummaryMuted', parent=body, fontSize=8.5, leading=11.5, textColor=slate)
    title = ParagraphStyle('SummaryTitle', parent=body, fontName='Helvetica-Bold', fontSize=16, leading=20, spaceAfter=6)
    name_style = ParagraphStyle('SummaryName', parent=body, fontName='Helvetica-Bold', fontSize=19, leading=22)
    role_style = ParagraphStyle('SummaryRole', parent=body, fontName='Helvetica-Bold', fontSize=11.5, leading=14.5)
    heading = ParagraphStyle('SummaryHeading', parent=body, fontName='Helvetica-Bold', fontSize=11, leading=14, spaceBefore=9, spaceAfter=5, keepWithNext=True)
    score_style = ParagraphStyle('SummaryScore', parent=body, fontName='Helvetica-Bold', fontSize=30, leading=34, textColor=blue, alignment=2, spaceAfter=0)
    band_style = ParagraphStyle('SummaryBand', parent=body, fontName='Helvetica-Bold', fontSize=10, leading=13, alignment=2, spaceAfter=0)
    cell = ParagraphStyle('SummaryCell', parent=body, fontSize=9, leading=12, spaceAfter=0)
    head_cell = ParagraphStyle('SummaryTableHeader', parent=cell, fontName='Helvetica-Bold')

    def safe(value):
        cleaned = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', '', _text(value))
        return escape(cleaned).replace('\n', '<br/>')

    def p(value, style=body):
        return Paragraph(safe(value), style)

    def labeled(label, value, style=body):
        return Paragraph(f'<b>{safe(label)}:</b> {safe(value)}', style)

    def table(headers, rows, proportions):
        grid = Table(
            [[p(header, head_cell) for header in headers], *[[p(value, cell) for value in row] for row in rows]],
            colWidths=[width * part for part in proportions], repeatRows=1, hAlign='LEFT',
        )
        grid.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor(PALE_BLUE)),
            ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor(ROW_ALT)]),
            ('LINEBELOW', (0, 0), (-1, 0), 0.6, colors.HexColor(BORDER)),
            ('LINEBELOW', (0, 1), (-1, -1), 0.35, colors.HexColor(BORDER)),
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('TOPPADDING', (0, 0), (-1, -1), 3),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
        ]))
        return grid

    def source_check(item):
        quote = item.get('evidence')
        if not isinstance(quote, str) or not quote.strip():
            return None
        return checks.get(quote) if snapshot else quote_in_source(quote, legacy_source)

    def evidence_text(item, quote_limit):
        quote = _text(item.get('evidence')).strip()
        note = _short(item.get('note'), 100)
        if not quote:
            return note or 'No supporting excerpt recorded.'
        location = 'at evaluation time' if snapshot else 'in currently stored resume text'
        found = source_check(item)
        verification = f'Excerpt located {location}' if found is True else f'Excerpt not located {location}' if found is False else 'Source check unavailable'
        source = _short(item.get('source'), 35)
        annotation = f'{source} / {verification}' if source else verification
        return f'{_short(quote, quote_limit)}\n{annotation}' + (f'\n{note}' if note and _key(note) != _key(quote) else '')

    strengths, gaps = _findings(job, insights, match, calculation)
    strengths.sort(key=lambda row: (0 if row['kind'] == 'Required' else 1, 0 if source_check(row) is True else 1 if row.get('evidence') else 2))
    strengths = _deduplicate(strengths)[:3]
    gaps = _deduplicate(gaps)[:3]

    evaluated = match.updated_at.astimezone(utc_timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
    generated = generated_at.astimezone(utc_timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
    evaluation_id = _text(snapshot.get('evaluation_id')) or f'Match result #{match.pk}'
    model = _short(calculation.get('model') or calculation.get('method'), 46) or UNAVAILABLE
    config = _short(snapshot.get('scoring_config_version') or insights.get('config_version'), 24) or UNAVAILABLE

    def fit_line(value, max_width):
        if stringWidth(value, 'Helvetica', 8) <= max_width:
            return value
        while value and stringWidth(value + '...', 'Helvetica', 8) > max_width:
            value = value[:-1]
        return value.rstrip() + '...'

    def frame(canvas, _):
        page_width, page_height = A4
        canvas.setStrokeColor(blue)
        canvas.setLineWidth(1.5)
        canvas.line(36, page_height - 36, page_width - 36, page_height - 36)
        canvas.setFont('Helvetica-Bold', 9)
        canvas.setFillColor(navy)
        canvas.drawString(36, page_height - 26, 'TalentMatch  /  Applicant evaluation')
        canvas.setStrokeColor(colors.HexColor(BORDER))
        canvas.setLineWidth(0.5)
        canvas.line(36, 58, page_width - 36, 58)
        canvas.setFont('Helvetica', 8)
        canvas.setFillColor(slate)
        canvas.drawString(36, 47, fit_line(f'Evaluation ID: {evaluation_id}  |  Evaluated: {evaluated}', page_width - 72))
        canvas.drawString(36, 35, fit_line(f'Model / method: {model}  |  Config: {config}  |  Generated: {generated}', page_width - 72))
        canvas.drawString(36, 23, f'Confidential - Internal use only  |  {application.candidate_code}  |  Selected findings only; see Evaluated result')
        canvas.drawRightString(page_width - 36, 23, f'Page {canvas.getPageNumber()}')

    company = getattr(application.job.company, 'name', '') or 'Company not recorded'
    identity = Table([
        [[p(application.applicant_name, name_style), p(job.get('title') or application.job.title, role_style), p(company, muted)],
         [p(_percent(score), score_style), p(f'{_band(score)} match', band_style), p('Official final score', band_style)]],
    ], colWidths=[width * 0.72, width * 0.28], hAlign='LEFT')
    identity.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'), ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0), ('TOPPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
    ]))
    overview = [p('Applicant AI Evaluation Report', title), identity, Spacer(1, 6),
                p(f'Candidate {application.candidate_code} | Application #{application.pk} | Evaluated {evaluated}', muted)]
    qualifications = _qualification_summary(snapshot, resume)
    if qualifications:
        overview.append(labeled('Recorded qualifications' if snapshot else 'Currently stored qualifications', qualifications))
    overview.extend([p('Overall fitness', heading), p(_saved_rationale(insights, match.explanation))])
    gates = _list(calculation.get('gates'))
    if gates:
        overview.append(labeled('Eligibility gates', _short(gates, 520)))
    if insights.get('band') and insights['band'] != _band(score):
        overview.append(p(f'The saved analysis describes a {_short(insights["band"], 24)} band; the official score corresponds to {_band(score)}.', muted))

    score_group = [p('Score breakdown and calculation', heading)]
    if calculation:
        components = {item.get('key'): item for item in _list(calculation.get('components')) if isinstance(item, dict)}
        rows = []
        for key, label, field in COMPONENTS[:-1]:
            item = _dict(components.get(key))
            rows.append((label, _percent(item.get('score', getattr(match, field))), _percent(item.get('weight'), 100), _points(item.get('contribution'))))
        score_group.extend([table(('Rubric component', 'Score', 'Weight', 'Contribution (pts)'), rows, (0.44, 0.16, 0.16, 0.24)), Spacer(1, 5)])
        rubric = _points(calculation.get('rubric_total'))
        semantic = _percent(calculation.get('semantic_score'))
        raw = _percent(calculation.get('raw_score'))
        blend = _percent(calculation.get('blended_score'))
        if (_number(calculation.get('semantic_factor')) or 0) > 0:
            score_group.append(labeled('Calculation', f'{rubric} pts rubric x {_percent(calculation.get("rubric_factor"), 100)} + {semantic} semantic x {_percent(calculation.get("semantic_factor"), 100)} = {blend}'))
        else:
            score_group.append(labeled('Calculation', f'{rubric} pts rubric = {blend}; semantic fit {semantic} (not blended)'))
        limits = calculation.get('raw_bounds')
        rule = 'rounded to one decimal place'
        if isinstance(limits, list) and len(limits) == 2:
            rule = f'limited to {_points(limits[0])}-{_points(limits[1])}%, then rounded to one decimal place'
        penalty = _points(calculation.get('penalty_multiplier'))
        post = _percent(calculation.get('post_penalty_score'))
        score_group.append(labeled('Raw & adjusted', f'{raw} ({rule}) x {penalty} = {post} (rounded)'))
        missing = _list(calculation.get('missing_requirements'))
        if missing:
            score_group.append(p(f'Penalty: {len(missing)} missing core requirement(s); {_short(missing[:2], 110)}' + ('; more in Evaluated result' if len(missing) > 2 else '') + '.', muted))
        final = _percent(calculation.get('final_score'))
        score_group.append(labeled('Official final score', f'{_percent(score)}' + (' after eligibility gating' if gates else '')))
        if calculation.get('final_score') != score:
            score_group.append(p(f'Captured calculation final {final} differs from the official stored score. Review the record.', muted))
    else:
        score_group.append(p('Historical calculation unavailable. Exact evaluation-time weights and adjustments were not captured.', muted))
        reference = _dict(insights.get('reference_calculation'))
        reference_items = _reference_components(reference)
        if reference_items:
            rows = []
            for key, label, field in COMPONENTS:
                item = reference_items.get(key, {})
                contribution = _number(item.get('contribution'))
                rows.append((label, _percent(getattr(match, field)), _percent(item.get('weight'), 100), _points(contribution * 100 if contribution is not None else None)))
            score_group.append(table(('Component', 'Recorded score', 'Ref. weight*', 'Ref. points*'), rows, (0.42, 0.20, 0.18, 0.20)))
        else:
            score_group.append(table(('Component', 'Recorded score'), [(label, _percent(getattr(match, field))) for _, label, field in COMPONENTS], (0.68, 0.32)))
        if reference:
            score_group.append(p(f'Saved reference calculation (unverified): raw {_percent(reference.get("raw_score"))}; multiplier {_points(reference.get("penalty_multiplier"))}; stated final {_percent(reference.get("final_match"))}. Reference values do not establish the official calculation.', muted))
            reference_note = reference.get('penalty_description') or insights.get('penalty_note')
            if reference_note:
                score_group.append(labeled('Recorded reference note', _short(reference_note, 145), muted))
        score_group.append(labeled('Official final score', _percent(score)))

    def evidence_groups(strength_rows, gap_rows, quote_limit):
        groups = []
        seen_quotes = set()
        sections = [
            ('Key strengths', strength_rows, 'No specific matched qualifications recorded.'),
            ('Important gaps & checks', gap_rows, 'No specific qualification gaps recorded.'),
        ]
        if gates or score < 50:
            sections.reverse()
        for heading_text, records, empty in sections:
            rows = []
            for item in records:
                key = _key(item.get('evidence'))
                if key and key in seen_quotes:
                    proof = 'See supporting excerpt above.'
                    if item.get('note'):
                        proof += f' {_short(item["note"], 100)}'
                else:
                    proof = evidence_text(item, quote_limit)
                    if key:
                        seen_quotes.add(key)
                rows.append((f'{_short(item["label"], 105)}\n{item["kind"]} / {item["status"]}', proof))
            groups.append([p(heading_text, heading), table(('Qualification / finding', 'Evidence / reason'), rows, (0.34, 0.66)) if rows else p(empty, muted)])
        groups[-1].extend([Spacer(1, 5), p('Resume claims require independent verification.', muted)])
        return groups

    def measure(group):
        # Conservative estimate includes frame and paragraph spacing.
        return sum(flowable.wrap(width, height)[1] + flowable.getSpaceBefore() + flowable.getSpaceAfter() for flowable in group)

    def paginate(groups):
        pages = [[]]
        used = 0
        for group in groups:
            group_height = measure(group)
            if pages[-1] and used + group_height > height:
                pages.append([])
                used = 0
            pages[-1].extend(group)
            used += group_height
        return pages

    # Prefer a single page. Retain all selected important gaps and at least two
    # strengths when a modest reduction in excerpts can avoid a second page.
    pages = paginate([overview, score_group, *evidence_groups(strengths, gaps, 155)])
    if len(pages) > 1:
        compact = paginate([overview, score_group, *evidence_groups(strengths[:2], gaps, 115)])
        if len(compact) == 1:
            pages = compact
    if len(pages) > 2:
        pages = paginate([overview, score_group, *evidence_groups(strengths[:2], gaps[:2], 120)])
    if len(pages) > 2:
        pages = paginate([overview, score_group, *evidence_groups(strengths[:1], gaps[:1], 90)])

    if len(pages) > 2:
        # Extreme identity/narrative lengths can separate the two mandatory
        # blocks. Use whichever page has room for a compact evidence summary.
        pages = paginate([overview, score_group])
        brief = [p('Selected evidence', heading)]
        for label, rows in (('Key strength', strengths), ('Important gap', gaps)):
            if rows:
                item = rows[0]
                brief.append(labeled(label, f'{_short(item["label"], 70)} - {evidence_text(item, 75)}', muted))
        brief.append(p('See Evaluated result for the complete analysis. Resume claims require independent verification.', muted))
        for page in reversed(pages):
            if measure(page) + measure(brief) <= height:
                page.extend(brief)
                break
        else:
            if len(pages) < 2:
                pages.append(brief)

    story = []
    for index, page in enumerate(pages):
        if index:
            story.append(PageBreak())
        story.extend(page)
    doc.build(story, onFirstPage=frame, onLaterPages=frame)
    return output.getvalue()
