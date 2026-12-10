"""End-to-end orchestration: select LCI flows, run background recommendations, and publish 3-sheet Excel."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import re
from uuid import uuid4

from background import (ASSETS, LOW_SCORE_THRESHOLD, WEB_SEARCH_PROMPT, _model, _region, _scope,
                        _unit, normalized, recommend)
from background_pipeline import _load_factors, _resolve_process_row
from background_store import open_database
from extraction_evidence import quantity
from extraction_workbook import write_workbook
from factor_literature import factor_route, gwp_results


VERSION = 'workflow-1'
AMBIGUOUS_FLOW_NAMES = frozenset({
    '', 'not mentioned', 'unknown', 'n a', 'na', 'none', 'total', 'subtotal', 'sum',
    'other', 'others', 'misc', 'miscellaneous', 'various', 'unspecified',
    'raw material', 'raw materials', 'input raw material', 'input material', 'feedstock',
    'distance', 'bulk density', 'density', 'moisture',
})
AMBIGUOUS_PATTERNS = (
    re.compile(r'^(?:input\s+)?raw\s+materials?\b', re.IGNORECASE),
    re.compile(r'^from\s+the\s+point\s+of\b', re.IGNORECASE),
    re.compile(r'^\b(?:distance|bulk\s+density|moisture\s+content)\b', re.IGNORECASE),
)
ELEMENTARY_EXACT = frozenset({
    'air', 'ambient air', 'flue gas', 'exhaust gas', 'off gas', 'wastewater', 'waste water',
    'carbon dioxide', 'co2', 'methane', 'ch4', 'nitrous oxide', 'n2o', 'nitrogen oxides', 'nox',
    'sulfur dioxide', 'so2', 'carbon monoxide', 'co', 'particulate matter', 'pm2 5', 'pm10',
    'land occupation', 'land transformation', 'sunlight', 'solar energy',
})
ELEMENTARY_PATTERNS = (
    re.compile(r'\bemissions?\b', re.IGNORECASE),
    re.compile(r'\bto\s+(?:air|water|soil)\b', re.IGNORECASE),
    re.compile(r'\bin\s+(?:air|water|ground|nature)\b', re.IGNORECASE),
    re.compile(r'\bbiogenic\b', re.IGNORECASE),
    re.compile(r'\bunspecified\s+natural\s+origin\b', re.IGNORECASE),
    re.compile(r'直接排放|废气|废水|大气排放|水体排放|土壤排放'),
)
STANDALONE_UNITS = frozenset({
    'kg', 'kilogram', 'kilograms', '千克', '公斤',
    'kwh', 'kilowatt hour', 'kilowatt hours', '千瓦时',
    'mj', 'm3', 'm2', 'm', 'l', 'unit', 'ha', 'hour', 'km',
    'tkm', 't·km', 'ton*km', 'tonne*km', 'metric ton*km', 'pkm', 'person*km',
})
PLAN_FLOW_FIELDS = frozenset({
    'flow_id', 'product', 'technology', 'region', 'year', 'unit', 'scope', 'system_model',
    'description', 'upstream_product', 'upstream_reason', 'assessment', 'pipeline_result',
    'web_search_decision', 'web_search_notes',
})


def _read_json(path: Path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def _write_json(path: Path, payload: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    stage = path.with_name(f'.{path.name}.{uuid4().hex}.tmp')
    try:
        stage.write_text(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + '\n',
                         encoding='utf-8')
        stage.replace(path)
    finally:
        stage.unlink(missing_ok=True)


def load_export(path: Path) -> dict:
    data = _read_json(path)
    review = data.get('review')
    if (not isinstance(data, dict) or data.get('stage') != 'extraction'
            or not isinstance(review, dict)
            or not isinstance(review.get('flows'), list)
            or not isinstance(review.get('assumptions'), list)):
        raise ValueError('请提供第二阶段 extraction.py export 生成的 export-*.json 回执。')
    return data


def _document_geographies(assumptions: list[dict]) -> dict[str, str]:
    values: dict[str, list[str]] = {}
    for row in assumptions:
        if row.get('status') != 'verified' or row.get('field') != 'geography':
            continue
        doc_id = row.get('document_id')
        value = str(row.get('value') or '').strip()
        if not doc_id or not value or normalized(value) in {'not mentioned', 'unknown'}:
            continue
        bucket = values.setdefault(doc_id, [])
        if value not in bucket:
            bucket.append(value)
    return {doc_id: items[0] for doc_id, items in values.items() if len(items) == 1}


def _classify_auto_input(flow: dict) -> str | None:
    direction = normalized(flow.get('direction'))
    if direction != 'input':
        return 'non_input_flow'
    name = str(flow.get('flow_name') or '').strip()
    key = normalized(name)
    if key in AMBIGUOUS_FLOW_NAMES or any(pattern.search(name) for pattern in AMBIGUOUS_PATTERNS):
        return 'ambiguous_flow_name'
    if key in ELEMENTARY_EXACT or any(pattern.search(name) for pattern in ELEMENTARY_PATTERNS):
        return 'elementary_or_emission_flow'
    return None


def _flow_pathway(flow: dict) -> str:
    return '; '.join(dict.fromkeys(value for value in (flow.get('pathway'), flow.get('scenario')) if value))


def select_flows(export_data: dict, *, flow_ids: tuple[str, ...] = (),
                 flow_names: tuple[str, ...] = (), auto_inputs: bool = False) -> dict:
    """Select confirmed LCI flows while keeping distinct flow_id rows separate."""
    review = export_data['review']
    flows = review['flows']
    geographies = _document_geographies(review['assumptions'])
    by_id = {row['flow_id']: row for row in flows if row.get('flow_id')}
    if len(by_id) != len(flows):
        raise ValueError('导出记录缺少唯一 flow_id，无法建立推荐关联。')

    if flow_ids:
        unknown = [fid for fid in flow_ids if fid not in by_id]
        if unknown:
            raise ValueError(f'指定的 flow_id 不在当前清单导出中：{", ".join(unknown)}')

    wanted_ids = set(flow_ids)
    wanted_names = {normalized(name) for name in flow_names if normalized(name)}
    use_auto = auto_inputs or (not wanted_ids and not wanted_names)

    selected, skipped = [], []
    for row in flows:
        fid = row['flow_id']
        name_key = normalized(row.get('flow_name'))
        if wanted_ids or wanted_names:
            matched_explicit = fid in wanted_ids or (bool(wanted_names) and name_key in wanted_names)
            if not matched_explicit and not auto_inputs:
                skipped.append({'flow_id': fid, 'flow_name': row.get('flow_name'),
                                'direction': row.get('direction'), 'reason': 'not_selected'})
                continue
            if not matched_explicit and use_auto:
                skip_reason = _classify_auto_input(row)
                if skip_reason:
                    skipped.append({'flow_id': fid, 'flow_name': row.get('flow_name'),
                                    'direction': row.get('direction'), 'reason': skip_reason})
                    continue
        else:
            skip_reason = _classify_auto_input(row)
            if skip_reason:
                skipped.append({'flow_id': fid, 'flow_name': row.get('flow_name'),
                                'direction': row.get('direction'), 'reason': skip_reason})
                continue

        selected.append({
            'flow_id': fid,
            'document_id': row.get('document_id'),
            'title': row.get('title'),
            'flow_name': row.get('flow_name'),
            'direction': row.get('direction'),
            'raw_amount': row.get('raw_amount'),
            'unit': row.get('unit'),
            'pathway': row.get('pathway') or '',
            'scenario': row.get('scenario') or '',
            'activity': row.get('activity') or '',
            'basis': row.get('basis') or '',
            'document_geography': geographies.get(row.get('document_id')),
        })

    return {
        'stage': 'workflow_selection',
        'rule_version': VERSION,
        'extraction_run_id': export_data.get('run_id'),
        'total_flows': len(flows),
        'selected_count': len(selected),
        'skipped_count': len(skipped),
        'selected': selected,
        'skipped': skipped,
    }


def _standalone_unit(unit: str | None) -> str | None:
    text = str(unit or '').strip()
    if not text or '/' in text:
        return None
    if text.casefold() in STANDALONE_UNITS or normalized(text) in STANDALONE_UNITS:
        return text
    return None


def _load_plan(path: Path | None) -> tuple[dict, dict[str, dict]]:
    if path is None:
        return {}, {}
    raw = _read_json(path)
    if not isinstance(raw, dict):
        raise ValueError('批量推荐配置 plan.json 必须是 JSON 对象。')
    unknown_top = set(raw) - {'defaults', 'flows'}
    if unknown_top:
        raise ValueError(f'批量推荐配置包含未支持顶层字段：{", ".join(sorted(unknown_top))}')
    defaults = raw.get('defaults') or {}
    if not isinstance(defaults, dict):
        raise ValueError('plan.json 的 defaults 必须是 JSON 对象。')
    allowed_defaults = {'region', 'year', 'system_model', 'scope'}
    if set(defaults) - allowed_defaults:
        raise ValueError('plan.json 的 defaults 仅支持 region、year、system_model、scope。')

    entries = raw.get('flows') or {}
    per_flow: dict[str, dict] = {}
    if isinstance(entries, dict):
        items = list(entries.items())
    elif isinstance(entries, list):
        items = []
        for entry in entries:
            if not isinstance(entry, dict) or not entry.get('flow_id'):
                raise ValueError('plan.json 的 flows 列表项必须包含 flow_id。')
            items.append((entry['flow_id'], entry))
    else:
        raise ValueError('plan.json 的 flows 必须是对象或列表。')

    for fid, entry in items:
        if not isinstance(entry, dict):
            raise ValueError(f'plan.json 中 {fid} 的配置必须是 JSON 对象。')
        unknown_fields = set(entry) - PLAN_FLOW_FIELDS
        if unknown_fields:
            raise ValueError(f'plan.json 中 {fid} 包含未支持字段：{", ".join(sorted(unknown_fields))}')
        decision = entry.get('web_search_decision')
        if decision is not None and decision not in {'agreed', 'skipped'}:
            raise ValueError(f'plan.json 中 {fid} 的 web_search_decision 仅支持 agreed 或 skipped。')
        per_flow[fid] = entry
    return defaults, per_flow


def _format_factor_unit(factors: dict) -> str:
    numerator = str(factors.get('numerator_unit') or '').strip()
    ref_unit = str(factors.get('reference_unit') or '').strip()
    quantity = factors.get('reference_quantity')
    if not numerator:
        return ''
    if not ref_unit:
        return numerator
    if quantity in (None, 1, 1.0):
        return f'{numerator}/{ref_unit}'
    qty_text = f'{quantity:g}' if isinstance(quantity, (int, float)) else str(quantity)
    return f'{numerator}/({qty_text} {ref_unit})'


def _restore_workbook_flows(flows: list[dict]) -> list[dict]:
    restored = []
    for row in flows:
        item = dict(row)
        if item.get('amount') is None and item.get('quantity_type') == 'number':
            raw_amount = str(item.get('raw_amount') or '').strip()
            if raw_amount:
                number, kind = quantity(raw_amount)
                if kind == 'number' and number is not None:
                    item['amount'] = number
        restored.append(item)
    return restored


def _build_workbook_rows(flow_records: list[dict]) -> list[dict]:
    """Build clean user-facing recommendation rows; unmatched/prompt states stay in JSON & chat only."""
    rows = []
    for record in flow_records:
        flow = record['flow']
        result = record['result']
        for candidate in result.get('recommendations') or ():
            factors = candidate.get('factors') or {}
            rows.append({
                'document_id': flow.get('document_id'),
                'title': flow.get('title'),
                'flow_name': flow.get('flow_name'),
                'pathway': _flow_pathway(flow),
                'process_name': candidate.get('name'),
                'region': candidate.get('region'),
                'dataset_version': result.get('dataset_version'),
                'score': candidate.get('score'),
                'grade': candidate.get('grade'),
                'reason': candidate.get('reason'),
                'gwp100': factors.get('gwp100'),
                'gwp500': factors.get('gwp500'),
                'factor_unit': _format_factor_unit(factors),
            })
    return rows


def _bind_pipeline_result(connection, result: dict, query: dict, database: dict) -> dict:
    flow_id = query['flow_id']
    wrong = f'{flow_id} 的 pipeline_result 与当前清单流不匹配，请为这条流重新运行 finalize'
    if (not isinstance(result, dict) or result.get('stage') != 'background_recommendation'
            or not isinstance(result.get('recommendations'), list)
            or not isinstance(result.get('web_search'), dict)):
        raise ValueError(f'{flow_id} 的 pipeline_result 须为 background_pipeline.py finalize 输出。')
    bound = result.get('query')
    if not isinstance(bound, dict) or bound.get('flow_id') != flow_id:
        raise ValueError(f'{wrong}，并传入正确的 flow_id。')
    if result.get('dataset_fingerprint') != database['dataset_fingerprint']:
        raise ValueError(f'{wrong}，dataset_fingerprint 与当前本地库不一致。')
    targets = {normalized(value) for field in ('product', 'product_name_en', 'product_name_cn')
               if isinstance(value := bound.get(field), str) and value.strip()}
    if normalized(query['product']) not in targets:
        raise ValueError(f'{wrong}，目标产品不一致。')

    bound_region = bound.get('region') or bound.get('geography')
    if query.get('region') and bound_region and _region(str(query['region'])) != _region(str(bound_region)):
        raise ValueError(f'{wrong}，目标地区不一致。')
    for field, canonical, label in (('unit', _unit, '单位'), ('system_model', _model, '系统模型'),
                                    ('year', str, '年份'), ('scope', normalized, '过程范围'),
                                    ('technology', normalized, '工艺')):
        if (query.get(field) and bound.get(field)
                and canonical(str(query[field])) != canonical(str(bound[field]))):
            raise ValueError(f'{wrong}，目标{label}不一致。')

    unit = query.get('unit') or bound.get('unit')
    model = query.get('system_model') or bound.get('system_model')
    scope = query.get('scope') or bound.get('scope')
    recommendations = []
    for candidate in result['recommendations']:
        if not isinstance(candidate, dict) or not isinstance(pid := candidate.get('process_id'), str) or not pid:
            raise ValueError(f'{wrong}，缺少 process_id。')
        try:
            row = _resolve_process_row(
                connection,
                process_id=pid,
                process_name=candidate.get('name'),
                geography=candidate.get('region'),
            )
        except ValueError as error:
            raise ValueError(f'{wrong}，过程 {pid} 无法与当前本地库核对。') from error
        factors = _load_factors(connection, pid)
        if model and _model(str(model)) != _model(row['system_model']):
            raise ValueError(f'{wrong}，过程 {pid} 的系统模型不一致。')
        kind = candidate.get('match_type')
        if kind not in ('direct', 'upstream_proxy'):
            raise ValueError(f'{wrong}，过程 {pid} 缺少可识别的匹配类型。')
        if kind == 'direct':
            ref_unit = factors['reference_unit']
            if unit and ref_unit and _unit(str(unit)) != _unit(ref_unit):
                raise ValueError(f'{wrong}，直接匹配过程 {pid} 的参考单位不一致。')
            if scope and scope != _scope(row):
                raise ValueError(f'{wrong}，直接匹配过程 {pid} 的过程范围不一致。')

        facts = {key: row[key] for key in ('native_process_id', 'native_product_id', 'name',
                                          'year', 'system_model', 'version', 'source_url', 'process_type')}
        refreshed = dict(candidate, **facts, region=row['region'] or '',
                         technology=row['technology'] or '', description=row['description'] or '',
                         product={'product_id': row['product_id'], 'name': row['product_name'],
                                  'name_zh': row['product_name_zh']},
                         factors=factors)
        if kind == 'upstream_proxy':
            proxy = candidate.get('proxy_difference') or {}
            refreshed['proxy_difference'] = dict(proxy, target_product=query['product'],
                                                  proxy_product=row['product_name'],
                                                  proxy_unit=factors['reference_unit'])
        recommendations.append(refreshed)
    return dict(result, dataset_version=database['dataset_version'], recommendations=recommendations)


def recommend_export_flows(export_data: dict, *, database_path: Path, vector_path: Path | None = None,
                           embedding_mode: str = 'keyword', flow_ids: tuple[str, ...] = (),
                           flow_names: tuple[str, ...] = (), auto_inputs: bool = False,
                           plan_path: Path | None = None, include_candidates: bool = False,
                           workbook_path: Path | None = None, use_local_settings: bool = True) -> dict:
    """Run local background recommendations for selected LCI flows and optionally export 3-sheet Excel."""
    defaults, per_flow = _load_plan(plan_path)
    selection = select_flows(export_data, flow_ids=flow_ids, flow_names=flow_names, auto_inputs=auto_inputs)
    selected_ids = {item['flow_id'] for item in selection['selected']}
    extra_plan_ids = sorted(set(per_flow) - selected_ids)
    if extra_plan_ids and (flow_ids or flow_names):
        raise ValueError(f'plan.json 包含未选中的 flow_id：{", ".join(extra_plan_ids)}')

    vector_file = vector_path or Path(database_path).with_name('product_vectors.npz')
    flow_records = []
    pending_upstream = []
    low_score_prompts = []
    literature_requests = []

    with closing(open_database(database_path)) as connection:
        database = dict(connection.execute('SELECT key, value FROM metadata'))
        for flow in selection['selected']:
            fid = flow['flow_id']
            override = per_flow.get(fid, {})
            query = {
                'product': override.get('product') or flow['flow_name'],
                'flow_id': fid,
            }
            region = override.get('region') or defaults.get('region') or flow.get('document_geography')
            if region:
                query['region'] = region
            for key in ('technology', 'year', 'scope', 'system_model', 'description'):
                value = override.get(key) if key in override else defaults.get(key)
                if value is not None:
                    query[key] = value
            unit = override.get('unit') if 'unit' in override else _standalone_unit(flow.get('unit'))
            if unit:
                query['unit'] = unit
            if 'description' not in query:
                context_parts = [part for part in (
                    f"Pathway: {_flow_pathway(flow)}" if _flow_pathway(flow) else '',
                    f"Activity: {flow['activity']}" if flow.get('activity') else '',
                    f"LCI amount: {flow.get('raw_amount')} {flow.get('unit') or ''}".strip()
                    if flow.get('raw_amount') else '',
                    f"Basis: {flow['basis']}" if flow.get('basis') else '',
                ) if part]
                if context_parts:
                    query['description'] = '; '.join(context_parts)

            if 'pipeline_result' in override and override['pipeline_result'] is not None:
                raw_pr = override['pipeline_result']
                if isinstance(raw_pr, str):
                    pr_path = Path(raw_pr)
                    if not pr_path.is_absolute() and plan_path is not None:
                        pr_path = (plan_path.parent / pr_path).resolve()
                    result = _read_json(pr_path)
                elif isinstance(raw_pr, dict):
                    result = raw_pr
                else:
                    raise ValueError(f'{fid} 的 pipeline_result 须为路径或 JSON 对象。')
                result = _bind_pipeline_result(connection, result, query, database)
            else:
                result = recommend(
                    connection,
                    query,
                    embedding_mode=embedding_mode,
                    vector_path=vector_file,
                    upstream_product=override.get('upstream_product'),
                    upstream_reason=override.get('upstream_reason'),
                    assessment=override.get('assessment'),
                    include_candidates=include_candidates,
                    use_local_settings=use_local_settings,
                )
            decision = override.get('web_search_decision')
            decision_notes = override.get('web_search_notes')
            record = {
                'flow_id': fid,
                'flow': flow,
                'result': result,
                'web_search_decision': decision,
                'web_search_notes': decision_notes,
            }
            flow_records.append(record)
            route = factor_route(result, decision)
            record['factor_route'] = route
            if route == 'upstream':
                pending_upstream.append({'flow_id': fid, 'flow_name': flow['flow_name'],
                                         'direct_best_score': result['direct_best_score']})
            elif route == 'ask':
                low_score_prompts.append({
                    'flow_id': fid,
                    'flow_name': flow['flow_name'],
                    'pathway': _flow_pathway(flow),
                    'unit': flow.get('unit'),
                    'best_final_score': result['web_search']['best_final_score'],
                    'prompt': WEB_SEARCH_PROMPT,
                })
            elif route == 'literature':
                literature_requests.append({'flow_id': fid, 'query': query})

    workbook_rows = _build_workbook_rows(flow_records)
    published_workbook = None
    if workbook_path is not None:
        review = export_data['review']
        write_workbook(
            workbook_path,
            flows=_restore_workbook_flows(review['flows']),
            assumptions=review['assumptions'],
            recommendations=workbook_rows,
        )
        published_workbook = str(Path(workbook_path).resolve())

    status = 'complete'
    if (export_data.get('status') == 'partial' or pending_upstream or low_score_prompts or literature_requests
            or any(not rec['result']['recommendations'] for rec in flow_records)):
        status = 'partial'

    return {
        'stage': 'workflow_recommendation',
        'rule_version': VERSION,
        'created_at': datetime.now(timezone.utc).isoformat(),
        'extraction_run_id': export_data.get('run_id'),
        'extraction_status': export_data.get('status'),
        'status': status,
        'threshold': LOW_SCORE_THRESHOLD,
        'selected_count': len(flow_records),
        'skipped_count': selection['skipped_count'],
        'pending_upstream_flows': pending_upstream,
        'low_score_flows': low_score_prompts,
        'literature_requests': literature_requests,
        'workbook': published_workbook,
        'workbook_recommendation_rows': len(workbook_rows),
        'skipped_flows': selection['skipped'],
        'flows': flow_records,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description='串联清单导出与背景因子批量推荐，并发布三工作表 Excel。')
    commands = parser.add_subparsers(dest='command', required=True)

    select_cmd = commands.add_parser('select-flows', help='从第二阶段 export-*.json 筛选待匹配清单流')
    select_cmd.add_argument('--export', type=Path, required=True)
    select_cmd.add_argument('--flow-id', action='append', default=[])
    select_cmd.add_argument('--flow-name', action='append', default=[])
    select_cmd.add_argument('--auto-inputs', action='store_true')
    select_cmd.add_argument('--output', type=Path)

    rec_cmd = commands.add_parser('recommend-flows', help='按 flow_id 批量执行背景推荐并可选导出三表 Excel')
    rec_cmd.add_argument('--export', type=Path, required=True)
    rec_cmd.add_argument('--database', type=Path, default=ASSETS / 'background.sqlite')
    rec_cmd.add_argument('--vectors', type=Path)
    rec_cmd.add_argument('--embedding', choices=('auto', 'keyword', 'jina'), default='auto')
    rec_cmd.add_argument('--flow-id', action='append', default=[])
    rec_cmd.add_argument('--flow-name', action='append', default=[])
    rec_cmd.add_argument('--auto-inputs', action='store_true')
    rec_cmd.add_argument('--plan', type=Path)
    rec_cmd.add_argument('--include-candidates', action='store_true')
    rec_cmd.add_argument('--workbook', type=Path)
    rec_cmd.add_argument('--output', type=Path)

    route_cmd = commands.add_parser('factor-route', help='根据请求或本地推荐回执确定因子流程')
    entry = route_cmd.add_mutually_exclusive_group(required=True)
    entry.add_argument('--direct', action='store_true')
    entry.add_argument('--local-result', type=Path)
    route_cmd.add_argument('--decision', choices=('agreed', 'skipped'))

    gwp_cmd = commands.add_parser('literature-gwp', help='从现有抽取结果交付论文报告的 GWP')
    gwp_cmd.add_argument('--manifest', type=Path, required=True)
    gwp_cmd.add_argument('--export', action='append', type=Path, default=[])
    gwp_cmd.add_argument('--output', type=Path)

    args = parser.parse_args(argv)
    try:
        if args.command == 'factor-route':
            local = _read_json(args.local_result) if args.local_result else None
            print(json.dumps({'route': factor_route(local, args.decision)}, ensure_ascii=False))
            return 0
        if args.command == 'literature-gwp':
            from extraction import read_manifest
            _, documents, files = read_manifest(args.manifest)
            result = gwp_results(documents.values(), files, [load_export(path) for path in args.export])
            if args.output:
                _write_json(args.output, result)
                print(json.dumps({'output': str(args.output.resolve()), 'count': result['count'],
                                  'status': result['status']}, ensure_ascii=False))
            else:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        export_data = load_export(args.export)
        if args.command == 'select-flows':
            result = select_flows(export_data, flow_ids=tuple(args.flow_id),
                                  flow_names=tuple(args.flow_name), auto_inputs=args.auto_inputs)
        else:
            result = recommend_export_flows(
                export_data,
                database_path=args.database,
                vector_path=args.vectors,
                embedding_mode=args.embedding,
                flow_ids=tuple(args.flow_id),
                flow_names=tuple(args.flow_name),
                auto_inputs=args.auto_inputs,
                plan_path=args.plan,
                include_candidates=args.include_candidates,
                workbook_path=args.workbook,
            )
        if args.output:
            _write_json(args.output, result)
            print(json.dumps({
                'output': str(args.output.resolve()),
                'selected_count': result['selected_count'],
                'workbook': result.get('workbook'),
                'low_score_flows': len(result.get('low_score_flows', [])),
                'pending_upstream_flows': len(result.get('pending_upstream_flows', [])),
                'literature_requests': len(result.get('literature_requests', [])),
            }, ensure_ascii=False))
        else:
            print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as error:
        parser.error(str(error))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
