"""Decoupled stage-bridge CLI for the 5-node LCA background recommendation pipeline.

Each LLM prompt node (01-extract-input, 02-filter-flow, 03-filter-process, 04-score,
05-analysis-product) runs in its own isolated context and exchanges minimal structured
JSON through the deterministic database commands in this script:

  1. recall-products : LCA alias standardization + bilingual hybrid recall (Top 20 products)
  2. list-processes  : Expand chosen reference_products to lightweight {process_name, geography} list (<=500)
  3. fetch-details   : Fetch full description/technology for chosen processes (strictly WITHOUT GWP values)
  4. finalize        : Validate PROMPT_SCORE output, merge direct + optional fallback, enforce >=40 Top 3,
                       backfill verified GWP100/GWP500 from SQLite, and emit fallback / 65-pt web_search signals
"""

import argparse
from contextlib import closing
import json
from pathlib import Path
from uuid import uuid4

from background import ASSETS, LOW_SCORE_THRESHOLD, SCORE_LIMITS, WEB_SEARCH_PROMPT, normalized
from background_store import open_database, tokenize
from background_vectors import VectorUnavailable, load_settings, rank_products


PIPELINE_VERSION = 'pipeline-1'


def _read_json(path: Path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def _write_json(path: Path, payload) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    stage = path.with_name(f'.{path.name}.{uuid4().hex}.tmp')
    try:
        stage.write_text(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + '\n',
                         encoding='utf-8')
        stage.replace(path)
    finally:
        stage.unlink(missing_ok=True)


def _format_factor_unit(numerator: str | None, quantity, ref_unit: str | None) -> str:
    num = str(numerator or '').strip()
    unit = str(ref_unit or '').strip()
    if not num:
        return ''
    if not unit:
        return num
    if quantity in (None, 1, 1.0):
        return f'{num}/{unit}'
    qty_text = f'{quantity:g}' if isinstance(quantity, (int, float)) else str(quantity)
    return f'{num}/({qty_text} {unit})'


def _lca_dict_standardize(products: dict[str, dict], product_en: str) -> list[str]:
    """Match product_en against imported LCA dictionary aliases and return canonical names."""
    key = normalized(product_en)
    if not key:
        return []
    matches = []
    for record in products.values():
        canonical = record['name']
        if normalized(canonical) == key:
            return [canonical]
        aliases = json.loads(record['aliases'] or '[]')
        if any(normalized(alias) == key for alias in aliases if isinstance(alias, str)):
            if canonical not in matches:
                matches.append(canonical)
    return matches


def _fts_rank(connection, query_text: str, limit: int) -> list[str]:
    tokens = list(dict.fromkeys(tokenize(query_text).split()))[:32]
    if not tokens:
        return []
    strict_q = ' AND '.join('"' + token.replace('"', '""') + '"' for token in tokens)
    hits = [row[0] for row in connection.execute(
        'SELECT product_id FROM product_search WHERE product_search MATCH ? ORDER BY bm25(product_search), product_id LIMIT ?',
        (strict_q, limit),
    )]
    if len(hits) < limit and len(tokens) > 1:
        broad_q = ' OR '.join('"' + token.replace('"', '""') + '"' for token in tokens)
        extra = [row[0] for row in connection.execute(
            'SELECT product_id FROM product_search WHERE product_search MATCH ? ORDER BY bm25(product_search), product_id LIMIT ?',
            (broad_q, limit),
        )]
        hits = list(dict.fromkeys([*hits, *extra]))[:limit]
    return hits


def recall_products(connection, *, product_en: str = '', product_cn: str = '',
                    embedding_mode: str = 'keyword', vector_path: Path | None = None,
                    api_key: str | None = None, use_local_settings: bool = False,
                    limit: int = 20) -> dict:
    """Node 2 bridge: LCA alias standardization + bilingual hybrid RRF recall (0.7 semantic + 0.3 keyword)."""
    if not normalized(product_en) and not normalized(product_cn):
        raise ValueError('请至少提供英文或中文产品名称。')
    metadata = dict(connection.execute('SELECT key, value FROM metadata'))
    fingerprint = metadata['dataset_fingerprint']
    products = {row['product_id']: dict(row) for row in connection.execute('SELECT * FROM products')}

    dict_synonyms = _lca_dict_standardize(products, product_en)
    query_en = dict_synonyms[0] if dict_synonyms else (product_en or '').strip()
    query_cn = (product_cn or '').strip()

    # Keyword channel (exact matches first, then bilingual FTS5 BM25 prioritizing query_cn + query_en)
    exact_ids = []
    for key in (normalized(query_en), normalized(product_en), normalized(query_cn)):
        if not key:
            continue
        for pid, rec in products.items():
            aliases = json.loads(rec['aliases'] or '[]')
            if any(normalized(label) == key for label in (rec['name'], rec['name_zh'], *aliases) if label):
                if pid not in exact_ids:
                    exact_ids.append(pid)

    kw_cn = _fts_rank(connection, query_cn, limit) if query_cn else []
    kw_en = _fts_rank(connection, query_en, limit) if query_en else []
    keyword_ids = list(dict.fromkeys([*exact_ids, *kw_cn, *kw_en]))[:limit]

    # Semantic channel (0.7 weight, using standardized English query matching recommend_RAG.py)
    via = {'requested': embedding_mode, 'actual': 'keyword', 'reason': None}
    vector_ids = []
    if embedding_mode == 'jina':
        try:
            if vector_path is None:
                raise VectorUnavailable('index_missing')
            settings = {}
            if use_local_settings:
                api_key, config = load_settings()
                settings['options'] = config
            semantic_query = query_en or query_cn
            vector_ids = rank_products(semantic_query, vector_path, dataset_fingerprint=fingerprint,
                                       product_ids=set(products), api_key=api_key, limit=limit, **settings)
        except VectorUnavailable as error:
            via['reason'] = error.reason
        else:
            via['actual'] = 'jina+keyword'

    # RRF fusion: semantic 0.7, keyword 0.3, rrf_k=60 (aligned with recommend_RAG.py)
    fused: dict[str, float] = {}
    for rank_list, weight in ((vector_ids, 0.7), (keyword_ids, 0.3)):
        for rank, pid in enumerate(rank_list, start=1):
            if pid in products:
                fused[pid] = fused.get(pid, 0.0) + weight / (60 + rank)

    ordered_ids = sorted(fused, key=lambda pid: (-fused[pid], pid))[:limit]
    reference_products = [products[pid]['name'] for pid in ordered_ids]
    products_meta = [
        {'product_id': pid, 'reference_product': products[pid]['name'], 'name_zh': products[pid]['name_zh']}
        for pid in ordered_ids
    ]
    return {
        'stage': 'recall_products',
        'pipeline_version': PIPELINE_VERSION,
        'dataset_version': metadata['dataset_version'],
        'dataset_fingerprint': fingerprint,
        'dict_synonyms': dict_synonyms,
        'query_en': query_en,
        'query_cn': query_cn,
        'retrieval': via,
        'count': len(reference_products),
        'reference_products': reference_products,
        'products_meta': products_meta,
    }


def list_processes(connection, product_names: list[str], *, system_model: str | None = None,
                   limit: int = 500) -> dict:
    """Node 4 bridge: expand selected reference_products into lightweight {process_name, geography} list."""
    wanted = [normalized(name) for name in product_names if normalized(name)]
    if not wanted:
        return {'stage': 'list_processes', 'pipeline_version': PIPELINE_VERSION,
                'count': 0, 'reference_processes': [], 'processes': []}
    wanted_set = set(wanted)
    rows = connection.execute('''
        SELECT p.process_id, p.name AS process_name, p.region AS geography,
               p.system_model, p.process_type, pr.name AS product_name
        FROM processes p
        JOIN products pr ON p.product_id = pr.product_id
        ORDER BY p.name, p.region, p.process_id
    ''')
    seen = set()
    processes = []
    reference_processes = []
    for row in rows:
        if normalized(row['product_name']) not in wanted_set:
            continue
        if system_model and normalized(row['system_model']) != normalized(system_model):
            continue
        pair = (row['process_name'], row['geography'] or '')
        if pair in seen:
            continue
        seen.add(pair)
        processes.append({
            'process_id': row['process_id'],
            'process_name': row['process_name'],
            'geography': row['geography'] or '',
            'product_name': row['product_name'],
            'system_model': row['system_model'],
        })
        reference_processes.append({
            'process_name': row['process_name'],
            'geography': row['geography'] or '',
        })
        if len(processes) >= limit:
            break
    return {
        'stage': 'list_processes',
        'pipeline_version': PIPELINE_VERSION,
        'selected_products': product_names,
        'count': len(processes),
        'reference_processes': reference_processes,
        'processes': processes,
    }


def _resolve_process_row(connection, *, process_id: str | None = None,
                         process_name: str | None = None, geography: str | None = None):
    if process_id:
        row = connection.execute('''
            SELECT p.*, pr.name AS product_name, pr.name_zh AS product_name_zh
            FROM processes p JOIN products pr ON p.product_id = pr.product_id
            WHERE p.process_id = ?
        ''', (process_id,)).fetchone()
        if row:
            return row
        raise ValueError(f'未在本地库找到指定的 process_id: {process_id}')
    name_clean = (process_name or '').strip()
    geo_clean = (geography or '').strip()
    if not name_clean:
        raise ValueError('候选过程缺少 process_name。')
    rows = connection.execute('''
        SELECT p.*, pr.name AS product_name, pr.name_zh AS product_name_zh
        FROM processes p JOIN products pr ON p.product_id = pr.product_id
        WHERE p.name = ? AND coalesce(p.region, '') = ?
        ORDER BY p.process_id
    ''', (name_clean, geo_clean)).fetchall()
    if not rows:
        # Case-insensitive fallback match on process_name + geography
        all_rows = connection.execute('''
            SELECT p.*, pr.name AS product_name, pr.name_zh AS product_name_zh
            FROM processes p JOIN products pr ON p.product_id = pr.product_id
            WHERE lower(p.name) = lower(?) AND lower(coalesce(p.region, '')) = lower(?)
            ORDER BY p.process_id
        ''', (name_clean, geo_clean)).fetchall()
        rows = all_rows
    if not rows:
        raise ValueError(f'未在本地库找到过程: {name_clean!r} ({geo_clean!r})')
    return rows[0]


def fetch_details(connection, *, selections: list[dict] | None = None,
                  process_ids: list[str] | None = None) -> dict:
    """Node 5 bridge: fetch full description & technology WITHOUT GWP values for PROMPT_SCORE."""
    candidates = []
    seen = set()
    items = list(selections or []) + [{'process_id': pid} for pid in (process_ids or [])]
    for item in items:
        if not isinstance(item, dict):
            continue
        row = _resolve_process_row(
            connection,
            process_id=item.get('process_id'),
            process_name=item.get('process_name'),
            geography=item.get('geography'),
        )
        if row['process_id'] in seen:
            continue
        seen.add(row['process_id'])
        candidates.append({
            'rank': len(candidates) + 1,
            'process_id': row['process_id'],
            'process_name': row['name'],
            'product_name': row['product_name'],
            'product_name_zh': row['product_name_zh'],
            'description': row['description'] or '',
            'technology': row['technology'] or '',
            'process_type': row['process_type'] or '',
            'geography': row['region'] or '',
            'year': row['year'],
            'time': str(row['year']) if row['year'] is not None else 'unknown',
            'system_model': row['system_model'],
            'version': row['version'],
            'reference_unit': row['reference_unit'],
        })
    return {
        'stage': 'fetch_details',
        'pipeline_version': PIPELINE_VERSION,
        'count': len(candidates),
        'candidate_data': candidates,
    }


def _level_and_grade(score: int) -> tuple[str, str]:
    if score >= 80:
        return 'High (>=80)', '高'
    if score >= 60:
        return 'Medium (60-79)', '中'
    if score >= 40:
        return 'Low (40-59)', '低'
    return 'Very Low (0-39)', '极低'


def _load_factors(connection, process_id: str) -> dict:
    row = connection.execute('''
        SELECT f.*, p.reference_unit AS process_ref_unit
        FROM processes p LEFT JOIN factors f ON p.process_id = f.process_id
        WHERE p.process_id = ?
    ''', (process_id,)).fetchone()
    origin = row['source'] if row else None
    missing_reason = 'indicator_not_reported_in_source_row' if origin else 'no_verified_cumulative_lcia_link'
    ref_unit = (row['reference_unit'] if row else None) or (row['process_ref_unit'] if row else None)
    numerator = row['numerator_unit'] if row else None
    ref_qty = row['reference_quantity'] if row else None
    return {
        'gwp100': row['gwp100'] if row else None,
        'gwp500': row['gwp500'] if row else None,
        'reference_quantity': ref_qty,
        'reference_unit': ref_unit,
        'numerator_unit': numerator,
        'factor_unit': _format_factor_unit(numerator, ref_qty, ref_unit),
        'gwp100_name': row['gwp100_name'] if row else None,
        'gwp500_name': row['gwp500_name'] if row else None,
        'source': origin,
        'source_row': row['source_row'] if row else None,
        'missing': {key: missing_reason for key in ('gwp100', 'gwp500') if (not row or row[key] is None)},
    }


def _validate_score_entries(connection, entries: list[dict], *, match_type: str,
                            target_product: str, fallback_material: str | None = None) -> list[dict]:
    if not isinstance(entries, list):
        raise ValueError('PROMPT_SCORE 评分输出必须是 JSON 列表。')
    validated = []
    seen = set()
    for item in entries:
        if not isinstance(item, dict):
            raise ValueError('PROMPT_SCORE 列表项必须是 JSON 对象。')
        if any(bad in item for bad in ('gwp100', 'gwp500', 'factors')):
            raise ValueError('评分结果不允许注入因子数值字段，因子由脚本独立从数据库回填。')
        assessment = item.get('final_assessment')
        if not isinstance(assessment, dict):
            raise ValueError('每条评分记录必须包含 final_assessment 对象。')
        if any(bad in assessment for bad in ('gwp100', 'gwp500', 'factors')):
            raise ValueError('final_assessment 不允许注入因子数值字段。')
        row = _resolve_process_row(
            connection,
            process_id=item.get('process_id'),
            process_name=item.get('process_name'),
            geography=item.get('geography'),
        )
        if row['process_id'] in seen:
            continue
        seen.add(row['process_id'])

        scores = {}
        for key, field in (('technology', 'technology_score'),
                           ('geography', 'geography_score'),
                           ('time', 'time_score')):
            val = assessment.get(field)
            if type(val) is not int or not 0 <= val <= SCORE_LIMITS[key]:
                raise ValueError(f'{field} 必须是 0 到 {SCORE_LIMITS[key]} 之间的整数。')
            scores[key] = val
        if row['year'] is None and scores['time'] != 0:
            raise ValueError('来源年份未知时 time_score 必须为 0。')
        summary = str(assessment.get('reasoning_summary') or '').strip()
        if not summary:
            raise ValueError('final_assessment.reasoning_summary 不能为空。')

        total = scores['technology'] + scores['geography'] + scores['time']
        level, grade = _level_and_grade(total)
        factors = _load_factors(connection, row['process_id'])
        record = {
            'process_id': row['process_id'],
            'native_process_id': row['native_process_id'],
            'native_product_id': row['native_product_id'],
            'name': row['name'],
            'region': row['region'] or '',
            'technology': row['technology'] or '',
            'year': row['year'],
            'system_model': row['system_model'],
            'version': row['version'],
            'source_url': row['source_url'],
            'process_type': row['process_type'],
            'product': {
                'product_id': row['product_id'],
                'name': row['product_name'],
                'name_zh': row['product_name_zh'],
            },
            'match_type': match_type,
            'description': row['description'] or '',
            'scores': scores,
            'score': total,
            'grade': grade,
            'recommendation_level': level,
            'reason': summary,
            'rating_source': 'prompt_score',
            'factors': factors,
            'missing_context': [f for f in ('region', 'technology', 'year') if not row[f]],
        }
        if match_type == 'upstream_proxy':
            record['proxy_difference'] = {
                'target_product': target_product,
                'proxy_material': fallback_material,
                'proxy_product': row['product_name'],
                'proxy_unit': factors['reference_unit'],
                'basis': '上游替代料代理过程使用其自身参考产品与系统边界',
            }
        validated.append(record)
    return validated


def finalize_recommendation(connection, *, query: dict, direct_scores: list[dict],
                            fallback_scores: list[dict] | None = None,
                            fallback_material: str | None = None,
                            fallback_material_cn: str | None = None,
                            fallback_reason: str | None = None,
                            upstream_unresolved_reason: str | None = None,
                            retrieval_mode: str = 'keyword') -> dict:
    """Validate PROMPT_SCORE results, merge direct + fallback, attach GWP100/GWP500, and route."""
    metadata = dict(connection.execute('SELECT key, value FROM metadata'))
    target_product = query.get('product_name_en') or query.get('product') or ''
    if not target_product:
        raise ValueError('query 必须包含目标产品名（product_name_en 或 product）。')

    direct_records = _validate_score_entries(connection, direct_scores, match_type='direct',
                                             target_product=target_product)
    direct_best = max((r['score'] for r in direct_records), default=None)

    fallback_records = []
    if direct_best is not None and direct_best >= LOW_SCORE_THRESHOLD:
        if fallback_scores is not None:
            raise ValueError('直接匹配最高分已达到 65 分，无需执行上游回溯。')
        upstream = {'status': 'not_needed', 'material': None, 'material_cn': None, 'reason': None}
    elif fallback_scores is not None:
        if not fallback_material or not fallback_reason:
            raise ValueError('回退轮次需提供 fallback_material 和 fallback_reason。')
        fallback_records = _validate_score_entries(
            connection, fallback_scores, match_type='upstream_proxy',
            target_product=target_product, fallback_material=fallback_material,
        )
        upstream = {'status': 'attempted', 'material': fallback_material,
                    'material_cn': fallback_material_cn, 'reason': fallback_reason}
    elif upstream_unresolved_reason:
        upstream = {'status': 'unresolved', 'material': None, 'material_cn': None,
                    'reason': upstream_unresolved_reason}
    else:
        upstream = {'status': 'needed', 'material': None, 'material_cn': None,
                    'reason': '直接匹配最高分低于 65 或无直接候选，应先执行节点 05 上游替代料推断'}

    # Merge direct + fallback (keep higher score per process_id; break ties in favor of direct & original rank)
    merged: dict[str, tuple[int, dict]] = {}
    for order_idx, rec in enumerate((*direct_records, *fallback_records)):
        pid = rec['process_id']
        prev = merged.get(pid)
        if prev is None or (rec['score'], rec['match_type'] == 'direct') > (prev[1]['score'], prev[1]['match_type'] == 'direct'):
            merged[pid] = (order_idx, rec)

    ordered = [
        rec for _, rec in sorted(
            ((idx, r) for idx, r in merged.values() if r['score'] >= 40),
            key=lambda item: (-item[1]['score'], item[1]['match_type'] != 'direct',
                              not item[1]['factors']['source'], item[0]),
        )[:3]
    ]

    best_final = ordered[0]['score'] if ordered else None
    if best_final is not None and best_final >= LOW_SCORE_THRESHOLD:
        web_search = {'status': 'not_needed', 'should_prompt': False, 'threshold': LOW_SCORE_THRESHOLD,
                      'best_final_score': best_final, 'prompt': None}
    elif upstream['status'] == 'needed':
        web_search = {'status': 'pending_upstream', 'should_prompt': False, 'threshold': LOW_SCORE_THRESHOLD,
                      'best_final_score': best_final, 'prompt': None}
    else:
        web_search = {'status': 'prompt_user', 'should_prompt': True, 'threshold': LOW_SCORE_THRESHOLD,
                      'best_final_score': best_final, 'prompt': WEB_SEARCH_PROMPT}

    return {
        'stage': 'background_recommendation',
        'pipeline_version': PIPELINE_VERSION,
        'query': query,
        'dataset_version': metadata['dataset_version'],
        'dataset_fingerprint': metadata['dataset_fingerprint'],
        'retrieval_mode': retrieval_mode,
        'direct_best_score': direct_best,
        'needs_fallback': upstream['status'] == 'needed',
        'upstream': upstream,
        'web_search': web_search,
        'recommendations': ordered,
        'message': '' if ordered else '无合适背景数据',
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description='解耦版五节点 LCA 背景推荐确定性数据桥接脚本。')
    commands = parser.add_subparsers(dest='command', required=True)

    rec = commands.add_parser('recall-products', help='LCA词典标准化 + 双语混合产品召回（Top 20）')
    rec.add_argument('--database', type=Path, default=ASSETS / 'background.sqlite')
    rec.add_argument('--vectors', type=Path)
    rec.add_argument('--product-en', default='')
    rec.add_argument('--product-cn', default='')
    rec.add_argument('--embedding', choices=('keyword', 'jina'), default='keyword')
    rec.add_argument('--limit', type=int, default=20)
    rec.add_argument('--output', type=Path)

    lst = commands.add_parser('list-processes', help='按 02-filter-flow 选定产品展开轻量过程列表（上限 500）')
    lst.add_argument('--database', type=Path, default=ASSETS / 'background.sqlite')
    lst.add_argument('--product-name', action='append', default=[])
    lst.add_argument('--flow-filter-json', type=Path)
    lst.add_argument('--system-model')
    lst.add_argument('--limit', type=int, default=500)
    lst.add_argument('--output', type=Path)

    det = commands.add_parser('fetch-details', help='按 03-filter-process 选定过程回填完整描述与工艺（不含因子值）')
    det.add_argument('--database', type=Path, default=ASSETS / 'background.sqlite')
    det.add_argument('--process-filter-json', type=Path)
    det.add_argument('--pick', action='append', default=[], help='免落盘传参，格式: "process_name|geography"')
    det.add_argument('--process-id', action='append', default=[])
    det.add_argument('--output', type=Path)

    fin = commands.add_parser('finalize', help='校验 04-score 打分、合并回退轮、回填真实 GWP100/GWP500 并路由')
    fin.add_argument('--database', type=Path, default=ASSETS / 'background.sqlite')
    fin.add_argument('--query-json', type=Path)
    fin.add_argument('--product-en')
    fin.add_argument('--product-cn')
    fin.add_argument('--industry')
    fin.add_argument('--geography')
    fin.add_argument('--flow-id')
    fin.add_argument('--retrieval-mode', default='keyword')
    fin.add_argument('--direct-scores', type=Path)
    fin.add_argument('--direct-scores-json', help='免落盘直接传入 04-score JSON 数组')
    fin.add_argument('--fallback-scores', type=Path)
    fin.add_argument('--fallback-scores-json', help='免落盘直接传入回退轮 04-score JSON 数组')
    fin.add_argument('--fallback-material')
    fin.add_argument('--fallback-material-cn')
    fin.add_argument('--fallback-reason')
    fin.add_argument('--upstream-unresolved-reason')
    fin.add_argument('--output', type=Path)

    args = parser.parse_args(argv)
    try:
        with closing(open_database(args.database)) as connection:
            if args.command == 'recall-products':
                vector_path = args.vectors or args.database.with_name('product_vectors.npz')
                result = recall_products(
                    connection, product_en=args.product_en, product_cn=args.product_cn,
                    embedding_mode=args.embedding, vector_path=vector_path,
                    use_local_settings=True, limit=args.limit,
                )
            elif args.command == 'list-processes':
                names = list(args.product_name)
                if args.flow_filter_json:
                    raw = _read_json(args.flow_filter_json)
                    if not isinstance(raw, list):
                        raise ValueError('flow-filter-json 必须是 JSON 列表。')
                    for item in raw:
                        if isinstance(item, str) and item.strip():
                            names.append(item.strip())
                        elif isinstance(item, dict) and str(item.get('reference_product') or '').strip():
                            names.append(str(item['reference_product']).strip())
                result = list_processes(connection, names, system_model=args.system_model, limit=args.limit)
            elif args.command == 'fetch-details':
                selections = list(_read_json(args.process_filter_json)) if args.process_filter_json else []
                for spec in args.pick:
                    name_part, sep, geo_part = spec.rpartition('|')
                    if not sep:
                        selections.append({'process_name': spec.strip(), 'geography': ''})
                    else:
                        selections.append({'process_name': name_part.strip(), 'geography': geo_part.strip()})
                result = fetch_details(connection, selections=selections, process_ids=args.process_id)
            else:
                query = _read_json(args.query_json) if args.query_json else {}
                for key in ('product_en', 'product_cn', 'industry', 'geography', 'flow_id'):
                    val = getattr(args, key)
                    if val is not None:
                        target_key = {'product_en': 'product_name_en', 'product_cn': 'product_name_cn'}.get(key, key)
                        query[target_key] = val
                if args.direct_scores_json is not None:
                    direct_scores = json.loads(args.direct_scores_json)
                elif args.direct_scores is not None:
                    direct_scores = _read_json(args.direct_scores)
                else:
                    raise ValueError('finalize 需提供 --direct-scores 或 --direct-scores-json。')
                if args.fallback_scores_json is not None:
                    fallback_scores = json.loads(args.fallback_scores_json)
                elif args.fallback_scores is not None:
                    fallback_scores = _read_json(args.fallback_scores)
                else:
                    fallback_scores = None
                result = finalize_recommendation(
                    connection, query=query, direct_scores=direct_scores,
                    fallback_scores=fallback_scores, fallback_material=args.fallback_material,
                    fallback_material_cn=args.fallback_material_cn, fallback_reason=args.fallback_reason,
                    upstream_unresolved_reason=args.upstream_unresolved_reason,
                    retrieval_mode=args.retrieval_mode,
                )
        if args.output:
            _write_json(args.output, result)
            print(json.dumps({'output': str(args.output.resolve()), 'stage': result['stage']}, ensure_ascii=False))
        else:
            print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    except (OSError, RuntimeError, ValueError) as error:
        parser.error(str(error))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
