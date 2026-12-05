"""Recall local background processes and attach verified cumulative LCIA scores."""

import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import unicodedata
from uuid import uuid4

from background_store import open_database, tokenize
from background_vectors import VectorUnavailable, load_settings, rank_products


ASSETS = Path(__file__).resolve().parents[1] / 'assets'
SCORE_LIMITS = {'technology': 60, 'geography': 30, 'time': 10}
LOW_SCORE_THRESHOLD = 65
WEB_SEARCH_PROMPT = '库里没找到合适的背景过程，要我去网上找找有没有可用的排放因子吗？'
REGION_ALIASES = {
    '中国': 'cn', 'china': 'cn', 'prc': 'cn', '德国': 'de', 'germany': 'de',
    '瑞士': 'ch', 'switzerland': 'ch', '巴西': 'br', 'brazil': 'br',
    '美国': 'us', 'usa': 'us', 'united states': 'us', '法国': 'fr', 'france': 'fr',
    '英国': 'gb', 'uk': 'gb', 'united kingdom': 'gb', '澳大利亚': 'au', 'australia': 'au',
    '日本': 'jp', 'japan': 'jp', '加拿大': 'ca', 'canada': 'ca', '印度': 'in', 'india': 'in',
    '欧洲': 'rer', 'europe': 'rer', '全球': 'glo', 'global': 'glo', 'rest of world': 'row',
}
EUROPE = {'at', 'be', 'bg', 'ch', 'cz', 'de', 'dk', 'es', 'fi', 'fr', 'gb', 'gr',
          'hr', 'hu', 'ie', 'it', 'lt', 'lu', 'nl', 'no', 'pl', 'pt', 'ro', 'se', 'sk', 'si'}
UNIT_ALIASES = {'kilogram': 'kg', 'kilograms': 'kg', '千克': 'kg', '公斤': 'kg',
                'kilowatt hour': 'kwh', 'kilowatt hours': 'kwh', '千瓦时': 'kwh',
                'metric ton': 't', 'tonne': 't', '吨': 't',
                'tkm': 'metric ton*km', 't·km': 'metric ton*km', 'ton*km': 'metric ton*km',
                'tonne*km': 'metric ton*km', 'pkm': 'person*km'}


def normalized(value):
    return ' '.join(re.findall(r'[^\W_]+', unicodedata.normalize('NFKC', value or '').casefold()))


def request_key(query):
    return hashlib.sha256(json.dumps(query, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _model(value):
    normalized_model = normalized(value)
    if normalized_model in {'cut off', 'cutoff', 'cut off by classification',
                            'allocation cut off by classification'}:
        return 'cutoff'
    if 'apos' in normalized_model or normalized_model == 'allocation at the point of substitution':
        return 'apos'
    if 'consequential' in normalized_model:
        return 'consequential'
    return normalized_model


def _unit(value):
    key = unicodedata.normalize('NFKC', value or '').strip().casefold()
    return UNIT_ALIASES.get(key, key)


def _product_catalog(connection):
    return {record['product_id']: dict(record) for record in connection.execute('SELECT * FROM products')}


def _same_product_label(key, label):
    alias = normalized(label)
    if key == alias:
        return True
    parts = alias.split()
    if len(parts) == 2 and all(re.fullmatch(r'[\u3400-\u9fff]+', part) for part in parts):
        return key.replace(' ', '') in (''.join(parts), ''.join(reversed(parts)))
    return False


def _keyword_products(connection, name, products, limit):
    key = normalized(name)
    exact = {}
    for product_id, record in products.items():
        aliases = json.loads(record['aliases'] or '[]')
        found = next((label for label in (record['name'], record['name_zh'], *aliases)
                      if label and _same_product_label(key, label)), None)
        if found:
            exact[product_id] = found
    tokens = list(dict.fromkeys(tokenize(name).split()))[:32]
    if exact or not tokens:
        return list(exact)[:limit], exact
    query = ' AND '.join('"' + value.replace('"', '""') + '"' for value in tokens)
    approximate = [row[0] for row in connection.execute(
        'SELECT product_id FROM product_search WHERE product_search MATCH ? ORDER BY bm25(product_search), product_id LIMIT ?',
        (query, limit),
    )]
    return list(dict.fromkeys([*exact, *approximate]))[:limit], exact


def _recall(connection, name, products, fingerprint, *, embedding_mode, vector_path, api_key,
            use_local_settings, limit):
    keywords, exact = _keyword_products(connection, name, products, limit)
    via = {'requested': embedding_mode, 'actual': 'keyword', 'reason': None}
    vectors = []
    if embedding_mode in ('jina', 'auto'):
        try:
            settings = {}
            resolved_key = api_key
            if use_local_settings:
                resolved_key, config = load_settings()
                settings['options'] = config
            if embedding_mode == 'auto' and not (resolved_key or '').strip():
                resolved_key = None
            else:
                if vector_path is None:
                    raise VectorUnavailable('index_missing')
                vectors = rank_products(name, vector_path, dataset_fingerprint=fingerprint,
                                        product_ids=set(products), api_key=resolved_key, limit=limit, **settings)
                via['actual'] = 'jina+keyword'
        except VectorUnavailable as error:
            via['reason'] = error.reason
    fused = {}
    for rank_list, weight in ((keywords, 0.3), (vectors, 0.7)):
        for index, product_id in enumerate(rank_list, start=1):
            if product_id in products and (not exact or product_id in exact):
                fused[product_id] = fused.get(product_id, 0) + weight / (60 + index)
    order = sorted(fused, key=lambda key: (key not in exact, -fused[key], key))[:limit]
    matches = {key: {'product_id': key, 'name': products[key]['name'], 'name_zh': products[key]['name_zh'],
                     'matched_alias': exact.get(key), 'channels': [channel for channel, ranked in
                                         (('keyword', keywords), ('jina', vectors)) if key in ranked]}
               for key in order}
    return matches, via


def _region(value):
    key = normalized(value)
    return REGION_ALIASES.get(key, key)


def _country_prefix(code):
    parts = code.split()
    return parts[0] if len(parts) >= 2 and len(parts[0]) == 2 else ''


def _geography(requested, available):
    target, source = _region(requested), _region(available)
    if not source:
        return 0, '来源地区未知'
    if not target:
        return 12, '需求地区未指定'
    if target == source:
        return 30, '地区一致'
    if _country_prefix(source) == target or _country_prefix(target) == source:
        return 20, '国家与子区域存在包含关系'
    if (target in EUROPE and source == 'rer') or (source in EUROPE and target == 'rer'):
        return 20, '国家与欧洲区域存在覆盖关系'
    if source in {'glo', 'row'} or target == 'glo':
        return 15, '全球或其他地区作为兜底基准，代表性需核对'
    return 0, '地区不同'


def _time(requested, available):
    if available is None or not (1901 <= available <= 2100):
        return 0, '来源年份未知'
    if requested is None:
        return 4, '需求年份未指定'
    delta = abs(requested - available)
    score = 10 if delta < 3 else 8 if delta < 6 else 5 if delta < 10 else 2 if delta < 15 else 0
    return score, f'年份相差 {delta} 年'


def _activity_part(name):
    return str(name or '').split('|', maxsplit=1)[0].strip()


def _scope(row):
    name = normalized(_activity_part(row['name']))
    if name.startswith(('market for ', 'market group for ', 'market activity for ')) or 'market' in normalized(row['process_type']):
        return 'market'
    if 'production' in name or 'production' in normalized(row['process_type']) or 'co generation' in name:
        return 'production'
    return 'unknown'


def _technology(query, row, product, proxy):
    target = normalized(query.get('technology'))
    source = normalized(' '.join(filter(None, (row['name'], row['technology']))))
    if proxy:
        return 20, '一次直接上游代理，参考产品与原目标有差异'
    if not product['matched_alias']:
        return 24, '仅有产品名候选，需要确认产品、规格和用途'
    if not target:
        return 55, '产品名称或同义词一致，需求工艺未指定'
    if target in source or set(target.split()) <= set(source.split()):
        return 60, '产品和指定工艺一致'
    return 22, '产品一致，来源工艺与目标工艺未能对齐'


def _eligible(row, query, proxy):
    reference_unit = row['factor_reference_unit'] or row['reference_unit']
    return (not query.get('system_model') or _model(row['system_model']) == _model(query['system_model'])) and (
        proxy or (not query.get('unit') or not reference_unit or _unit(query['unit']) == _unit(reference_unit))
        and (not query.get('scope') or _scope(row) == query['scope'])
    )


def _rank(candidates):
    return sorted(candidates, key=lambda row: (-row['score'], row['match_type'] != 'direct',
                                               not row['factors']['source'], row['process_id']))


def _factors(row):
    origin = row['factor_source']
    missing = 'indicator_not_reported_in_source_row' if origin else 'no_verified_cumulative_lcia_link'
    reference_unit = row['factor_reference_unit'] or row['reference_unit']
    return {'gwp100': row['gwp100'], 'gwp500': row['gwp500'],
            'reference_quantity': row['reference_quantity'], 'reference_unit': reference_unit,
            'numerator_unit': row['numerator_unit'], 'gwp100_name': row['gwp100_name'],
            'gwp500_name': row['gwp500_name'], 'source': origin, 'source_row': row['factor_source_row'],
            'missing': {key: missing for key in ('gwp100', 'gwp500') if row[key] is None}}


def _pool(connection, products, query, *, proxy, limit):
    if not products:
        return []
    marks = ','.join('?' for _ in products)
    rows = connection.execute(f'''SELECT p.*, f.gwp100, f.gwp500, f.reference_quantity, f.numerator_unit,
        f.reference_unit AS factor_reference_unit, f.gwp100_name, f.gwp500_name, f.source AS factor_source,
        f.source_row AS factor_source_row FROM processes p LEFT JOIN factors f ON p.process_id=f.process_id
        WHERE p.product_id IN ({marks})''', tuple(products))
    candidates = []
    for row in rows:
        if not _eligible(row, query, proxy):
            continue
        product = products[row['product_id']]
        technology, tr = _technology(query, row, product, proxy)
        geography, gr = _geography(query.get('region'), row['region'])
        time, yr = _time(query.get('year'), row['year'])
        factors = _factors(row)
        info = {key: row[key] for key in ('process_id', 'native_process_id', 'native_product_id', 'name',
                                         'region', 'technology', 'year', 'system_model', 'version',
                                         'source_url', 'process_type')}
        info.update(product=product, match_type='upstream_proxy' if proxy else 'direct',
                    process_scope=_scope(row), description=row['description'] or '',
                    scores=dict(technology=technology, geography=geography, time=time),
                    score=technology + geography + time, reason='；'.join((tr, gr, yr)),
                    rating_source='rules', factors=factors,
                    missing_context=[field for field in ('region', 'technology', 'year') if not row[field]]
                    + ([] if factors['reference_unit'] else ['reference_unit']))
        if proxy:
            info['proxy_difference'] = {'target_product': query['product'], 'target_unit': query.get('unit'),
                                        'target_scope': query.get('scope'), 'proxy_product': product['name'],
                                        'proxy_unit': factors['reference_unit'], 'proxy_scope': info['process_scope'],
                                        'basis': '上游过程使用其自身参考产品与系统边界'}
        candidates.append(info)
    return _rank(candidates)[:limit]


def _assess(pool, scores):
    if scores is None:
        return pool
    if not isinstance(scores, list):
        raise ValueError('评分记录应为列表。')
    options = {row['process_id']: row for row in pool}
    reviewed = []
    for score in scores:
        if not isinstance(score, dict) or set(score) != {'process_id', 'reason', *SCORE_LIMITS}:
            raise ValueError('评分字段限于 process_id、reason 和三个分项。')
        process_id = score['process_id']
        if not isinstance(process_id, str) or process_id not in options:
            raise ValueError('评分中的 process_id 重复或超出该次候选范围。')
        row = options.pop(process_id)
        values = {key: score[key] for key in SCORE_LIMITS}
        for key, value in values.items():
            if type(value) is not int or not 0 <= value <= SCORE_LIMITS[key]:
                raise ValueError(f'评分分项 {key} 超出允许范围。')
        if not row['year'] and values['time']:
            raise ValueError('来源年份未知时 time 应为 0。')
        if not isinstance(score['reason'], str) or not score['reason'].strip():
            raise ValueError('评分需要原始依据或限制理由。')
        reviewed.append(dict(row, scores=values, score=sum(values.values()), reason=score['reason'].strip(),
                             rating_source='host_review'))
    return _rank(reviewed)


def _reviewable(candidates):
    return [dict({key: value for key, value in row.items() if key != 'factors'},
                 reference_unit=row['factors']['reference_unit']) for row in candidates]


def recommend(connection, query, *, embedding_mode='keyword', vector_path=None, api_key=None,
              upstream_product=None, upstream_reason=None, assessment=None, include_candidates=False,
              product_limit=12, candidate_limit=40, use_local_settings=False):
    metadata = dict(connection.execute('SELECT key, value FROM metadata'))
    fingerprint = metadata['dataset_fingerprint']
    request = request_key(query)
    if assessment is not None:
        if (not isinstance(assessment, dict) or assessment.get('request_sha256') != request or
                assessment.get('dataset_fingerprint') != fingerprint or
                set(assessment) - {'request_sha256', 'dataset_fingerprint', 'direct', 'upstream'}):
            raise ValueError('评分草稿必须对应同一原始查询和数据版本。')
    assessment = assessment or {}
    if upstream_product and (not upstream_reason or normalized(upstream_product) == normalized(query['product'])):
        raise ValueError('上游代理需提供一个不同于原目标的原料及依据。')
    if assessment.get('upstream') is not None and not upstream_product:
        raise ValueError('上游评分需要提供代理原料和回溯依据。')

    catalog = _product_catalog(connection)
    options = dict(embedding_mode=embedding_mode, vector_path=vector_path, api_key=api_key,
                   use_local_settings=use_local_settings, limit=product_limit)
    direct_products, direct_retrieval = _recall(connection, query['product'], catalog, fingerprint, **options)
    direct_pool = _pool(connection, direct_products, query, proxy=False, limit=candidate_limit)
    reviewed_direct = _assess(direct_pool, assessment.get('direct'))
    highest = reviewed_direct[0]['score'] if reviewed_direct else None
    upstream_pool, reviewed_upstream, upstream_products = [], [], {}
    upstream = {'status': 'not_needed', 'product': None, 'reason': None}
    retrieval = dict(direct_retrieval, stages={'direct': direct_retrieval})
    if highest is None or highest < 65:
        upstream['status'] = 'needed' if not upstream_reason else 'unresolved'
        upstream['reason'] = upstream_reason or '直接最高分低于 65 或无直接候选'
        if upstream_product:
            upstream.update(status='attempted', product=upstream_product)
            upstream_products, mode = _recall(connection, upstream_product, catalog, fingerprint, **options)
            retrieval['stages']['upstream'] = mode
            if mode['actual'] != retrieval['actual']:
                retrieval['actual'] = 'mixed'
            retrieval['reason'] = retrieval['reason'] or mode['reason']
            upstream_pool = _pool(connection, upstream_products, query, proxy=True, limit=candidate_limit)
            reviewed_upstream = _assess(upstream_pool, assessment.get('upstream'))
    elif upstream_product:
        raise ValueError('直接最高分达到 65 分，当前查询无需执行上游回溯。')

    combined = {row['process_id']: row for row in reviewed_upstream}
    combined.update((row['process_id'], row) for row in reviewed_direct)
    ordered = [row for row in _rank(combined.values()) if row['score'] >= 40][:3]
    recommendations = [dict(row, grade='高' if row['score'] >= 80 else '中' if row['score'] >= 60 else '低')
                       for row in ordered]
    best_final_score = recommendations[0]['score'] if recommendations else None
    if best_final_score is not None and best_final_score >= LOW_SCORE_THRESHOLD:
        web_search = {'status': 'not_needed', 'should_prompt': False, 'threshold': LOW_SCORE_THRESHOLD,
                      'best_final_score': best_final_score, 'prompt': None}
    elif upstream['status'] == 'needed':
        web_search = {'status': 'pending_upstream', 'should_prompt': False, 'threshold': LOW_SCORE_THRESHOLD,
                      'best_final_score': best_final_score, 'prompt': None}
    else:
        web_search = {'status': 'prompt_user', 'should_prompt': True, 'threshold': LOW_SCORE_THRESHOLD,
                      'best_final_score': best_final_score, 'prompt': WEB_SEARCH_PROMPT}
    result = {'query': query, 'request_sha256': request, 'dataset_version': metadata['dataset_version'],
              'dataset_fingerprint': fingerprint, 'retrieval': retrieval, 'direct_best_score': highest,
              'upstream': upstream, 'web_search': web_search, 'recommendations': recommendations}
    if include_candidates:
        result['candidates'] = {'direct': _reviewable(direct_pool), 'upstream': _reviewable(upstream_pool)}
        result['recalled_products'] = {'direct': list(direct_products.values()),
                                      'upstream': list(upstream_products.values())}
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description='在本地查找背景过程、评分并回填累计 LCIA 因子。')
    parser.add_argument('--database', type=Path, default=ASSETS / 'background.sqlite')
    parser.add_argument('--product', required=True)
    for flag in ('technology', 'region', 'unit', 'system-model', 'description', 'flow-id'):
        parser.add_argument(f'--{flag}')
    parser.add_argument('--year', type=int)
    parser.add_argument('--scope', choices=('market', 'production'))
    parser.add_argument('--embedding', choices=('auto', 'keyword', 'jina'), default='auto')
    parser.add_argument('--vectors', type=Path)
    parser.add_argument('--upstream-product')
    parser.add_argument('--upstream-reason')
    parser.add_argument('--assessment', type=Path)
    parser.add_argument('--include-candidates', action='store_true')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args(argv)
    query = {key: value for key in ('product', 'technology', 'region', 'year', 'unit', 'system_model',
                                   'description', 'scope', 'flow_id') if (value := getattr(args, key)) is not None}
    if not normalized(args.product) or (args.year is not None and not 1901 <= args.year <= 2100):
        parser.error('请提供有效产品名称，年份范围为 1901 至 2100。')
    vector_path = args.vectors or args.database.with_name('product_vectors.npz')
    try:
        inputs = (args.database, vector_path, args.assessment)
        if args.output and any(path is not None and args.output.resolve() == path.resolve() for path in inputs):
            raise ValueError('输出路径须与数据库、向量索引和评分草稿使用不同文件。')
        assessment = json.loads(args.assessment.read_text(encoding='utf-8-sig')) if args.assessment else None
        with closing(open_database(args.database)) as connection:
            result = recommend(connection, query, embedding_mode=args.embedding,
                               vector_path=vector_path,
                               use_local_settings=True, include_candidates=args.include_candidates,
                               upstream_product=args.upstream_product, upstream_reason=args.upstream_reason,
                               assessment=assessment)
        text = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            stage = args.output.with_name(f'.{args.output.name}.{uuid4().hex}.tmp')
            try:
                stage.write_text(text + '\n', encoding='utf-8')
                stage.replace(args.output)
            finally:
                stage.unlink(missing_ok=True)
            print(json.dumps({'output': str(args.output.resolve()), 'count': len(result['recommendations'])},
                             ensure_ascii=False))
        else:
            print(text)
    except (OSError, RuntimeError, ValueError) as error:
        parser.error(str(error))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
