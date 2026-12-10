"""Route literature factor requests and project paper-reported GWP from LCIA exports."""

from collections import defaultdict
import re

from background import LOW_SCORE_THRESHOLD
from openalex import _doi_url


CLIMATE = re.compile(
    r'\b(?:GWP(?:\s*[-(]?\s*\d{2,3})?|global warming potential|climate change|'
    r'carbon footprint|GHG emissions|greenhouse gas emissions)\b|全球变暖潜[势值]|气候变化|碳足迹|温室气体排放',
    re.I,
)
COMPARATIVE = re.compile(
    r'\b(?:saving[s]?|avoided|reduction|reduces?|difference|increase|substitution)\b|减排量|减少量|增加量',
    re.I,
)
NUMBER = r'[-+−]?(?:(?:\d{1,3}(?:[, \u00a0]\d{3})+|\d+)(?:[.,]\d+)?|\.\d+)(?:\s*[Ee][+−-]?\d+|\s*[×x]\s*10(?:\^?[+−-]?\d+|[⁻⁺⁰¹²³⁴⁵⁶⁷⁸⁹]+))?'
MASS = r'(?:[kmtM]?g|[kM]?t(?:onnes?)?|lbs?|千克|公斤|毫克|克|吨)'
CO2 = r'(?:CO\s*[2₂]\s*[-– ]?\s*(?:eq(?:uiv(?:alent)?)?|e)\.?|二氧化碳当量|CO\s*[2₂]\s*当量)'
DENOMINATOR = r'(?:\s*(?:/|\bper\b)\s*[^;,\n\[(]+)?'
QUANTITY = re.compile(
    rf'(?<![\w.,])(?P<value>(?:[<>≤≥≈]\s*)?{NUMBER}(?:\s*(?:[–—~～±-]|to|至)\s*{NUMBER})?)'
    rf'\s*(?P<unit>{MASS}\s*{CO2}{DENOMINATOR})(?=$|[\s.,;:()\[\]/])', re.I,
)
MISSING = {'not mentioned', 'unknown', 'n/a', 'na', '未提及', '未报告', '无'}


def factor_route(local_result, decision=None):
    """A direct literature request has no local result; a fallback uses the existing receipt."""
    if local_result is None:
        return 'literature'
    web, upstream = local_result['web_search'], local_result['upstream']
    score = web.get('best_final_score')
    if score is not None and score >= LOW_SCORE_THRESHOLD:
        return 'local'
    if upstream['status'] == 'needed' or web.get('status') == 'pending_upstream':
        return 'upstream'
    if not web.get('should_prompt') or decision == 'skipped':
        return 'local_gap'
    return 'literature' if decision == 'agreed' else 'ask'


def gwp_results(documents, files, exports):
    """Read only existing, reviewed impact_results. Leave ambiguous quantities for source review."""
    documents = {doc['document_id']: doc for doc in documents}
    sources = defaultdict(dict)
    for file in files:
        if file.get('download_status') == 'available':
            sources[file['document_id']][file['source_file_id']] = file
    results, review_queue, gaps, seen, extracted = [], [], [], set(), set()
    for export in exports:
        review = export['review']
        fields = [row for row in review['assumptions'] if row.get('status') == 'verified'
                  and str(row.get('value') or '').strip().casefold() not in MISSING | {''}]
        for row in review['assumptions']:
            if row['document_id'] not in documents:
                raise ValueError('抽取回执含未登记在本次文献任务中的论文。')
            if row['field'] == 'impact_results' and row.get('status') == 'verified':
                extracted.add(row['document_id'])
        evidence = {entry['evidence_id']: entry for entry in review.get('evidence', []) if entry.get('evidence_id')}
        basis = defaultdict(set)
        for row in fields:
            if row['field'] == 'functional_unit':
                basis[row['document_id'], row.get('scenario') or ''].add(row['value'])
        for row in fields:
            if row['field'] != 'impact_results':
                continue
            doc_id = row['document_id']
            doc = documents[doc_id]
            scenario = row.get('scenario') or None
            scope = basis.get((doc_id, scenario or '')) or basis.get((doc_id, '')) or set()
            functional_unit = next(iter(scope)) if len(scope) == 1 else None
            cited = [evidence[eid] for eid in row.get('evidence_ids', [])
                     if eid in evidence and evidence[eid].get('document_id') == doc_id]
            material_ids = list(dict.fromkeys(entry['source_file_id'] for entry in cited
                                              if entry.get('source_file_id') in sources[doc_id]))
            if not material_ids and len(sources[doc_id]) == 1:
                material_ids = list(sources[doc_id])
            origin = {
                'document_id': doc_id, 'title': doc.get('title') or row.get('title'), 'doi': doc.get('doi'),
                'url': _doi_url(doc['doi']) if doc.get('doi') else doc.get('landing_url'),
                'scenario': scenario, 'functional_unit': functional_unit, 'source_note': row.get('source_note'),
                'evidence': cited,
                'source_files': [{key: sources[doc_id][sid].get(key) for key in (
                    'source_file_id', 'relationship', 'version', 'source_url', 'sha256')}
                    for sid in material_ids],
            }
            for part in re.split(r'[;；\r\n]+', row['value']):
                part = part.strip()
                match = QUANTITY.search(part)
                if COMPARATIVE.search(part) and not CLIMATE.search(part):
                    continue
                if not match or len(list(QUANTITY.finditer(part))) != 1 or COMPARATIVE.search(part):
                    if CLIMATE.search(part) or match:
                        review_queue.append(dict(origin, reported_text=part))
                    continue
                label = part[:match.start()].strip(' :：=–')
                if not scenario and not functional_unit and not label and not re.search(r'/|\bper\b', match['unit']):
                    review_queue.append(dict(origin, reported_text=part))
                    continue
                identity = (doc_id, scenario, functional_unit, part, row.get('source_note'))
                if identity in seen:
                    continue
                seen.add(identity)
                results.append(dict(origin, category_label=label or None, value=match['value'],
                                    unit=match['unit'].strip(), reported_text=part))
    result_ids = {row['document_id'] for row in results}
    review_ids = {row['document_id'] for row in review_queue}
    for doc_id, doc in documents.items():
        if doc_id not in result_ids:
            if doc_id in review_ids:
                status = 'gwp_needs_source_review'
            elif not sources[doc_id]:
                status = 'materials_unavailable'
            elif doc_id not in extracted:
                status = 'extraction_pending'
            else:
                status = 'no_usable_gwp_in_reviewed_materials'
            gaps.append(dict(document_id=doc_id, title=doc.get('title'), doi=doc.get('doi'),
                             url=doc.get('landing_url'), status=status))
        if doc.get('main_status') not in ('available_pdf', 'available_caj', 'xml_only', 'html_only', 'not_requested'):
            gaps.append(dict(document_id=doc_id, material='main', status=doc.get('main_status'),
                             reason=doc.get('main_reason')))
        if doc.get('supplement_status') in ('missing', 'failed', 'partial', 'unknown'):
            gaps.append(dict(document_id=doc_id, material='supplement', status=doc['supplement_status'],
                             reason=doc.get('supplement_reason')))
    return dict(status='partial' if gaps or review_queue else 'complete',
                count=len(results), results=results, review_queue=review_queue, gaps=gaps)

