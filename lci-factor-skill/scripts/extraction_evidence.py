"""Normalize reviewed extraction drafts into clean workbook records and receipts."""

from collections import defaultdict
from decimal import Decimal, InvalidOperation
import re
import unicodedata

from literature import digest


FIELDS = ('system_boundary', 'functional_unit', 'reference_product', 'geography',
          'lcia_method', 'impact_categories', 'impact_results')
MULTI_VALUE = {'impact_categories', 'impact_results'}
NUMBER = r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?'
COMMA_THOUSANDS = re.compile(r'^[+-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?$')
SPACE_THOUSANDS = re.compile(r'^[+-]?\d{1,3}(?:[ \u00a0\u202f]\d{3})+(?:\.\d+)?$')
SUPERSCRIPT_TRANS = str.maketrans('⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻', '0123456789+-')
SCI_WITH_MANTISSA = re.compile(
    r'^(?P<mantissa>[+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*'
    r'(?:[×xX*·⋅]|\\times|\\cdot)\s*'
    r'10\s*(?:'
    r'\^\s*\{?\s*(?P<exp_caret>[+-]?\s*\d+)\s*\}?'
    r'|<sup\b[^>]*>\s*(?P<exp_sup>[+-]?\s*\d+)\s*</sup\s*>'
    r'|(?P<exp_uni>[⁺⁻]?[⁰¹²³⁴⁵⁶⁷⁸⁹]+)'
    r'|(?P<exp_bare>[+-]\d+)'
    r')$'
)
SCI_POWER_ONLY = re.compile(
    r'^(?P<sign>[+-])?\s*10\s*(?:'
    r'\^\s*\{?\s*(?P<exp_caret>[+-]?\s*\d+)\s*\}?'
    r'|<sup\b[^>]*>\s*(?P<exp_sup>[+-]?\s*\d+)\s*</sup\s*>'
    r'|(?P<exp_uni>[⁺⁻]?[⁰¹²³⁴⁵⁶⁷⁸⁹]+)'
    r')$'
)
DIRECTION_MAP = {
    'input': 'Input',
    'inputs': 'Input',
    '输入': 'Input',
    '投入': 'Input',
    'output': 'Output',
    'outputs': 'Output',
    '输出': 'Output',
    '产出': 'Output',
}
MESSAGES = {
    'review_pending': '宿主尚未确认该条结果。',
    'missing_flow_name': '清单流缺少有效的流名称（flow_name）。',
    'invalid_direction': '投入/产出方向（direction）应为 Input 或 Output。',
    'invalid_amount': '数值字段（raw_amount）应为字符串或数字。',
    'invalid_assumption_field': '建模字段不在七项建模假设范围内。',
    'empty_assumption_value': '建模假设缺少有效取值（value）。',
    'conflicting_assumptions': '同情景的建模字段出现不同表述，需回查原文。',
}


class ReviewError(ValueError):
    pass


def norm(value):
    return ' '.join(unicodedata.normalize('NFKC', value).casefold().split()).translate(
        str.maketrans({'−': '-', '–': '-', '—': '-'}),
    )


def option(row, key):
    value = row.get(key)
    return value.strip() if isinstance(value, str) else ''


def _is_cjk(ch):
    return '\u3400' <= ch <= '\u9fff'


NON_CJK_WORD = r'[^\W_\u3400-\u9fff]'


def appears(value, text):
    target = norm(value)
    if not target:
        return False
    haystack = norm(text)
    if _is_cjk(target[0]):
        left = ''
    elif target[0].isdigit() or target[0] == '.':
        left = rf'(?<!{NON_CJK_WORD})(?<![.+<>≤≥≦≧\-])(?<![<>≤≥≦≧]\s)'
    elif target[0] in '+-':
        left = rf'(?<!{NON_CJK_WORD})(?<![.+<>≤≥≦≧\-])'
    else:
        left = rf'(?<!{NON_CJK_WORD})'

    if _is_cjk(target[-1]):
        right = ''
    elif target[-1].isdigit():
        right = rf'(?!{NON_CJK_WORD}|\.\d|,\d{{3}}|-\d)'
    else:
        right = rf'(?!{NON_CJK_WORD})'
    return bool(re.search(left + re.escape(target) + right, haystack))


def _to_decimal(text):
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    if not number.is_finite():
        return None
    if not number or -300 <= number.adjusted() <= 300:
        return number
    return None


def _parse_scientific(text):
    candidate = text.strip()
    if len(candidate) >= 2 and candidate.startswith('$') and candidate.endswith('$'):
        candidate = candidate[1:-1].strip()
    candidate = candidate.translate(str.maketrans({'−': '-', '–': '-', '—': '-'}))
    match = SCI_WITH_MANTISSA.fullmatch(candidate)
    if match:
        mantissa = match.group('mantissa')
        exp = (match.group('exp_caret') or match.group('exp_sup')
               or match.group('exp_bare') or match.group('exp_uni').translate(SUPERSCRIPT_TRANS))
        exp = re.sub(r'\s+', '', exp)
        return _to_decimal(f'{mantissa}e{exp}')
    match = SCI_POWER_ONLY.fullmatch(candidate)
    if match:
        sign = match.group('sign') or ''
        exp = (match.group('exp_caret') or match.group('exp_sup')
               or match.group('exp_uni').translate(SUPERSCRIPT_TRANS))
        exp = re.sub(r'\s+', '', exp)
        return _to_decimal(f'{sign}1e{exp}')
    return None


def quantity(raw):
    if raw is None:
        return None, 'blank'
    text = str(raw).strip()
    if not text:
        return None, 'blank'
    normalized_signs = text.translate(str.maketrans({'−': '-', '–': '-', '—': '-'}))
    compact_e = re.sub(r'(?<=\d)\s+([eE][+-]?\d+)$', r'\1', normalized_signs)
    if re.fullmatch(NUMBER, compact_e):
        number = _to_decimal(compact_e)
        if number is not None:
            return number, 'number'
    if COMMA_THOUSANDS.fullmatch(normalized_signs):
        number = _to_decimal(normalized_signs.replace(',', ''))
        if number is not None:
            return number, 'number'
    if SPACE_THOUSANDS.fullmatch(normalized_signs):
        number = _to_decimal(re.sub(r'[ \u00a0\u202f]', '', normalized_signs))
        if number is not None:
            return number, 'number'
    sci = _parse_scientific(text)
    if sci is not None:
        return sci, 'number'

    value = norm(text)
    if value.startswith(('<', '>', '≤', '≥', '≦', '≧')):
        return None, 'inequality'
    if re.fullmatch(rf'{NUMBER}\s*(?:-|to|~|至)\s*{NUMBER}', value):
        return None, 'range'
    if value in {'nd', 'n.d.', 'n.d'}:
        return None, 'nd'
    if value in {'-', 'na', 'n/a', 'not reported'}:
        return None, 'missing_marker'
    return None, 'as_reported'


def _normalize_direction(value):
    key = unicodedata.normalize('NFKC', value).strip().casefold()
    return DIRECTION_MAP.get(key)


def _normalize_raw_amount(value):
    if value is None:
        return ''
    if isinstance(value, bool):
        raise ReviewError('invalid_amount')
    if isinstance(value, (int, float, Decimal)):
        return str(value)
    if isinstance(value, str):
        return value.strip()
    raise ReviewError('invalid_amount')


def _normalize_unit(value):
    if value is None:
        return ''
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def _record_provenance(candidate, document_id, sources, evidence):
    """Store optional source_note / evidence metadata softly without ever rejecting rows."""
    ids = []
    source_note = option(candidate, 'source_note')
    if source_note:
        ev_id = 'ev-' + digest([document_id, 'source_note', source_note])[:16]
        evidence.setdefault(ev_id, {
            'evidence_id': ev_id,
            'document_id': document_id,
            'source_note': source_note,
        })
        ids.append(ev_id)

    raw_evidence = candidate.get('evidence')
    items = []
    if isinstance(raw_evidence, str) and raw_evidence.strip():
        items = [{'source_note': raw_evidence.strip()}]
    elif isinstance(raw_evidence, dict):
        items = [raw_evidence]
    elif isinstance(raw_evidence, list):
        items = [entry for entry in raw_evidence if isinstance(entry, (dict, str))]

    for entry in items:
        if isinstance(entry, str):
            text = entry.strip()
            if not text:
                continue
            item = {'document_id': document_id, 'source_note': text}
        else:
            item = {'document_id': document_id}
            source_id = option(entry, 'source_file_id')
            source = sources.get(source_id) if source_id else None
            if source and source.get('document_id') == document_id:
                for key in ('source_file_id', 'title', 'doi', 'relationship', 'path',
                            'source_url', 'download_status', 'backend'):
                    if source.get(key) is not None:
                        item[key] = source.get(key)
            elif source_id:
                item['source_file_id'] = source_id
            for key in ('page', 'page_label', 'start_line', 'end_line', 'role', 'table',
                        'row', 'column', 'section', 'column_index', 'quote', 'source_note', 'note'):
                if key in entry and entry[key] is not None and entry[key] != '':
                    item[key] = entry[key]
            if (source and isinstance(item.get('page'), int) and not isinstance(item.get('page'), bool)
                    and 'page_label' not in item):
                page_rec = next((p for p in source.get('pages', []) if p.get('page') == item['page']), None)
                if page_rec and page_rec.get('page_label'):
                    item['page_label'] = page_rec['page_label']
        ev_id = 'ev-' + digest([document_id, sorted(item.items(), key=lambda pair: pair[0])])[:16]
        item['evidence_id'] = ev_id
        evidence.setdefault(ev_id, item)
        if ev_id not in ids:
            ids.append(ev_id)
    return ids, source_note


def get_flow(candidate, evidence_ids, document, source_note=''):
    name = option(candidate, 'flow_name')
    if not name:
        raise ReviewError('missing_flow_name')
    direction = _normalize_direction(option(candidate, 'direction'))
    if not direction:
        raise ReviewError('invalid_direction')
    raw = _normalize_raw_amount(candidate.get('raw_amount'))
    unit = _normalize_unit(candidate.get('unit'))
    amount, kind = quantity(raw)
    extra = {field: option(candidate, field) for field in ('pathway', 'activity', 'basis', 'scenario')}
    record = dict(
        title=document.get('title'),
        document_id=document['document_id'],
        flow_name=name,
        direction=direction,
        raw_amount=raw,
        amount=amount,
        quantity_type=kind,
        unit=unit,
        raw_unit=unit,
        evidence_ids=evidence_ids,
        status='verified',
        **extra,
    )
    flow_type = option(candidate, 'flow_type')
    if flow_type:
        record['flow_type'] = flow_type
    if source_note:
        record['source_note'] = source_note
    return record


def get_assumption(candidate, evidence_ids, document, source_note=''):
    field = option(candidate, 'field')
    if field not in FIELDS:
        raise ReviewError('invalid_assumption_field')
    raw_value = candidate.get('value')
    if isinstance(raw_value, (int, float, Decimal)) and not isinstance(raw_value, bool):
        value = str(raw_value).strip()
    elif isinstance(raw_value, str):
        value = raw_value.strip()
    else:
        value = ''
    if not value:
        raise ReviewError('empty_assumption_value')
    unit = _normalize_unit(candidate.get('unit'))
    if unit and not appears(unit, value):
        value = f'{value} {unit}'
    scenario = option(candidate, 'scenario')
    record = dict(
        document_id=document['document_id'],
        title=document.get('title'),
        field=field,
        value=value,
        scenario=scenario,
        evidence_ids=evidence_ids,
        status='verified',
    )
    if source_note:
        record['source_note'] = source_note
    return record


def issue_for(document_id, candidate, reason, evidence_ids=()):
    raw_amount = candidate.get('raw_amount')
    if isinstance(raw_amount, (int, float, Decimal)) and not isinstance(raw_amount, bool):
        raw_amount = str(raw_amount)
    elif not isinstance(raw_amount, str):
        raw_amount = None
    return dict(
        document_id=document_id,
        reason=reason,
        details=option(candidate, 'reason') or MESSAGES.get(reason, reason),
        scenario=option(candidate, 'scenario'),
        field=option(candidate, 'field'),
        flow_name=option(candidate, 'flow_name'),
        raw_amount=raw_amount,
        raw_unit=_normalize_unit(candidate.get('unit')),
        source_note=option(candidate, 'source_note'),
        evidence_ids=list(evidence_ids),
    )


def merge(rows, key_fields, value_field, conflict, issues):
    groups = defaultdict(dict)
    for row in rows:
        key = tuple(norm(row.get(field) or '') for field in key_fields)
        value = norm(row[value_field])
        existing = groups[key].setdefault(value, row)
        existing['evidence_ids'] = list(dict.fromkeys(existing['evidence_ids'] + row['evidence_ids']))
    for key, values in groups.items():
        if len(values) == 1:
            yield key, next(iter(values.values()))
        else:
            for row in values.values():
                issue = issue_for(row['document_id'], row, conflict, row['evidence_ids'])
                if value_field == 'value':
                    issue['details'] += f" 原文值 {row['value']}"
                issues.append(issue)


def _dedup_flows(flows):
    flow_key_fields = ('document_id', 'flow_name', 'direction', 'unit', 'scenario', 'pathway', 'activity', 'basis')
    groups = {}
    for row in flows:
        base_key = tuple(norm(row.get(field) or '') for field in flow_key_fields)
        full_key = (base_key, norm(row['raw_amount']))
        if full_key in groups:
            existing = groups[full_key]
            existing['evidence_ids'] = list(dict.fromkeys(existing['evidence_ids'] + row['evidence_ids']))
            if not existing.get('flow_type') and row.get('flow_type'):
                existing['flow_type'] = row['flow_type']
            if not existing.get('source_note') and row.get('source_note'):
                existing['source_note'] = row['source_note']
        else:
            groups[full_key] = dict(row)
    result = []
    for (base_key, raw_key), row in groups.items():
        row['flow_id'] = 'flow-' + digest([base_key, raw_key])[:16]
        result.append(row)
    return result


def collect_records(job, drafts, *, all_documents=False):
    documents = {doc['document_id']: dict(doc) for doc in job['documents']}
    sources = {source['source_file_id']: dict(source) for source in job['sources']}
    evidence, flows, assumptions = {}, [], []
    seen = set()
    draft_issues_collected = []

    for draft in drafts:
        document_id = option(draft, 'document_id') if isinstance(draft, dict) else ''
        if document_id not in documents or document_id in seen:
            raise ValueError('每篇已登记文献只接受一份按 document_id 隔离的草稿。')
        seen.add(document_id)
        title = option(draft, 'title')
        if title:
            documents[document_id]['title'] = title
            for source in sources.values():
                if source['document_id'] == document_id:
                    source['title'] = title
            if draft.get('title_evidence'):
                _record_provenance({'evidence': draft.get('title_evidence')}, document_id, sources, evidence)

        for field, target, builder, mode in (
            ('flows', flows, get_flow, 'lci'),
            ('assumptions', assumptions, get_assumption, 'assumptions'),
        ):
            if job['mode'] not in ('both', mode):
                continue
            candidates = draft.get(field, [])
            if not isinstance(candidates, list) or not all(isinstance(item, dict) for item in candidates):
                raise ValueError(f'{field} 应是记录列表。')
            for candidate in candidates:
                ev_ids, source_note = _record_provenance(candidate, document_id, sources, evidence)
                try:
                    review = option(candidate, 'review').lower()
                    if review and review != 'confirmed':
                        raise ReviewError('review_pending')
                    target.append(builder(candidate, ev_ids, documents[document_id], source_note=source_note))
                except ReviewError as error:
                    draft_issues_collected.append(issue_for(document_id, candidate, str(error), ev_ids))

        draft_issues = draft.get('issues', [])
        if not isinstance(draft_issues, list):
            raise ValueError('issues 应是记录列表。')
        for item in draft_issues:
            if isinstance(item, dict):
                ev_ids, _ = _record_provenance(item, document_id, sources, evidence)
                draft_issues_collected.append(issue_for(document_id, item, 'review_pending', ev_ids))

    scoped_ids = set(documents) if (all_documents or not drafts) else set(seen)
    issues = [
        item for item in job.get('issues', [])
        if item.get('document_id') in scoped_ids
        or (item.get('document_id') is None and (all_documents or not drafts))
    ]
    issues.extend(draft_issues_collected)

    for document_id in documents:
        if document_id in scoped_ids and document_id not in seen:
            issues.append(dict(document_id=document_id, reason='draft_missing', details='本篇尚无经宿主复核的草稿。'))

    verified_flows = _dedup_flows(flows)
    assumption_key = ('document_id', 'scenario', 'field')
    single = (row for row in assumptions if row['field'] not in MULTI_VALUE)
    multi = (row for row in assumptions if row['field'] in MULTI_VALUE)
    modeling = [row for _, row in merge(single, assumption_key, 'value', 'conflicting_assumptions', issues)]
    modeling.extend(row for _, row in merge(multi, (*assumption_key, 'value'), 'value',
                                            'conflicting_assumptions', issues))
    if job['mode'] in ('both', 'assumptions'):
        for document_id in (key for key in documents if key in seen):
            verified = [row for row in modeling if row['document_id'] == document_id]
            scenarios = sorted({row['scenario'] for row in verified}) or ['']
            for scenario in scenarios:
                found = {row['field'] for row in verified if row['scenario'] == scenario}
                modeling.extend(dict(document_id=document_id, title=documents[document_id].get('title'),
                                     scenario=scenario, field=field, value=None, evidence_ids=[],
                                     status='unverified') for field in FIELDS if field not in found)

    provenance = [dict(document_id=document_id, title=doc.get('title'), doi=doc.get('doi'),
                       source_url=doc.get('landing_url'), download_status=doc.get('main_status'),
                       supplement_status=doc.get('supplement_status'))
                  for document_id, doc in documents.items() if document_id in scoped_ids]
    for source in sources.values():
        if source.get('document_id') in scoped_ids:
            provenance.append({key: source.get(key) for key in ('document_id', 'source_file_id', 'title', 'doi',
                                                                'relationship', 'path', 'source_url',
                                                                'download_status', 'backend')})
    return dict(flows=verified_flows, assumptions=modeling, evidence=[*provenance, *evidence.values()], issues=issues)
