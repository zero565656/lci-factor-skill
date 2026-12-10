"""Independent search, abstract screening and document acquisition entry points."""

import argparse
from collections import defaultdict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from literature import (
    MAIN_STATUSES, PROJECT_DIR, collect_file, collect_main, digest, is_url,
    select_document, split_source, write_jsonl,
)
from literature_files import (
    AcquisitionError, _normal_title, elsevier_url, load_env_setting, safe_source_url,
)
from literature_pages import page_matches, read_page
from literature_search import CHINESE, search
import literature_screen
from openalex import _doi_url, normalize_doi


EMBEDDED_DOI = re.compile(r'(10\.\d{4,9}/[^\s?#<>"]+)')


def _extract_embedded_doi(link):
    path = unquote(urlsplit(link).path)
    match = EMBEDDED_DOI.search(path)
    if not match:
        return None
    candidate = re.sub(r'(?:/(?:pdf|full|abstract|epdf|meta))+$', '', match.group(1), flags=re.I)
    candidate = re.sub(r'\.(?:pdf|html?|xml)$', '', candidate, flags=re.I).rstrip('.,;)/')
    try:
        return normalize_doi(candidate)
    except ValueError:
        return None


def _lookup(args):
    queries = [' '.join([query, *args.process, *args.region]) for query in args.query]
    topics = args.topic or (args.process if not (queries or args.title or args.doi or args.url) else [])
    for topic in topics:
        qualifiers = args.process if args.topic else []
        scope = ' '.join([topic, *qualifiers, *args.region])
        cues = {
            'general': ('life cycle assessment', '生命周期评价'),
            'lci': ('life cycle inventory', '生命周期清单'),
            'gwp': ('carbon footprint global warming potential', '碳足迹 全球变暖潜势'),
        }
        topic_lang = 'zh' if CHINESE.search(topic) else 'en'
        target_langs = (args.language,) if args.language else (topic_lang,)
        queries.extend(f'{scope} {cue}' for language, cue in zip(('en', 'zh'), cues[args.purpose])
                       if language in target_langs)
    dois, urls = list(map(normalize_doi, args.doi)), []
    for link in args.url:
        try:
            dois.append(normalize_doi(link))
        except ValueError:
            if not is_url(link):
                raise ValueError('--url 需要文章的 HTTP(S) 链接。') from None
            embedded = _extract_embedded_doi(link)
            if embedded:
                dois.append(embedded)
            else:
                urls.append(link)
    if not (queries or args.title or dois or urls):
        raise ValueError('请提供关键词、产品/工艺、题名、DOI 或文章链接。')
    documents, logs = search(queries=queries, titles=args.title, dois=dois, urls=urls,
                             limit=args.limit, from_year=args.from_year, to_year=args.to_year,
                             language=args.language, web_results=args.web_results, purpose=args.purpose,
                             api_key=load_env_setting('OPENALEX_API_KEY'))
    for doc in documents:
        authors = doc.get('authors') or []
        identity = doc.get('doi') or doc.get('openalex_id') or [
            doc.get('title'), authors[0] if authors else None, doc.get('year'),
            safe_source_url(doc.get('landing_url') or ''),
        ]
        doc['document_id'] = 'doc-' + digest(identity)[:16]
    return documents, logs


def _new_run(root):
    now = datetime.now(timezone.utc)
    run_id = now.strftime('%Y%m%dT%H%M%SZ') + '-' + uuid4().hex[:10]
    folder = root.resolve() / run_id
    (folder / 'files').mkdir(parents=True)
    return folder, now


def _safe_document(document):
    for key in ('landing_url', 'abstract_source'):
        if is_url(document.get(key)):
            document[key] = safe_source_url(document[key])
    for key in ('open_landing_urls', 'article_urls'):
        document[key] = list(dict.fromkeys(safe_source_url(url) for url in document.get(key, []) if is_url(url)))
    document['open_pdf_locations'] = [
        dict(item, url=safe_source_url(item['url'])) for item in document.get('open_pdf_locations', [])
        if is_url(item.get('url'))
    ]
    for item in document.get('abstracts', []):
        if is_url(item['source']):
            item['source'] = safe_source_url(item['source'])


def _publish(folder, now, operation, status, documents, files, discovery, **extra):
    for doc in documents:
        _safe_document(doc)
    for log in discovery:
        if is_url(log.get('query')):
            log['query'] = safe_source_url(log['query'])
    manifest = dict(run_id=folder.name, created_at=now.isoformat(), stage='literature',
                    operation=operation, rule_version='literature-2', status=status,
                    document_count=len(documents), file_count=len(files), discovery=discovery,
                    outputs={'documents': 'documents.jsonl', 'files': 'files.jsonl'}, **extra)
    write_jsonl(folder / 'documents.jsonl', documents)
    write_jsonl(folder / 'files.jsonl', files)
    pending = folder / 'manifest.tmp'
    pending.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    pending.replace(folder / 'manifest.json')
    print(json.dumps(dict(status=status, manifest=str(folder / 'manifest.json'), documents=len(documents),
                          files=len(files), **extra), ensure_ascii=False))
    return int(status == 'failed')


def _search_status(documents, discovery):
    errors = any(log['status'] not in ('ok', 'not_found') for log in discovery)
    found = any(doc.get('metadata_status') == 'found' for doc in documents)
    successful = any(log['status'] == 'ok' for log in discovery)
    if not found and errors and not successful:
        return 'failed'
    return 'partial' if errors or any(doc.get('metadata_status') != 'found' for doc in documents) else 'complete'


def _public_pages(doc):
    urls = [*doc.get('article_urls', []), doc.get('landing_url'), *doc.get('open_landing_urls', [])]
    if doc.get('doi'):
        urls.append(_doi_url(doc['doi']))
    direct_pdf, full_html, supplements, clues, attempts = [], [], {}, [], []
    inspected, seen, seen_clues = False, set(), set()
    for url in dict.fromkeys(urls):
        norm_url = safe_source_url(url) if is_url(url) else ''
        if not is_url(url) or urlsplit(url).hostname == 'openalex.org' or norm_url in seen:
            continue
        seen.add(norm_url)
        try:
            page = read_page(url)
            norm_final = safe_source_url(page['url']) or page['url']
            if norm_final in seen and norm_final != norm_url:
                continue
            seen.add(norm_final)
            if page.get('direct'):
                direct_pdf.extend((link, 'public_article', {'expected': 'pdf'}) for link in page['pdf_urls'])
                continue
            if not page_matches(doc, page):
                attempts.append(dict(source_url=safe_source_url(url), status='identity_unverified',
                                     reason='article_page_identity_unverified'))
                continue
        except AcquisitionError as error:
            attempts.append(dict(source_url=safe_source_url(url), status=error.status, reason=error.reason))
            continue
        inspected = True
        attempts.append(dict(source_url=norm_final, status='verified', reason=None))
        direct_pdf.extend((link, 'public_article', {'expected': 'pdf'}) for link in page['pdf_urls'] if is_url(link))
        full_html.append((page['url'], 'public_article', {'expected': 'html'}))
        for entry in page['supplements']:
            if is_url(entry['url']):
                supplements.setdefault(entry['url'], dict(entry, landing_url=norm_final))
        for entry in page['supplement_clues']:
            clue_url = safe_source_url(entry['url'])
            clue_key = (clue_url, entry.get('label'))
            if clue_key not in seen_clues:
                seen_clues.add(clue_key)
                clues.append(dict(entry, url=clue_url))
        if page['mentions_supplement'] and not page['supplements'] and not page['supplement_clues']:
            clue_key = (norm_final, '文章页提及补充材料')
            if clue_key not in seen_clues:
                seen_clues.add(clue_key)
                clues.append({'url': norm_final, 'label': '文章页提及补充材料'})
    return direct_pdf + full_html, supplements, clues, attempts, inspected


def _downloads(args):
    from extraction import read_manifest, verified_source_path

    previous, old_root, discovery = [], None, []
    from_manifest = args.from_manifest or args.resume
    supplied_identifiers = args.doi or args.title or args.url or args.query or args.topic or args.process
    if from_manifest:
        if supplied_identifiers or args.file or args.web_results:
            raise ValueError('从回执下载时用 --document-id 指定论文；请用 --main 或 --supplement 补登记。')
        manifest, by_id, previous = read_manifest(from_manifest, args.document_id)
        if not args.resume and not args.document_id:
            raise ValueError('从搜索清单下载时，至少指定一个选中的 --document-id。')
        if args.resume:
            old_root = from_manifest.resolve().parent
        documents = list(by_id.values())
        discovery = manifest.get('discovery', [])
    elif supplied_identifiers:
        if args.query or args.topic or args.process or args.document_id:
            raise ValueError('按主题查找请用 search；下载需要已确定的题名、DOI、文章链接或文献 ID。')
        documents, discovery = _lookup(args)
        if args.title:
            wanted = {_normal_title(title) for title in args.title}
            if args.doi or args.url or len(wanted) != 1:
                raise ValueError('题名直下每次指定一篇；可先搜索，再按文献 ID 批量下载。')
            exact = [doc for doc in documents if _normal_title(doc.get('title') or '') in wanted]
            if len(exact) > 1:
                published = [doc for doc in exact if doc.get('type') not in ('posted-content', 'preprint')]
                if len(published) == 1:
                    exact = published
            if len(exact) != 1:
                folder, now = _new_run(args.runs_dir)
                status = 'identity_confirmation_required' if documents else _search_status(documents, discovery)
                return _publish(folder, now, 'download', status, documents, [], discovery)
            documents = exact
    else:
        if not args.file:
            raise ValueError('请指定论文或提供已有正文文件。')
        documents = []

    local_main = {}
    for item in dict.fromkeys(args.file):
        path = Path(item).resolve()
        identity = 'doc-' + digest(str(path))[:16]
        documents.append(dict(document_id=identity, title=path.stem, local_name=path.name, doi=None,
                              metadata_source='local_upload', metadata_status='local_only'))
        local_main[identity] = str(path)

    user_main, supplied_si, access = dict(local_main), defaultdict(dict), {}
    for specification in args.main:
        selector, source = split_source(specification)
        user_main[select_document(selector, documents)['document_id']] = source
    for specification in args.supplement:
        selector, source = split_source(specification)
        supplied_si[select_document(selector, documents)['document_id']][source] = {}
    if args.institutional_results:
        observations = json.loads(args.institutional_results.read_text(encoding='utf-8-sig'))
        for selector, observation in observations.items():
            doc_id = select_document(selector, documents)['document_id']
            status = observation.get('status')
            if status not in ('available', 'login_required', 'verification_required',
                              'no_entitlement', 'unavailable'):
                raise ValueError('机构访问状态无效。')
            for value in [observation.get('main'), *observation.get('supplements', [])]:
                if value and is_url(value):
                    raise ValueError('机构材料需由原浏览器会话下载后提供本地路径。')
            access[doc_id] = observation

    folder, now = _new_run(args.runs_dir)
    files, gaps = [], []
    for doc in documents:
        doc_id = doc['document_id']
        if not re.fullmatch(r'doc-[0-9a-f]{16}', doc_id):
            raise ValueError('文献 ID 无效。')
        reusable = {}
        if old_root:
            for saved in previous:
                if saved['document_id'] != doc_id or not re.fullmatch(
                        re.escape(doc_id) + r'-(?:main|si-[0-9a-f]+)', saved['source_file_id']):
                    continue
                try:
                    old = verified_source_path(old_root, saved)
                    target = folder / 'files' / old.name
                    shutil.copyfile(old, target)
                except (OSError, ValueError):
                    continue
                kept = dict(saved, path=target.relative_to(folder).as_posix(), reused_from=old_root.name)
                reusable[kept['source_file_id']] = kept

        previous_si = [item for item in reusable.values() if item['relationship'] == 'supplement']
        observation = access.get(doc_id, {})
        pending_si = doc.get('supplement_status') in (
            'missing', 'failed', 'partial', 'unknown', 'not_requested')
        specified_attachments = bool(supplied_si.get(doc_id) or observation.get('supplements'))
        skip_public = (doc_id in local_main or args.supplements_only and specified_attachments or
                       bool(old_root and doc.get('metadata_status') == 'local_only') or
                       bool(reusable.get(f'{doc_id}-main') and (args.body_only or not pending_si)))
        pages = None

        def article_pages():
            nonlocal pages
            if pages is None:
                pages = ([], {}, [], [], False) if skip_public else _public_pages(doc)
            return pages

        def main_sources():
            source = user_main.get(doc_id)
            if source:
                expected = Path(urlsplit(source).path if is_url(source) else source).suffix.lower()[1:]
                expected = expected if expected in MAIN_STATUSES else None
                local_body = doc.get('metadata_status') == 'local_only' and not is_url(source)
                yield source, 'local_upload' if local_body else 'user_supplied', {'expected': expected}
            if doc.get('direct_article_url') and doc.get('landing_url'):
                yield doc['landing_url'], 'direct_article', {'expected': 'pdf', 'version': 'unknown'}
            if skip_public:
                return
            for site in doc.get('open_pdf_locations', []):
                if is_url(site.get('url')):
                    yield site['url'], 'openalex_oa', {
                        'expected': 'pdf', 'version': site.get('version'), 'license_name': site.get('license'),
                    }
            yield from article_pages()[0]
            key, doi = load_env_setting('ELSEVIER_API_KEY'), doc.get('doi')
            if key and doi and (doi.startswith('10.1016/') or doc.get('is_elsevier')):
                for accept in ('application/pdf', 'text/xml'):
                    yield elsevier_url(doi), 'elsevier', dict(
                        accept=accept, elsevier_key=key, elsevier_token=load_env_setting('ELSEVIER_INST_TOKEN'))

        main = reusable.get(f'{doc_id}-main')
        main_attempts = list(doc.get('main_attempts') or [])
        if main:
            main_status, main_reason = MAIN_STATUSES[main['format']], None
        elif args.supplements_only:
            main_status, main_reason = 'not_requested', None
        elif observation.get('main'):
            source = observation['main']
            caj = Path(source).suffix.casefold() == '.caj'
            main, attempt = collect_file(source, 'institutional_caj' if caj else 'institutional',
                                         doc, folder / 'files' / f'{doc_id}-main', 'main',
                                         expected='caj' if caj else None)
            main_attempts.append(attempt)
            main_status = MAIN_STATUSES[main['format']] if main else attempt['status']
            main_reason = attempt['reason']
        else:
            main, main_status, main_reason, attempts = collect_main(doc, main_sources(), folder / 'files')
            main_attempts.extend(attempts)

        attachments, si_attempts = list(previous_si), []
        if args.body_only:
            si_status, si_reason = 'not_requested', None
            clues, page_attempts = [], []
        else:
            _, discovered, clues, page_attempts, inspected = article_pages()
            for entry in doc.get('supplement_clues', []):
                if entry not in clues:
                    clues.append(entry)
            sources = dict(discovered)
            sources.update(supplied_si.get(doc_id, {}))
            sources.update({item: {'institutional': True} for item in observation.get('supplements', [])})
            retained_urls = {item.get('source_url') for item in attachments if item.get('source_url')}
            for source, details in sources.items():
                sid = f'{doc_id}-si-{digest(safe_source_url(source) if is_url(source) else str(Path(source).resolve()))[:12]}'
                if sid in reusable or is_url(source) and safe_source_url(source) in retained_urls:
                    continue
                channel = 'institutional' if details.get('institutional') else (
                    'public_attachment' if details.get('landing_url') else 'user_supplied')
                file, attempt = collect_file(source, channel, doc, folder / 'files' / sid, 'supplement')
                relation = {key: details[key] for key in ('landing_url', 'label') if key in details}
                attempt.update(relation)
                si_attempts.append(attempt)
                if file:
                    file.update(relation, association_status='linked_from_verified_article'
                                if channel == 'public_attachment' else 'confirmed_by_host_or_user')
                    attachments.append(file)
            remaining = [attempt for attempt in si_attempts if attempt['status'] != 'available']
            prior_missing = not sources and not attachments and doc.get('supplement_status') in (
                'missing', 'failed', 'partial')
            if remaining:
                si_status = 'partial' if attachments else 'failed'
                si_reason = '有已定位附件未取得。'
            elif attachments:
                si_status, si_reason = ('partial', '仍有待核实的补充材料入口。') if clues else ('available', None)
            elif clues or prior_missing or main and main.get('mentions_supplement'):
                si_status, si_reason = 'missing', '存在附件线索，尚未取得已核对归属的文件。'
            elif inspected:
                si_status, si_reason = 'no_clues', None
            else:
                si_status, si_reason = 'unknown', '当前材料无法确定补充材料情况。'

        if pages:
            _, _, _, page_attempts, _ = pages
        else:
            page_attempts = []
        if not main and not args.supplements_only and main_status in ('metadata_only', 'not_available'):
            blocked = next((attempt for attempt in page_attempts if attempt['status'] in ('unauthorized', 'rate_limited', 'failed')), None)
            if blocked:
                main_status, main_reason = blocked['status'], blocked['reason']
        access_status = observation.get('status')
        if access_status in ('login_required', 'verification_required', 'no_entitlement') and (
                not main and not args.supplements_only or si_status in ('partial', 'failed', 'missing')):
            doc['institutional_access'] = dict(status=access_status, url=safe_source_url(
                observation.get('url') or doc.get('landing_url') or ''))
        elif observation or main and si_status not in ('partial', 'failed', 'missing'):
            doc.pop('institutional_access', None)
        if main:
            files.append(main)
        files.extend(attachments)
        doc.update(main_status=main_status, main_reason=main_reason,
                   main_file_id=main['source_file_id'] if main else None,
                   main_attempts=main_attempts, supplement_status=si_status, supplement_reason=si_reason,
                   supplement_file_ids=[item['source_file_id'] for item in attachments],
                   supplement_attempts=[*(doc.get('supplement_attempts') or []), *si_attempts],
                   supplement_clues=clues, article_page_attempts=[*(doc.get('article_page_attempts') or []), *page_attempts],
                   parse_ready_file_ids=[item['source_file_id'] for item in (main, *attachments)
                                         if item and item['parse_status'] == 'not_started'])
        if (not main and not args.supplements_only or
                si_status in ('failed', 'missing', 'partial', 'unknown')):
            gaps.append(dict(document_id=doc_id, main_status=main_status, supplement_status=si_status))

    return _publish(folder, now, 'download', 'partial' if gaps else 'complete', documents, files, discovery,
                    gaps=gaps, **({'resumed_from': old_root.name} if old_root else {}))


def _lookup_arguments(parser):
    parser.add_argument('--topic', '--product', action='append', default=[])
    for name in ('query', 'title', 'doi', 'url', 'process', 'region'):
        parser.add_argument('--' + name, action='append', default=[])
    parser.add_argument('--limit', type=int, default=10)
    parser.add_argument('--from-year', type=int)
    parser.add_argument('--to-year', type=int)
    parser.add_argument('--language', choices=('zh', 'en'))
    parser.add_argument('--purpose', choices=('general', 'lci', 'gwp'), default='general')
    parser.add_argument('--web-results', type=Path)
    parser.add_argument('--runs-dir', type=Path, default=PROJECT_DIR / 'runs')


def main(argv):
    parser = argparse.ArgumentParser(description='LCI 文献搜索、摘要初筛和下载。')
    commands = parser.add_subparsers(dest='command', required=True)
    _lookup_arguments(commands.add_parser('search', help='只检索题录和摘要'))
    screen = commands.add_parser('screen', help='以题名和摘要初筛单篇文献')
    screen.add_argument('--title', required=True)
    raw = screen.add_mutually_exclusive_group()
    raw.add_argument('--abstract', default='')
    raw.add_argument('--abstract-file', type=Path)
    screen.add_argument('--prompt', action='store_true', help='输出原提示词填充结果，交给宿主模型')
    download = commands.add_parser('download', help='获取已确定论文的正文和附件')
    _lookup_arguments(download)
    handoff = download.add_mutually_exclusive_group()
    handoff.add_argument('--from-manifest', type=Path)
    handoff.add_argument('--resume', type=Path)
    download.add_argument('--document-id', action='append', default=[])
    download.add_argument('--file', action='append', default=[])
    download.add_argument('--main', action='append', default=[])
    download.add_argument('--supplement', action='append', default=[])
    download.add_argument('--institutional-results', type=Path)
    scope = download.add_mutually_exclusive_group()
    scope.add_argument('--body-only', action='store_true')
    scope.add_argument('--supplements-only', action='store_true')
    args = parser.parse_args(argv)
    try:
        if args.command == 'screen':
            abstract = args.abstract_file.read_text(encoding='utf-8-sig') if args.abstract_file else args.abstract
            prompt = literature_screen.render_prompt(args.title, abstract)
            if args.prompt:
                print(prompt, end='')
            else:
                print(literature_screen.validate_label(literature_screen.model_label(prompt)))
            return 0
        if not 1 <= args.limit <= 200:
            raise ValueError('--limit 的范围为 1 至 200。')
        if args.from_year and args.to_year and args.from_year > args.to_year:
            raise ValueError('起始年不可晚于截止年。')
        if args.command == 'download':
            return _downloads(args)
        documents, logs = _lookup(args)
        folder, now = _new_run(args.runs_dir)
        return _publish(folder, now, 'search', _search_status(documents, logs), documents, [], logs)
    except (ValueError, OSError, KeyError, TypeError) as error:
        parser.error(str(error))

