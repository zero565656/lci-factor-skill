"""Validate source anchors and convert reviewed drafts to workbook records."""

from collections import defaultdict
from decimal import Decimal, InvalidOperation
import re
import unicodedata

from literature import digest


FIELDS = ('system_boundary', 'functional_unit', 'reference_product', 'geography',
          'lcia_method', 'impact_categories', 'impact_results')
MULTI_VALUE = {'impact_categories', 'impact_results'}
ROLES = {'row', 'header', 'footnote', 'direction', 'scenario', 'basis', 'table', 'text'}
NUMBER = r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?'
DIRECTION = {
    'input': r'\b(?:inputs?|consum(?:es?|ed|ption)|resources?|feedstocks?)\b|输入|投入|消耗',
    'output': r'\b(?:outputs?|emissions?|releases?|discharges?|produced)\b|输出|产出|排放',
}
MESSAGES = {
    'review_pending': '宿主尚未确认该条结果。',
    'invalid_evidence': '出处超出本篇已登记的源文件、页或行，或该页存在解析缺口。',
    'unidentified_flow': '原表行中没有找到流名称。',
    'quantity_not_at_source': '原表行或所选列无法核对原值。多数值行需指定准确的数值列。',
    'scenario_column_mismatch': '情景标签在表头中，但不属于所选的数值列。',
    'unit_not_at_source': '未能在原表、表头或脚注核对单位。',
    'direction_not_at_source': '需提供能确认投入或产出的原文。',
    'context_not_at_source': '情景、工艺、活动或计量基准缺少原文支持。',
    'assumption_value_not_at_source': '建模信息及其情景需要附上可定位的原文表述。',
    'invalid_assumption_field': '建模字段不在七项建模假设范围内。',
    'conflicting_flows': '同文献、同口径的相同流有不同原值，需回查原表。',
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


def _aligned_header_cells(rows, row_entry, row_cell_count):
    """Yield (all_cells, target_cell) for aligned header lines matching the data row's column count."""
    column = row_entry['column_index']
    if not column:
        return
    for entry in rows:
        if entry['role'] != 'header' or entry['source_file_id'] != row_entry['source_file_id']:
            continue
        for line in entry['quote'].splitlines():
            header_cells = cells(line)
            if len(header_cells) == row_cell_count:
                yield header_cells, header_cells[column - 1]


def _cell_has_number(cell_text):
    return bool(re.search(rf'(?<![\w.,]){NUMBER}(?![\w.,])', norm(cell_text)))


UNIT_HINT_TOKENS = frozenset({
    'kg', 'g', 'mg', 'ug', 'µg', 't', 'kt', 'mt', 'ton', 'tons', 'tonne', 'tonnes', 'lb', 'lbs',
    'kwh', 'mwh', 'gwh', 'wh', 'j', 'kj', 'mj', 'gj', 'btu',
    'm', 'cm', 'mm', 'km', 'm2', 'm3', 'cm3', 'nm3', 'sm3', 'l', 'ml', 'hl', 'ha',
    'tkm', 'pkm', 'h', 'hr', 'hrs', 'hour', 'hours', 's', 'min', 'd', 'day', 'y', 'yr', 'year',
    'unit', 'units', 'piece', 'pieces', 'p', '%', 'wt%', 'vol%', 'mol', 'kmol', 'ppm',
    '千克', '公斤', '克', '吨', '千瓦时', '度', '兆焦', '立方米', '升', '千米', '公里', '小时',
})


def _looks_like_unit(text):
    token = norm(text)
    if not token or re.fullmatch(NUMBER, token):
        return False
    if '/' in token or '·' in token or '*' in token or 'co2' in token:
        return True
    parts = token.split()
    return bool(parts) and parts[0] in UNIT_HINT_TOKENS


def _header_unit_hint(cell_text, other_headers=(), claimed_unit=''):
    """Return explicit unit qualifiers in a header cell, e.g. 'Output (t)' -> ['t']."""
    matches = re.findall(r'\(([^()]+)\)|\[([^\[\]]+)\]', cell_text)
    hints = [norm(a or b) for a, b in matches if (a or b).strip()]
    claimed_in_other = bool(claimed_unit) and any(appears(claimed_unit, other) for other in other_headers)
    return [hint for hint in hints if _looks_like_unit(hint) or (claimed_in_other and not re.fullmatch(NUMBER, hint))]


def cells(line):
    if line.strip().startswith('|'):
        return [cell.strip() for cell in line.strip().strip('|').split('|')]
    return re.split(r' {2,}|\t+', line.strip())


def quantity(raw):
    value = norm(raw)
    if not value:
        return None, 'blank'
    if re.fullmatch(NUMBER, value):
        try:
            number = Decimal(value)
        except InvalidOperation:
            return None, 'as_reported'
        if not number or -300 <= number.adjusted() <= 300:
            return number, 'number'
    if value.startswith(('<', '>', '≤', '≥', '≦', '≧')):
        return None, 'inequality'
    if re.fullmatch(rf'{NUMBER}\s*(?:-|to|~|至)\s*{NUMBER}', value):
        return None, 'range'
    if value in {'nd', 'n.d.', 'n.d'}:
        return None, 'nd'
    if value in {'-', 'na', 'n/a', 'not reported'}:
        return None, 'missing_marker'
    return None, 'as_reported'


def anchor_evidence(anchors, document_id, sources, evidence):
    rows = []
    if not isinstance(anchors, list) or not 1 <= len(anchors) <= 32:
        raise ReviewError('invalid_evidence')
    for anchor in anchors:
        if not isinstance(anchor, dict):
            raise ReviewError('invalid_evidence')
        source_id = option(anchor, 'source_file_id')
        source = sources.get(source_id)
        page, start, end = (anchor.get(name) for name in ('page', 'start_line', 'end_line'))
        role, column_index = option(anchor, 'role'), anchor.get('column_index')
        if (not source or source['document_id'] != document_id or role not in ROLES
                or not all(type(n) is int for n in (page, start, end)) or not 1 <= start <= end
                or end - start > 11):
            raise ReviewError('invalid_evidence')
        page_record = next((item for item in source['pages'] if item['page'] == page), None)
        lines = page_record['text'].splitlines() if page_record and page_record['status'] == 'ok' else []
        if not lines or end > len(lines):
            raise ReviewError('invalid_evidence')
        quote = '\n'.join(lines[start - 1:end])
        if len(quote) > 3500 or not quote.strip():
            raise ReviewError('invalid_evidence')
        if column_index is not None and (type(column_index) is not int or column_index < 1 or start != end
                                         or column_index > len(cells(quote))):
            raise ReviewError('invalid_evidence')
        item = {key: source.get(key) for key in ('document_id', 'source_file_id', 'title', 'doi',
                                               'relationship', 'path', 'source_url', 'download_status')}
        item.update(page=page, page_label=page_record.get('page_label'), start_line=start, end_line=end,
                    quote=quote, role=role, table=option(anchor, 'table'), row=option(anchor, 'row'),
                    column=option(anchor, 'column'), section=option(anchor, 'section'),
                    column_index=column_index, backend=page_record.get('backend') or source.get('backend'))
        location = [source_id, page, start, end, role, item['table'], item['row'], item['column'],
                    item['section'], column_index, quote]
        item['evidence_id'] = 'ev-' + digest(location)[:16]
        rows.append(item)
    for row in rows:
        if row['table'] and not any(other['source_file_id'] == row['source_file_id']
                                    and appears(row['table'], other['quote']) for other in rows):
            raise ReviewError('invalid_evidence')
    evidence.update((row['evidence_id'], row) for row in rows)
    return rows


def get_flow(candidate, rows, document):
    name, unit = option(candidate, 'flow_name'), option(candidate, 'unit')
    direction = option(candidate, 'direction').lower()
    raw = candidate.get('raw_amount')
    row = next((entry for entry in rows if entry['role'] == 'row' and appears(name, entry['quote'])), None)
    if not row:
        row_entries = [entry for entry in rows if entry['role'] == 'row']
        if len(row_entries) == 1 and any(
            entry['source_file_id'] == row_entries[0]['source_file_id']
            and entry['role'] in ('header', 'text', 'footnote')
            and appears(name, entry['quote'])
            for entry in rows
        ):
            row = row_entries[0]
    if not row:
        raise ReviewError('unidentified_flow')
    column = row['column_index']
    if not isinstance(raw, str):
        raise ReviewError('quantity_not_at_source')
    row_cells = cells(row['quote'])
    inline_unit_verified = False
    if column is not None:
        value_cell = norm(row_cells[column - 1])
        if value_cell == norm(raw):
            pass
        elif raw.strip() and unit and value_cell in (norm(f'{raw} {unit}'), norm(f'{raw}{unit}')):
            inline_unit_verified = True
        else:
            raise ReviewError('quantity_not_at_source')
    else:
        raw_value = norm(raw)
        stripped, count = re.subn(r'(?<![\w.,+<>≤≥\-])' + re.escape(raw_value) + r'(?![\w.,])',
                                  '', norm(row['quote']), count=1) if raw_value else ('', 0)
        if (not count or re.search(r'[<>≤≥]\s+', stripped)
                or re.search(r'(?<![\w.,])' + NUMBER + r'(?![\w.,])', stripped)):
            raise ReviewError('quantity_not_at_source')
        # If the cell containing raw_amount also carries an explicit unit (e.g. "2 t"),
        # require the declared unit to match that inline unit instead of borrowing from elsewhere.
        for cell_text in row_cells:
            norm_cell = norm(cell_text)
            cell_stripped, cell_count = re.subn(
                r'(?<![\w.,+<>≤≥\-])' + re.escape(raw_value) + r'(?![\w.,])', '', norm_cell, count=1,
            ) if raw_value else ('', 0)
            if not cell_count:
                continue
            remainder = cell_stripped
            if len(row_cells) == 1 and name:
                remainder = re.sub(r'(?<!\w)' + re.escape(norm(name)) + r'(?!\w)', '', remainder, count=1)
            remainder = ' '.join(remainder.strip(' |,;()[]').split())
            if remainder:
                if not unit or not appears(unit, remainder):
                    raise ReviewError('unit_not_at_source')
                inline_unit_verified = True
            break

    aligned_headers = list(_aligned_header_cells(rows, row, len(row_cells))) if column is not None else []
    aligned_header_ids = {
        entry['evidence_id'] for entry in rows
        if column is not None and entry['role'] == 'header'
        and entry['source_file_id'] == row['source_file_id']
        and any(len(cells(line)) == len(row_cells) for line in entry['quote'].splitlines())
    }

    if not unit:
        raise ReviewError('unit_not_at_source')
    if not inline_unit_verified:
        unit_sources = []
        if column is not None:
            # Row cells may supply a shared Unit column (non-numeric cells only), not another value cell like "5 kg".
            unit_sources.extend(
                cell for idx, cell in enumerate(row_cells)
                if idx != column - 1 and not _cell_has_number(cell)
            )
            # Aligned header lines may only supply a unit from the selected column's own header cell.
            for header_cells, col_header in aligned_headers:
                unit_sources.append(col_header)
                other_headers = [cell for idx, cell in enumerate(header_cells) if idx != column - 1]
                hints = _header_unit_hint(col_header, other_headers=other_headers, claimed_unit=unit)
                if hints and not appears(unit, col_header) and not any(
                    appears(unit, cell) for idx, cell in enumerate(row_cells)
                    if idx != column - 1 and not _cell_has_number(cell)
                ):
                    raise ReviewError('unit_not_at_source')
        else:
            unit_sources.append(row['quote'])
        for item in rows:
            if item['role'] == 'footnote':
                unit_sources.append(item['quote'])
            elif item['role'] == 'header' and item['evidence_id'] not in aligned_header_ids:
                unit_sources.append(item['quote'])
            elif item['role'] == 'row' and item['evidence_id'] != row['evidence_id']:
                unit_sources.append(item['quote'])
        if not any(appears(unit, text) for text in unit_sources):
            raise ReviewError('unit_not_at_source')

    if direction not in DIRECTION:
        raise ReviewError('direction_not_at_source')
    opposite = 'output' if direction == 'input' else 'input'
    # If the selected column's own header explicitly states the opposite direction (e.g. "Output (t)"), reject.
    for _, col_header in aligned_headers:
        if (re.search(DIRECTION[opposite], col_header, re.IGNORECASE)
                and not re.search(DIRECTION[direction], col_header, re.IGNORECASE)):
            raise ReviewError('direction_not_at_source')
    direction_sources = []
    for item in rows:
        if item['role'] == 'header' and item['evidence_id'] in aligned_header_ids:
            for line in item['quote'].splitlines():
                hcells = cells(line)
                if len(hcells) == len(row_cells):
                    direction_sources.append(hcells[column - 1])
                else:
                    direction_sources.append(line)
        elif item['role'] in ('row', 'direction', 'header'):
            direction_sources.append(item['quote'])
    if not re.search(DIRECTION[direction], '\n'.join(direction_sources), re.IGNORECASE):
        raise ReviewError('direction_not_at_source')

    context = '\n'.join(item['quote'] for item in rows)
    extra = {field: option(candidate, field) for field in ('pathway', 'activity', 'basis', 'scenario')}
    if any(value and not appears(value, context) for value in extra.values()):
        raise ReviewError('context_not_at_source')
    scenario = extra['scenario']
    if scenario and column:
        for header_cells, col_header in aligned_headers:
            header_line = ' | '.join(header_cells)
            if appears(scenario, header_line) and not appears(scenario, col_header):
                raise ReviewError('scenario_column_mismatch')
    amount, kind = quantity(raw)
    return dict(title=document.get('title'), document_id=document['document_id'], flow_name=name,
                direction=direction, raw_amount=raw, amount=amount, quantity_type=kind, unit=unit,
                raw_unit=unit, evidence_ids=[item['evidence_id'] for item in rows], status='verified', **extra)


def get_assumption(candidate, rows, document):
    field, value, scenario = (option(candidate, key) for key in ('field', 'value', 'scenario'))
    if field not in FIELDS:
        raise ReviewError('invalid_assumption_field')
    unit = option(candidate, 'unit')
    indexed_rows = [row for row in rows if row['column_index']]
    aligned_headers = []
    aligned_header_ids = set()
    for row in indexed_rows:
        rcells = cells(row['quote'])
        aligned_headers.extend(_aligned_header_cells(rows, row, len(rcells)))
        for entry in rows:
            if (entry['role'] == 'header' and entry['source_file_id'] == row['source_file_id']
                    and any(len(cells(line)) == len(rcells) for line in entry['quote'].splitlines())):
                aligned_header_ids.add(entry['evidence_id'])
    if (not value or not any(appears(value, cells(row['quote'])[row['column_index'] - 1]
                                     if row['column_index'] else row['quote']) for row in rows)):
        raise ReviewError('assumption_value_not_at_source')
    if unit:
        unit_texts = [col_header for _, col_header in aligned_headers]
        for row in rows:
            if row['role'] == 'header' and row['evidence_id'] in aligned_header_ids:
                continue
            unit_texts.append(row['quote'])
        if not any(appears(unit, text) for text in unit_texts):
            raise ReviewError('assumption_value_not_at_source')
    if scenario:
        if not any(appears(scenario, row['quote']) for row in rows):
            raise ReviewError('assumption_value_not_at_source')
        for header_cells, col_header in aligned_headers:
            if appears(scenario, ' | '.join(header_cells)) and not appears(scenario, col_header):
                raise ReviewError('assumption_value_not_at_source')
    if unit and not appears(unit, value):
        value = f'{value} {unit}'
    return dict(document_id=document['document_id'], title=document.get('title'), field=field,
                value=value, scenario=scenario, evidence_ids=[item['evidence_id'] for item in rows],
                status='verified')


def issue_for(document_id, candidate, reason, anchors):
    anchor = anchors[0] if anchors else {}
    return dict(document_id=document_id, reason=reason,
                details=option(candidate, 'reason') or MESSAGES.get(reason, reason),
                scenario=option(candidate, 'scenario'), field=option(candidate, 'field'),
                source_file_id=anchor.get('source_file_id'), page=anchor.get('page'),
                table=anchor.get('table'), flow_name=option(candidate, 'flow_name'),
                raw_amount=candidate.get('raw_amount') if isinstance(candidate.get('raw_amount'), str) else None,
                raw_unit=option(candidate, 'unit'), evidence_ids=[item['evidence_id'] for item in anchors])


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
                issue = issue_for(row['document_id'], row, conflict, [])
                issue['evidence_ids'] = row['evidence_ids']
                if value_field == 'value':
                    issue['details'] += f" 原文值 {row['value']}"
                issues.append(issue)


def collect_records(job, drafts):
    documents = {doc['document_id']: dict(doc) for doc in job['documents']}
    sources = {source['source_file_id']: dict(source) for source in job['sources']}
    evidence, flows, assumptions = {}, [], []
    issues = job['issues'].copy()
    seen = set()
    for draft in drafts:
        document_id = option(draft, 'document_id') if isinstance(draft, dict) else ''
        if document_id not in documents or document_id in seen:
            raise ValueError('每篇已登记文献只接受一份按 document_id 隔离的草稿。')
        seen.add(document_id)
        title = option(draft, 'title')
        if title:
            anchors = []
            try:
                anchors = anchor_evidence(draft.get('title_evidence'), document_id, sources, evidence)
                if not any(row['relationship'] == 'main' and appears(title, row['quote']) for row in anchors):
                    raise ReviewError('invalid_evidence')
                documents[document_id]['title'] = title
                for source in sources.values():
                    if source['document_id'] == document_id:
                        source['title'] = title
                for row in anchors:
                    row['title'] = title
            except ReviewError as error:
                issues.append(issue_for(document_id, {'field': 'title'}, str(error), anchors))
        for field, target, validate, mode in (
            ('flows', flows, get_flow, 'lci'), ('assumptions', assumptions, get_assumption, 'assumptions'),
        ):
            if job['mode'] not in ('both', mode):
                continue
            candidates = draft.get(field, [])
            if not isinstance(candidates, list) or not all(isinstance(item, dict) for item in candidates):
                raise ValueError(f'{field} 应是记录列表。')
            for candidate in candidates:
                anchors = []
                try:
                    if candidate.get('evidence'):
                        anchors = anchor_evidence(candidate['evidence'], document_id, sources, evidence)
                    if candidate.get('review') != 'confirmed':
                        raise ReviewError('review_pending')
                    if not anchors:
                        raise ReviewError('invalid_evidence')
                    target.append(validate(candidate, anchors, documents[document_id]))
                except ReviewError as error:
                    issues.append(issue_for(document_id, candidate, str(error), anchors))
        draft_issues = draft.get('issues', [])
        if not isinstance(draft_issues, list):
            raise ValueError('issues 应是记录列表。')
        for item in draft_issues:
            if isinstance(item, dict):
                anchors = []
                if item.get('evidence'):
                    try:
                        anchors = anchor_evidence(item['evidence'], document_id, sources, evidence)
                    except ReviewError:
                        issues.append(issue_for(document_id, item, 'invalid_evidence', []))
                issues.append(issue_for(document_id, item, 'review_pending', anchors))
    for document_id in documents:
        if document_id not in seen:
            issues.append(dict(document_id=document_id, reason='draft_missing', details='本篇尚无经宿主复核的草稿。'))

    flow_key = ('document_id', 'flow_name', 'direction', 'unit', 'scenario', 'pathway', 'activity', 'basis')
    verified_flows = [dict(row, flow_id='flow-' + digest([key, norm(row['raw_amount'])])[:16])
                      for key, row in merge(flows, flow_key, 'raw_amount', 'conflicting_flows', issues)]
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
                       supplement_status=doc.get('supplement_status')) for document_id, doc in documents.items()]
    for source in sources.values():
        provenance.append({key: source.get(key) for key in ('document_id', 'source_file_id', 'title', 'doi',
                                                           'relationship', 'path', 'source_url',
                                                           'download_status', 'backend')})
    return dict(flows=verified_flows, assumptions=modeling, evidence=[*provenance, *evidence.values()], issues=issues)
