"""Search OpenAlex, Crossref and host-verified public Chinese article records."""

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from html import unescape
import json
import re
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request

import openalex
from literature_files import AcquisitionError, _normal_title, http_open as urlopen
from literature_pages import read_page


CHINESE_SOURCES = ('cnki', 'wanfang', 'opaj', 'journal')
CHINESE = re.compile(r'[\u3400-\u9fff]')
NOISE_TYPES = frozenset({'journal-issue', 'journal-volume', 'component', 'peer-review', 'paratext'})


class CrossrefError(Exception):
    def __init__(self, reason, status=None):
        super().__init__(reason)
        self.status = status


def crossref(query, *, kind, limit, from_year=None, to_year=None):
    endpoint = 'https://api.crossref.org/works'
    if kind == 'doi':
        url = endpoint + '/' + quote(query, safe='/')
    else:
        dates = [f'{name}-pub-date:{year}-{day}' for name, year, day in (
            ('from', from_year, '01-01'), ('until', to_year, '12-31')) if year is not None]
        params = {'query.bibliographic': query, 'rows': limit}
        if dates:
            params['filter'] = ','.join(dates)
        url = endpoint + '?' + urlencode(params)
    try:
        request = Request(url, headers={'Accept': 'application/json', 'User-Agent': 'lci-factor-skill/1.0'})
        with urlopen(request, timeout=15) as response:
            data = json.loads(response.read(openalex.MAX_RESPONSE_BYTES + 1))['message']
        items = [data] if kind == 'doi' else data['items']
        rows = []
        for item in items:
            doi = openalex.normalize_doi(item['DOI'])
            if kind == 'doi' and doi != query:
                raise ValueError('DOI mismatch')
            title = next(iter(item.get('title') or []), None)
            abstract = re.sub(r'<[^>]+>', ' ', item.get('abstract') or '')
            abstract = ' '.join(unescape(abstract).split())
            published = item.get('published') or item.get('issued') or {}
            dates = published.get('date-parts') or [[]]
            rows.append(dict(
                doi=doi, title=title, year=next(iter(dates[0]), None),
                journal=next(iter(item.get('container-title') or []), None),
                type=item.get('type'), language=item.get('language'),
                authors=[' '.join(filter(None, (author.get('given'), author.get('family'))))
                         or author.get('name') for author in (item.get('author') or [])],
                abstract=abstract, metadata_source='crossref', metadata_status='found',
                landing_url=((item.get('resource') or {}).get('primary') or {}).get('URL') or item.get('URL')
                or openalex._doi_url(doi),
                is_elsevier='elsevier' in (item.get('publisher') or '').casefold(),
                queries=[] if kind == 'doi' else [query],
            ))
        return rows
    except HTTPError as error:
        error.close()
        raise CrossrefError(f'crossref_http_{error.code}', error.code) from None
    except OSError:
        raise CrossrefError('crossref_network_error') from None
    except (ValueError, KeyError, TypeError, AttributeError, IndexError):
        raise CrossrefError('crossref_invalid_response') from None


def language_of(document):
    title = document.get('title') or ''
    zh_chars = len(CHINESE.findall(title))
    latin_chars = len(re.findall(r'[a-zA-Z]', title))
    if zh_chars >= 2 and zh_chars * 3 >= (zh_chars + latin_chars):
        return 'zh'
    value = str(document.get('language') or '').lower().split('-')[0]
    if value in ('zh', 'chi', 'zho', 'cn'):
        return 'zh'
    if value in ('en', 'eng'):
        return 'en'
    if value:
        return value
    return 'zh' if zh_chars else 'en' if latin_chars else None


def _identities(document):
    keys = []
    if document.get('openalex_id'):
        keys.append(('openalex', document['openalex_id']))
    for link in document.get('article_urls') or [document.get('landing_url')]:
        if isinstance(link, str) and link.startswith(('http://', 'https://')):
            keys.append(('url', link.split('#', 1)[0].rstrip('/')))
    title, authors = document.get('title'), document.get('authors') or []
    if title and authors and authors[0] and document.get('year'):
        keys.append(('bibliography', _normal_title(title), _normal_title(authors[0]), document['year']))
    return keys


def _merge(rows):
    known = defaultdict(set)
    for row in rows:
        if row.get('doi'):
            for key in _identities(row):
                known[key].add(row['doi'])
    groups = defaultdict(list)
    for index, row in enumerate(rows):
        keys = _identities(row)
        possible = set().union(*(known[key] for key in keys))
        doi = row.get('doi') or (next(iter(possible)) if len(possible) == 1 else None)
        identity = ('doi', doi) if doi else (keys[-1] if keys else ('record', index))
        groups[identity].append(row)

    merged = []
    for identity, group in groups.items():
        doc = dict(group[0])
        doc['doi'] = identity[1] if identity[0] == 'doi' else None
        for key in ('title', 'year', 'journal', 'authors', 'type', 'language', 'landing_url',
                    'openalex_id', 'open_access', 'is_open_access'):
            options = [row[key] for row in group if row.get(key) is not None and row[key] != '' and row[key] != []]
            if options:
                doc[key] = options[0]
        doc['language'] = language_of(doc)
        doc['metadata_sources'] = list(dict.fromkeys(row['metadata_source'] for row in group))
        found = next((row for row in group if row.get('metadata_status') == 'found'), None)
        if found:
            doc.update(metadata_status='found', metadata_reason=None, metadata_source=found['metadata_source'])
        abstracts = dict.fromkeys((row.get('abstract_source') or row['metadata_source'], row['abstract'],
                                  row.get('abstract_status') or 'available')
                                 for row in group if row.get('abstract'))
        doc['abstracts'] = [dict(source=source, text=body, status=status)
                            for source, body, status in abstracts]
        best = max(doc['abstracts'], key=lambda item: (item['status'] == 'available', len(item['text'])),
                   default=None)
        doc.update(abstract=best['text'] if best else '', abstract_source=best['source'] if best else None,
                   abstract_status=best['status'] if best else 'missing')
        for key in ('queries', 'open_landing_urls', 'article_urls'):
            values = [value for row in group for value in (row.get(key) or [])]
            if key == 'article_urls':
                values.extend(row['landing_url'] for row in group if row.get('landing_url'))
            doc[key] = list(dict.fromkeys(values))
        locations = {}
        for row in group:
            for location in row.get('open_pdf_locations', []):
                locations.setdefault(location['url'], location)
        doc['open_pdf_locations'] = list(locations.values())
        doc['is_elsevier'] = any(row.get('is_elsevier') for row in group)
        doc['relevance_tags'] = openalex._relevance(doc.get('title') or '', doc['abstract'], doc.get('type'))
        ranks = [row['_rank_in_query'] for row in group if isinstance(row.get('_rank_in_query'), int)]
        if ranks:
            doc['_rank_in_query'] = min(ranks)
        merged.append(doc)
    return merged


def _provider_log(provider, kind, query, count, status='ok', reason=None):
    return dict(provider=provider, kind=kind, query=query, count=count, status=status, reason=reason)


def _web_rows(path):
    if not path:
        return [], []
    payload = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(payload, list):
        raise ValueError('--web-results 必须是公开网页渠道结果的 JSON 数组。')
    rows, logs = [], []
    for entry in payload:
        provider, query = entry['provider'], entry['query']
        status = entry.get('status', 'ok')
        if provider not in CHINESE_SOURCES or status not in ('ok', 'partial', 'failed', 'unavailable'):
            raise ValueError('中文网页渠道或状态无效。')
        count = 0
        for item in entry.get('records', []):
            link = item.get('landing_url') or ''
            if not item.get('title') or urlsplit(link).scheme not in ('https', 'http'):
                continue
            data = {key: item[key] for key in ('title', 'authors', 'year', 'journal', 'language', 'type',
                    'abstract', 'abstract_status', 'landing_url') if key in item}
            doi = openalex.normalize_doi(item['doi']) if item.get('doi') else None
            data.update(doi=doi, metadata_source=provider, metadata_status='found', queries=[query],
                        abstract_source=link if data.get('abstract') else None)
            rows.append(data)
            count += 1
        logs.append(_provider_log(provider, 'search', query, count, status, entry.get('reason')))
    return rows, logs


def search(*, queries, titles, dois, urls, limit, from_year=None, to_year=None, language=None,
           web_results=None, api_key=None, purpose='general'):
    dates = ','.join(f'{name}_publication_date:{year:04d}-{day}' for name, year, day in (
        ('from', from_year, '01-01'), ('to', to_year, '12-31')) if year is not None)
    if language:
        dates = ','.join(filter(None, (dates, f'language:{language}')))
    explicit, url_rows, logs = list(dict.fromkeys(dois)), [], []
    for url in dict.fromkeys(urls):
        try:
            page = read_page(url)
            doi = page.get('doi')
            if doi and doi not in explicit:
                explicit.append(doi)
            abstract = page.get('abstract') or page.get('abstract_snippet') or ''
            found = bool(page.get('title') or doi)
            url_rows.append(dict(
                title=page.get('title'), doi=doi, authors=page.get('authors', []),
                year=page.get('year'), journal=page.get('journal'), language=page.get('language'),
                landing_url=page['url'], article_urls=[url, page['url']], metadata_source='article_page',
                metadata_status='found' if found else 'unverified_url', abstract=abstract,
                abstract_source=page['url'] if abstract else None,
                abstract_status='available' if page.get('abstract') else 'snippet',
                direct_article_url=bool(page['direct']),
            ))
            logs.append(_provider_log('article_page', 'url', url, int(found), 'ok' if found else 'unverified_url'))
        except AcquisitionError as error:
            url_rows.append(dict(landing_url=url, metadata_source='article_page',
                                 metadata_status='failed', metadata_reason=error.reason))
            logs.append(_provider_log('article_page', 'url', url, 0, error.status, error.reason))

    terms = list(dict.fromkeys([*(('title', value) for value in titles),
                                *(('search', value) for value in queries)]))

    def api_rows(provider):
        rows, notes = [], []
        inputs = [('doi', doi) for doi in explicit] + terms
        for kind, query in inputs:
            if provider == 'openalex':
                if kind == 'doi':
                    item = openalex._lookup_doi(query, api_key)
                    status = item['metadata_status']
                    rows.append(item)
                    notes.append(_provider_log(provider, kind, query, int(status == 'found'),
                                               'ok' if status == 'found' else status, item['metadata_reason']))
                    continue
                records, reason = openalex._search(f'"{query}"' if kind == 'title' else query, limit, dates, api_key)
                status = ('partial' if records else 'failed') if reason else 'ok'
            else:
                try:
                    records = crossref(query, kind=kind, limit=limit, from_year=from_year, to_year=to_year)
                    status, reason = 'ok', None
                except CrossrefError as error:
                    records, reason = [], str(error)
                    status = 'not_found' if error.status == 404 and kind == 'doi' else 'failed'
            for rank, record in enumerate(records):
                if kind == 'title':
                    record['queries'] = [query]
                record['_rank_in_query'] = rank
            rows.extend(records)
            notes.append(_provider_log(provider, kind, query, len(records), status, reason))
        return rows, notes

    with ThreadPoolExecutor(max_workers=2) as pool:
        primary = pool.submit(api_rows, 'openalex')
        secondary = pool.submit(api_rows, 'crossref')
        oa_rows, oa_logs = primary.result()
        cr_rows, cr_logs = secondary.result()

    # Fallback to doi.org landing page for DOIs absent from OpenAlex/Crossref (e.g. ChinaDOI).
    found_dois = {row.get('doi') for row in (*url_rows, *oa_rows, *cr_rows)
                  if row.get('doi') and row.get('metadata_status') == 'found'}
    doi_page_rows, doi_page_logs = [], []
    for doi in explicit:
        if doi in found_dois:
            continue
        doi_link = openalex._doi_url(doi)
        try:
            page = read_page(doi_link)
            abstract = page.get('abstract') or page.get('abstract_snippet') or ''
            if page.get('title'):
                doi_page_rows.append(dict(
                    title=page.get('title'), doi=doi, authors=page.get('authors', []),
                    year=page.get('year'), journal=page.get('journal'), language=page.get('language'),
                    landing_url=page['url'], article_urls=[doi_link, page['url']],
                    metadata_source='doi_landing', metadata_status='found', abstract=abstract,
                    abstract_source=page['url'] if abstract else None,
                    abstract_status='available' if page.get('abstract') else ('snippet' if abstract else 'missing'),
                    direct_article_url=bool(page.get('direct')),
                ))
                doi_page_logs.append(_provider_log('doi_landing', 'doi', doi, 1, 'ok'))
            else:
                doi_page_logs.append(_provider_log('doi_landing', 'doi', doi, 0, 'not_found', 'doi_page_missing_title'))
        except AcquisitionError as error:
            doi_page_logs.append(_provider_log('doi_landing', 'doi', doi, 0, error.status, error.reason))

    web_rows, web_logs = _web_rows(web_results)
    needs_chinese_web = (language == 'zh' or bool(web_logs)
                         or (language is None and any(CHINESE.search(q) for _, q in terms)))
    if terms and needs_chinese_web:
        for provider in CHINESE_SOURCES:
            if not any(entry['provider'] == provider for entry in web_logs):
                web_logs.append(_provider_log(provider, 'search', None, 0, 'unavailable',
                                              'host_public_web_results_missing'))
    logs.extend([*oa_logs, *cr_logs, *doi_page_logs, *web_logs])
    documents = _merge([*url_rows, *oa_rows, *cr_rows, *doi_page_rows, *web_rows])

    def is_explicit(doc):
        return doc.get('doi') in explicit or doc.get('metadata_source') == 'article_page'

    fixed, candidates = [], []
    for doc in documents:
        if is_explicit(doc):
            fixed.append(doc)
            continue
        if not doc.get('title') or doc.get('type') in NOISE_TYPES:
            continue
        if language and language != doc['language']:
            continue
        year = doc.get('year')
        if (from_year or to_year) and (not isinstance(year, int) or
                from_year and year < from_year or to_year and year > to_year):
            continue
        candidates.append(doc)
    exact_titles = {_normal_title(title) for title in titles}
    exact = [doc for doc in candidates if _normal_title(doc['title']) in exact_titles]
    remaining = [doc for doc in candidates if _normal_title(doc['title']) not in exact_titles]
    if purpose == 'lci':
        remaining = [doc for _, doc in sorted(
            enumerate(remaining),
            key=lambda pair: (
                1.0 / (1.0 + 0.25 * pair[1].get('_rank_in_query', pair[0]))
                + 0.45 * ('lci_data' in pair[1]['relevance_tags'])
                + 0.15 * ('possible_supplement' in pair[1]['relevance_tags'])
                - 0.8 * ('review' in pair[1]['relevance_tags'])
                - 0.15 * ('impact_only' in pair[1]['relevance_tags'])
            ),
            reverse=True,
        )]
    elif purpose == 'gwp':
        remaining = [doc for _, doc in sorted(
            enumerate(remaining),
            key=lambda pair: (
                1.0 / (1.0 + 0.25 * pair[1].get('_rank_in_query', pair[0]))
                + 0.35 * ('impact_only' in pair[1]['relevance_tags'])
                - 0.8 * ('review' in pair[1]['relevance_tags'])
            ),
            reverse=True,
        )]
    else:
        remaining = [doc for _, doc in sorted(
            enumerate(remaining),
            key=lambda pair: (pair[1].get('_rank_in_query', pair[0]), pair[0]),
        )]

    for doc in documents:
        doc.pop('_rank_in_query', None)

    # Preserve exact-title hits for identity review and leave room for unique supplemental hits.
    budget = max(0, limit - len(exact))
    if not budget:
        return fixed + exact, logs
    chinese_web_docs = [doc for doc in remaining
                        if any(source in CHINESE_SOURCES for source in doc['metadata_sources'])]
    if language == 'zh' and chinese_web_docs:
        chosen = chinese_web_docs[:budget]
        for provider in ('openalex', 'crossref'):
            if len(chosen) >= budget:
                break
            if any(provider in doc['metadata_sources'] for doc in (*fixed, *exact, *chosen)):
                continue
            item = next((doc for doc in remaining if provider in doc['metadata_sources'] and doc not in chosen), None)
            if item:
                chosen.append(item)
        chosen.extend([doc for doc in remaining if doc not in chosen][:budget - len(chosen)])
        return fixed + exact + chosen, logs
    primary = [doc for doc in remaining if 'openalex' in doc['metadata_sources']]
    if language is None and any(doc['language'] == 'en' for doc in primary) and any(doc['language'] == 'zh' for doc in primary):
        en_primary = [doc for doc in primary if doc['language'] == 'en']
        zh_primary = [doc for doc in primary if doc['language'] != 'en']
        interleaved = []
        for idx in range(max(len(en_primary), len(zh_primary))):
            if idx < len(en_primary):
                interleaved.append(en_primary[idx])
            if idx < len(zh_primary):
                interleaved.append(zh_primary[idx])
        primary = interleaved
    chosen = primary[:(budget + 1) // 2]
    for provider in ('crossref', *CHINESE_SOURCES):
        if len(chosen) >= budget:
            break
        if any(provider in doc['metadata_sources'] for doc in (*fixed, *exact, *chosen)):
            continue
        item = next((doc for doc in remaining if provider in doc['metadata_sources'] and doc not in chosen), None)
        if item:
            chosen.append(item)
    chosen.extend([doc for doc in remaining if doc not in chosen][:budget - len(chosen)])
    return fixed + exact + chosen, logs
