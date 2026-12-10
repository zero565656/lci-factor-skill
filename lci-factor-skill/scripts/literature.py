"""Discover and register literature for a lifecycle inventory task."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
import sys
from pathlib import Path
from uuid import uuid4

from literature_files import (
    AcquisitionError, elsevier_url, fetch_file, load_env_setting, register_file, safe_source_url,
)
from openalex import discover, normalize_doi


PROJECT_DIR = Path(__file__).resolve().parents[2]
RULE_VERSION = 'literature-1'
MAIN_STATUSES = {'pdf': 'available_pdf', 'xml': 'xml_only', 'html': 'html_only', 'caj': 'available_caj'}


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def write_jsonl(path, rows):
    with path.open('w', encoding='utf-8', newline='\n') as output:
        for row in rows:
            output.write(json.dumps(row, ensure_ascii=False) + '\n')


def is_url(value):
    return isinstance(value, str) and value.lower().startswith(('http://', 'https://'))


def split_source(value):
    selector, separator, source = value.partition('=')
    if not separator or not selector.strip() or not source.strip():
        raise ValueError('使用 DOCUMENT=SOURCE 指定文件与文献的对应关系')
    return selector.strip(), source.strip()


def select_document(selector, documents):
    try:
        doi = normalize_doi(selector)
    except ValueError:
        doi = None
    matches = [doc for doc in documents if (doi and doi == doc.get('doi'))
               or selector == doc['document_id']
               or selector.casefold() == doc.get('local_name', '').casefold()]
    if len(matches) != 1:
        raise ValueError(f'附件关联必须匹配一篇文献，请检查标识或重名文件：{selector}')
    return matches[0]


def collect_file(source, channel, doc, destination, relationship, *, expected=None,
                 version=None, license_name=None, accept=None, elsevier_key=None,
                 elsevier_token=None):
    remote = is_url(source)
    trace = {'channel': channel, 'source_url': safe_source_url(source) if remote else None,
             'source_name': None if remote else Path(source).name,
             'version': version, 'license': license_name}
    if channel == 'openalex_oa':
        trace['access_status'] = 'open_access_location'
    elif channel in ('public_article', 'public_attachment'):
        trace['access_status'] = 'public_web'
    elif channel in ('institutional', 'institutional_caj'):
        trace['access_status'] = 'institutional_session'
    elif channel == 'elsevier':
        trace['access_status'] = 'publisher_api'
    else:
        trace['access_status'] = 'user_supplied'
    identity = {}
    if relationship == 'main' and channel not in ('local_upload', 'direct_article', 'institutional_caj'):
        identity = {'title': doc.get('title'), 'doi': doc.get('doi')}
    try:
        if remote:
            result = fetch_file(source, destination, expected_format=expected,
                                elsevier_key=elsevier_key, elsevier_token=elsevier_token,
                                accept=accept, **identity)
        else:
            result = register_file(Path(source), destination, expected_format=expected, **identity)
    except AcquisitionError as error:
        return None, dict(trace, status=error.status, reason=error.reason)
    if relationship == 'main' and result['format'] not in MAIN_STATUSES:
        Path(result['path']).unlink(missing_ok=True)
        return None, dict(trace, status='invalid_file', reason='unsupported_main_file_format')
    registered = dict(trace, **result)
    if registered.get('final_url'):
        registered['final_url'] = safe_source_url(registered['final_url'])
    registered['path'] = Path(registered['path']).relative_to(destination.parents[1]).as_posix()
    registered.update(document_id=doc['document_id'], source_file_id=destination.name,
                      relationship=relationship, download_status='available',
                      parse_status='unsupported' if registered['format'] in ('xml', 'html', 'caj', 'zip', 'xls')
                      else 'not_started')
    return registered, dict(trace, status='available', format=registered['format'],
                            source_file_id=destination.name, reason=None)


def paper_sources(doc, supplied, elsevier_key, elsevier_token):
    if supplied:
        channel = 'local_upload' if doc.get('local_name') else 'user_supplied'
        yield supplied, channel, {'expected': 'pdf'}
        if channel == 'local_upload':
            return
    for location in doc.get('open_pdf_locations', []):
        if is_url(location.get('url')):
            yield location['url'], 'openalex_oa', {
                'expected': 'pdf', 'version': location.get('version'),
                'license_name': location.get('license'),
            }
    doi = doc.get('doi')
    if elsevier_key and doi and (doi.startswith('10.1016/') or doc.get('is_elsevier')):
        for accept in ('application/pdf', 'text/xml'):
            yield elsevier_url(doi), 'elsevier', {
                'accept': accept, 'elsevier_key': elsevier_key, 'elsevier_token': elsevier_token,
            }


def collect_main(doc, sources, files_dir):
    attempts = []
    for source, channel, options in sources:
        file, attempt = collect_file(source, channel, doc, files_dir / f"{doc['document_id']}-main",
                                     'main', **options)
        attempts.append(attempt)
        if file:
            return file, MAIN_STATUSES[file['format']], None, attempts
        if channel == 'elsevier' and attempt['status'] == 'rate_limited':
            break
    if attempts:
        failure = next((attempt for attempt in reversed(attempts)
                        if attempt['status'] not in ('not_found', 'metadata_only')), None)
        if not failure and doc.get('metadata_status') == 'local_only':
            failure = attempts[-1]
        if failure:
            return None, failure['status'], failure['reason'], attempts
    if doc.get('metadata_status') == 'found' or attempts:
        if attempts and attempts[-1]['status'] == 'metadata_only':
            return None, 'metadata_only', attempts[-1]['reason'], attempts
        return None, 'metadata_only', '未取得可用正文。可查看落地页或登记已有文件。', attempts
    return None, 'not_available', doc.get('metadata_reason') or '未取得文献题录或正文。', attempts


def collect_supplements(doc, sources, expected, files_dir):
    files, attempts = [], []
    for index, source in enumerate(dict.fromkeys(sources), start=1):
        destination = files_dir / f"{doc['document_id']}-si-{index:02}"
        file, attempt = collect_file(source, 'user_supplied', doc, destination, 'supplement')
        attempts.append(attempt)
        if file:
            files.append(file)
    if files and len(files) == len(attempts):
        return files, 'available', None, attempts
    if files:
        return files, 'partial', '部分已关联附件获取失败，原因见附件尝试记录。', attempts
    if attempts:
        return files, 'failed', '已关联附件获取失败，原因见附件尝试记录。', attempts
    if expected:
        return files, 'missing', '有补充材料线索，尚未登记可核实关联的附件。', attempts
    return files, 'unknown', '现有信息无法判定是否有补充材料。', attempts


def collect(args):
    main_sources = {normalize_doi(selector): source
                    for selector, source in map(split_source, args.main)}
    dois = list(dict.fromkeys([*(normalize_doi(doi) for doi in args.doi), *main_sources]))
    queries = [*args.query, *(f'"{title}"' for title in args.title)]
    for topic in args.topic:
        scope = ' '.join([topic, *args.process, *args.region])
        queries.extend([f'{scope} life cycle inventory', f'{scope} life cycle assessment material inputs'])
    queries = list(dict.fromkeys(queries))
    if not (queries or dois or args.pdf):
        raise ValueError('请提供 --topic、--title、--query、--doi、--pdf 或 --main。')
    supplement_inputs = list(map(split_source, args.supplement))
    openalex_key = load_env_setting('OPENALEX_API_KEY')
    elsevier_key = load_env_setting('ELSEVIER_API_KEY')
    elsevier_token = load_env_setting('ELSEVIER_INST_TOKEN')
    documents, discovery = [], []
    if queries or dois:
        documents, discovery = discover(queries=queries, dois=dois, limit=args.limit,
                                        from_year=args.from_year, to_year=args.to_year,
                                        api_key=openalex_key)
    for doc in documents:
        identity = doc.get('doi') or doc.get('openalex_id') or [doc.get('title'), doc.get('year')]
        doc['document_id'] = 'doc-' + digest(identity)[:16]
    local_files = {}
    for path in dict.fromkeys(Path(pdf).resolve() for pdf in args.pdf):
        document_id = 'doc-' + digest(str(path))[:16]
        documents.append({'document_id': document_id, 'title': path.stem, 'doi': None,
                          'local_name': path.name, 'metadata_source': 'local_upload',
                          'metadata_status': 'local_only', 'landing_url': None})
        local_files[document_id] = str(path)

    supplements = {}
    for selector, source in supplement_inputs:
        doc = select_document(selector, documents)
        supplements.setdefault(doc['document_id'], []).append(source)
    expected = {select_document(selector, documents)['document_id']
                for selector in args.expect_supplement}

    now = datetime.now(timezone.utc)
    run_id = now.strftime('%Y%m%dT%H%M%SZ') + '-' + uuid4().hex[:10]
    run_dir = args.runs_dir.resolve() / run_id
    files_dir = run_dir / 'files'
    files_dir.mkdir(parents=True)

    files = []
    for doc in documents:
        document_id = doc['document_id']
        supplied = local_files.get(document_id) or main_sources.get(doc.get('doi'))
        if args.metadata_only:
            sources = ()
        else:
            sources = paper_sources(doc, supplied, elsevier_key, elsevier_token)
        main_file, main_status, main_reason, main_attempts = collect_main(doc, sources, files_dir)
        if args.metadata_only and doc.get('metadata_status') == 'found':
            main_reason = '本次只查询题录。'
        if main_file:
            files.append(main_file)

        tags = doc.get('relevance_tags', [])
        supplement_expected = (document_id in expected or 'possible_supplement' in tags
                               or bool(main_file and main_file.get('mentions_supplement')))
        si_files, si_status, si_reason, si_attempts = collect_supplements(
            doc, supplements.get(document_id, []), supplement_expected, files_dir,
        )
        files.extend(si_files)

        if 'open_pdf_locations' in doc:
            doc['open_pdf_locations'] = [dict(location, url=safe_source_url(location['url']))
                                         for location in doc['open_pdf_locations']
                                         if is_url(location.get('url'))]
        if 'open_landing_urls' in doc:
            doc['open_landing_urls'] = [safe_source_url(url) for url in doc['open_landing_urls']
                                        if is_url(url)]
        if doc.get('landing_url'):
            doc['landing_url'] = safe_source_url(doc['landing_url'])
        doc.update(main_status=main_status, main_reason=main_reason, main_attempts=main_attempts,
                   main_file_id=main_file['source_file_id'] if main_file else None,
                   supplement_status=si_status, supplement_reason=si_reason,
                   supplement_attempts=si_attempts,
                   supplement_file_ids=[item['source_file_id'] for item in si_files],
                   parse_ready_file_ids=[item['source_file_id'] for item in [main_file, *si_files]
                                         if item and item['parse_status'] == 'not_started'])

    status = 'complete'
    if discovery and all(entry['status'] == 'failed' for entry in discovery) and not files:
        status = 'failed'
    elif (any(entry['status'] in ('failed', 'partial') for entry in discovery)
          or any(doc['main_status'] not in ('available_pdf', 'xml_only', 'html_only', 'metadata_only')
                 or doc['supplement_status'] in ('partial', 'missing', 'failed') for doc in documents)):
        status = 'partial'
    input_spec = vars(args).copy()
    input_spec.pop('runs_dir')
    input_spec['registered_local_files'] = [
        (entry['source_name'], entry['sha256']) for entry in files if not entry['source_url']
    ]
    manifest = {'run_id': run_id, 'created_at': now.isoformat(), 'stage': 'literature',
                'rule_version': RULE_VERSION, 'status': status, 'input_sha256': digest(input_spec),
                'configuration': {'openalex_key_configured': bool(openalex_key),
                                  'elsevier_enabled': bool(elsevier_key),
                                  'elsevier_inst_token_configured': bool(elsevier_token)},
                'discovery': discovery, 'document_count': len(documents), 'file_count': len(files),
                'outputs': {'documents': 'documents.jsonl', 'files': 'files.jsonl'}}
    write_jsonl(run_dir / 'documents.jsonl', documents)
    write_jsonl(run_dir / 'files.jsonl', files)
    pending = run_dir / 'manifest.tmp'
    pending.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    pending.replace(run_dir / 'manifest.json')
    print(json.dumps(dict(run_id=run_id, status=status, manifest=str(run_dir / 'manifest.json'),
                          documents=len(documents), files=len(files)), ensure_ascii=False))
    return 1 if status == 'failed' else 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in ('search', 'screen', 'download'):
        from literature_commands import main as commands_main
        return commands_main(argv)
    parser = argparse.ArgumentParser(description='独立入口：search / screen / download。下列选项沿用原文献采集接口。')
    parser.add_argument('--topic', action='append', default=[], help='研究主题，生成 LCI/LCA 检索词')
    parser.add_argument('--title', action='append', default=[], help='已知文献题名')
    parser.add_argument('--query', action='append', default=[], help='直接传给 OpenAlex 的检索词')
    parser.add_argument('--doi', action='append', default=[], help='DOI 或 doi.org 链接')
    parser.add_argument('--process', action='append', default=[], help='主题检索的工艺限定词')
    parser.add_argument('--region', action='append', default=[], help='主题检索的地区限定词')
    parser.add_argument('--from-year', type=int, help='主题或题名检索的起始年（含）')
    parser.add_argument('--to-year', type=int, help='主题或题名检索的截止年（含）')
    parser.add_argument('--limit', type=int, default=10, help='检索结果上限，不计指定 DOI（默认 10）')
    parser.add_argument('--pdf', action='append', default=[], help='登记用户已有 PDF，可离线执行')
    parser.add_argument('--main', action='append', default=[], metavar='DOI=SOURCE',
                        help='已有明确来源的正文 PDF 路径或直接下载链接')
    parser.add_argument('--supplement', action='append', default=[], metavar='DOCUMENT=SOURCE',
                        help='登记能明确关联论文的附件。DOCUMENT 填 DOI 或已登记 PDF 的文件名')
    parser.add_argument('--expect-supplement', action='append', default=[], metavar='DOCUMENT',
                        help='有明确附件线索但尚无可用文件时，记录缺口')
    parser.add_argument('--metadata-only', action='store_true', help='只收集题录，不获取文件')
    parser.add_argument('--runs-dir', type=Path, default=PROJECT_DIR / 'runs', help='任务输出父目录')
    args = parser.parse_args(argv)
    if not 1 <= args.limit <= 200:
        parser.error('--limit 的范围是 1 至 200。')
    if args.from_year is not None and args.to_year is not None and args.from_year > args.to_year:
        parser.error('--from-year 不可晚于 --to-year。')
    if args.metadata_only and (args.pdf or args.main or args.supplement):
        parser.error('--metadata-only 不与文件登记参数一起使用。')
    try:
        return collect(args)
    except ValueError as error:
        parser.error(str(error))


if __name__ == '__main__':
    raise SystemExit(main())
