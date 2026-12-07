"""Prepare scoped PDF evidence, pair tables, and export clean Excel workbooks."""

import argparse
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from extraction_evidence import collect_records, option
from extraction_pdf import parse_pdf
from extraction_workbook import write_workbook
from literature import PROJECT_DIR, digest


VERSION = 'extraction-1'


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def write_json(path, value):
    pending = path.with_suffix('.tmp')
    pending.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    pending.replace(path)


def registered_path(parent, reference):
    if not isinstance(reference, str) or not reference or Path(reference).anchor:
        raise ValueError('登记文件必须使用文献任务目录下的相对路径。')
    path = (parent / reference).resolve()
    if not path.is_relative_to(parent) or not path.is_file():
        raise ValueError('登记文件缺失或不在文献任务目录中。')
    return path


def read_rows(root, reference):
    with registered_path(root, reference).open(encoding='utf-8-sig') as stream:
        rows = [json.loads(line) for line in stream if line.strip()]
    if not all(isinstance(row, dict) for row in rows):
        raise ValueError('文献任务的逐行记录必须是 JSON 对象。')
    return rows


def read_manifest(manifest_path, selected=()):
    manifest_path = manifest_path.resolve()
    manifest = read_json(manifest_path)
    if manifest.get('stage') != 'literature':
        raise ValueError('请提供第一阶段生成的 manifest.json。')
    root, outputs = manifest_path.parent, manifest['outputs']
    documents = read_rows(root, outputs['documents'])
    files = read_rows(root, outputs['files'])
    wanted = set(selected) or {doc['document_id'] for doc in documents}
    documents = {doc['document_id']: doc for doc in documents if doc['document_id'] in wanted}
    if not wanted or wanted != documents.keys():
        raise ValueError('文献任务没有可用条目，或指定了未知的 document_id。')
    return manifest, documents, [source for source in files if source['document_id'] in documents]


def verified_source_path(root, source):
    path = registered_path(root, source.get('path'))
    with path.open('rb') as stream:
        if hashlib.file_digest(stream, 'sha256').hexdigest() != source.get('sha256'):
            raise ValueError('文件内容与第一阶段登记的 SHA-256 不一致。')
    return path


def prepare_job(manifest_path, runs_dir, *, mode='both', backend='pymupdf4llm', selected=(),
                host_pages=None, mineru_dir=None):
    manifest_path = manifest_path.resolve()
    manifest, documents, files = read_manifest(manifest_path, selected)
    root = manifest_path.parent
    if host_pages is not None and not isinstance(host_pages, dict):
        raise ValueError('宿主页缓存应为按 source_file_id 索引的 JSON 对象。')
    hashes, sources, issues = {}, [], []
    for source in files:
        document_id = source['document_id']
        source_id = source['source_file_id']
        if source_id in hashes:
            raise ValueError('文献任务包含重复的文件 ID。')
        hashes[source_id] = source.get('sha256')
        doc = documents[document_id]
        record = dict(source, title=doc.get('title'), doi=doc.get('doi'), pages=[])
        sources.append(record)
        try:
            path = verified_source_path(root, source)
        except (OSError, ValueError) as error:
            issues.append(dict(document_id=document_id, source_file_id=source_id,
                               reason='source_unavailable', details=str(error)))
            continue
        record['path'] = str(path)
        if source.get('format') != 'pdf':
            issues.append(dict(document_id=document_id, source_file_id=source_id,
                               reason='unsupported_source_format',
                               details=f"已登记 {source.get('format', '')} 文件。本阶段从 PDF 抽取。"))
            continue
        capture = (host_pages or {}).get(source_id)
        if capture is not None and (not isinstance(capture, dict) or capture.get('sha256') != hashes[source_id]
                                    or not isinstance(capture.get('pages'), list)):
            issues.append(dict(document_id=document_id, source_file_id=source_id,
                               reason='host_capture_rejected', details='宿主解析记录与当前文件的身份或版本不符。'))
            capture = None
        try:
            parsed = parse_pdf(path, backend=backend, host_pages=capture['pages'] if capture else None)
        except (OSError, ValueError, RuntimeError) as error:
            parsed = {'pages': [], 'issues': [{'reason': str(error)}]}
        record.update({key: value for key, value in parsed.items() if key != 'issues'})
        for item in parsed.get('issues', []):
            issues.append(dict(document_id=document_id, source_file_id=source_id, page=item.get('page'),
                               reason='pdf_coverage_gap', details=item.get('reason')))
    for doc in documents.values():
        document_id = doc['document_id']
        if not any(source['document_id'] == document_id and source.get('relationship') == 'main'
                   and source['pages'] for source in sources):
            issues.append(dict(document_id=document_id, reason='main_pdf_unavailable',
                               details=doc.get('main_reason') or '本篇未取得可解析的正文 PDF。'))
        if doc.get('supplement_status') in ('missing', 'failed', 'partial'):
            issues.append(dict(document_id=document_id, reason='supplement_missing',
                               details=doc.get('supplement_reason') or '补充材料有获取缺口。'))

    now = datetime.now(timezone.utc)
    run_id = now.strftime('%Y%m%dT%H%M%SZ') + '-extract-' + uuid4().hex[:10]
    folder = runs_dir.resolve() / run_id
    folder.mkdir(parents=True)
    path = folder / 'job.json'
    job = {'stage': 'extraction', 'rule_version': VERSION, 'run_id': run_id,
           'created_at': now.isoformat(), 'status': 'prepared', 'mode': mode,
           'literature_run_id': manifest['run_id'],
           'input_sha256': digest([hashes, list(documents), mode, backend, host_pages]),
           'documents': list(documents.values()), 'sources': sources, 'issues': issues}
    if mineru_dir is not None:
        job['mineru_dir'] = str(mineru_dir.resolve())
    write_json(path, job)
    return path


def read_job(path):
    job = read_json(path)
    if job.get('stage') != 'extraction' or job.get('rule_version') != VERSION:
        raise ValueError('请提供当前版本 prepare 生成的 job.json。')
    return job


def show_pages(job, document_id, source_file_id, requested, queries):
    if document_id not in {doc['document_id'] for doc in job['documents']}:
        raise ValueError('指定的文献不在本次任务中。')
    sources = [source for source in job['sources'] if source['document_id'] == document_id
               and (not source_file_id or source['source_file_id'] == source_file_id)]
    if source_file_id and not sources:
        raise ValueError('指定的源文件未关联到本篇文献。')
    if requested and not set(requested) <= {page['page'] for source in sources for page in source['pages']}:
        raise ValueError('指定的 PDF 物理页不在所选源文件中。')
    for source in sources:
        print(f"\n{source['source_file_id']}  {source.get('relationship', '')}  {source.get('backend', '')}")
        for page in source['pages']:
            if requested and page['page'] not in requested:
                continue
            lines = page['text'].splitlines()
            hits = [index for index, line in enumerate(lines)
                    if any(query.casefold() in line.casefold() for query in queries)]
            if queries and not requested and not hits:
                continue
            print(f"物理页 {page['page']}  印刷页标 {page.get('page_label') or '—'}  "
                  f"{page['status']}  {page.get('reason') or ''}")
            if requested and not queries:
                selected = range(len(lines))
            else:
                selected = sorted({index for hit in hits[:10]
                                   for index in range(max(0, hit - 1), min(len(lines), hit + 2))})
            for index in selected:
                print(f'{index + 1:4}  {lines[index]}')


def table_material(job, document_id, source_file_id=None, keys=(), mineru_keys=()):
    from extraction_mineru import load_mineru_result
    from extraction_tables import catalog_mineru, catalog_pages, pair_tables, unmatched_mineru_tables

    sources = [source for source in job['sources'] if source['document_id'] == document_id
               and source['format'] == 'pdf'
               and (source_file_id is None or source_file_id == source['source_file_id'])]
    if document_id not in {document['document_id'] for document in job['documents']}:
        raise ValueError('指定的文献不在本次抽取任务中。')
    if source_file_id is not None and not sources:
        raise ValueError('指定的 PDF 未关联到本篇文献。')
    if (keys or mineru_keys) and len(sources) != 1:
        raise ValueError('配对或提取指定表格时须用 --source-file-id 指定一份 PDF。')

    output = []
    folder = Path(job['mineru_dir']) if job.get('mineru_dir') else None
    for source in sources:
        result = None
        mineru = {'status': 'disabled'}
        if folder is not None:
            try:
                result = load_mineru_result(folder, source.get('sha256'))
            except (OSError, ValueError):
                mineru = {'status': 'failed', 'reason': 'mineru_result_invalid'}
            else:
                mineru = ({key: value for key, value in result.items() if key != 'markdown'}
                          if result is not None else {'status': 'pending'})

        pages = source['pages']
        markdown = result['markdown'] if result and result['status'] == 'ok' else ''
        entry = {
            'source_file_id': source['source_file_id'],
            'relationship': source.get('relationship'),
            'local_backend': source.get('backend'),
            'mineru': mineru,
        }
        if keys or mineru_keys:
            entry['tables'] = pair_tables(pages, markdown, keys) if keys else []
            if mineru_keys:
                mineru_index = {table['key']: table for table in catalog_mineru(markdown)}
                mineru_tables = []
                for mkey in dict.fromkeys(mineru_keys):
                    item = mineru_index.get(mkey)
                    if item is not None:
                        mineru_tables.append({'key': mkey, 'title': item['title'],
                                              'status': 'ok', 'mineru': item})
                    else:
                        mineru_tables.append({
                            'key': mkey, 'title': '', 'status': 'unmatched',
                            'reason': 'unknown_mineru_key' if markdown else 'mineru_unavailable',
                            'mineru': None,
                        })
                entry['mineru_tables'] = mineru_tables
        else:
            entry['tables'] = [{key: table[key] for key in ('key', 'number', 'title', 'pages')}
                               for table in catalog_pages(pages)]
            entry['mineru_only_tables'] = [
                {'key': table['key'], 'number': table['number'],
                 'title': table['title'], 'char_length': len(table['text'])}
                for table in unmatched_mineru_tables(pages, markdown)
            ] if markdown else []
        output.append(entry)
    return {'document_id': document_id, 'sources': output}


def _direct_job(drafts, runs_dir, mode):
    if not drafts:
        raise ValueError('免 --job 直出模式至少需要提供一份 --draft 草稿。')
    now = datetime.now(timezone.utc)
    run_id = now.strftime('%Y%m%dT%H%M%SZ') + '-extract-' + uuid4().hex[:10]
    folder = Path(runs_dir).resolve() / run_id
    documents, sources = [], []
    normalized_drafts = []
    for raw_draft in drafts:
        if not isinstance(raw_draft, dict):
            raise ValueError('草稿文件必须是 JSON 对象。')
        draft = dict(raw_draft)
        title = option(draft, 'title') or option(draft, 'source_name')
        if not title:
            raise ValueError('免 --job 直出草稿顶层必须提供 title（或 source_name）。')
        doc_id = option(draft, 'document_id') or ('doc-' + digest(title.casefold())[:16])
        draft['document_id'] = doc_id
        draft.setdefault('title', title)
        source_format = option(draft, 'source_format') or 'direct'
        source_file = option(draft, 'source_file') or option(draft, 'source_name')
        doi = option(draft, 'doi') or None
        documents.append({
            'document_id': doc_id,
            'title': title,
            'doi': doi,
            'main_status': source_format,
            'supplement_status': 'unknown',
        })
        sources.append({
            'document_id': doc_id,
            'source_file_id': f'{doc_id}-main',
            'title': title,
            'doi': doi,
            'relationship': 'main',
            'path': source_file or None,
            'format': source_format,
            'download_status': 'user_supplied',
            'backend': source_format,
            'pages': [],
        })
        normalized_drafts.append(draft)
    folder.mkdir(parents=True)
    job = {
        'stage': 'extraction',
        'rule_version': VERSION,
        'run_id': run_id,
        'created_at': now.isoformat(),
        'status': 'direct',
        'mode': mode,
        'documents': documents,
        'sources': sources,
        'issues': [],
    }
    return job, normalized_drafts, folder


def publish(job_path, drafts, *, runs_dir=None, mode='both', all_documents=False):
    loaded = [read_json(path) for path in drafts]
    if job_path is not None:
        job = read_job(job_path)
        output_dir = Path(job_path).resolve().parent
    else:
        job, loaded, output_dir = _direct_job(loaded, runs_dir or (PROJECT_DIR / 'runs'), mode)
    records = collect_records(job, loaded, all_documents=all_documents)
    export_id = uuid4().hex[:12]
    workbook = output_dir / f'lci-{export_id}.xlsx'
    write_workbook(workbook, flows=records['flows'], assumptions=records['assumptions'])
    verified_assumptions = sum(record['status'] == 'verified' for record in records['assumptions'])
    status = 'partial' if records['issues'] or verified_assumptions < len(records['assumptions']) else 'complete'
    summary = dict(run_id=job['run_id'], stage='extraction', rule_version=VERSION, status=status,
                   workbook=workbook.name, flows=len(records['flows']), assumptions=verified_assumptions,
                   evidence=sum(bool(record.get('evidence_id')) for record in records['evidence']),
                   issues=len(records['issues']), mode=job['mode'])
    review = dict(records, flows=[{key: value for key, value in row.items() if key != 'amount'}
                                  for row in records['flows']])
    export_path = output_dir / f'export-{export_id}.json'
    write_json(export_path, dict(summary, review=review))
    return dict(summary, workbook=str(workbook.resolve()), export=str(export_path.resolve()))


def main(argv=None):
    parser = argparse.ArgumentParser(description='按篇准备证据，整理抽取结果并导出规范 Excel。')
    commands = parser.add_subparsers(dest='command', required=True)
    prepare = commands.add_parser('prepare', help='读取第一阶段的任务，生成 PDF 页证据')
    prepare.add_argument('--manifest', type=Path, required=True)
    prepare.add_argument('--runs-dir', type=Path, default=PROJECT_DIR / 'runs')
    prepare.add_argument('--document-id', action='append', default=[])
    prepare.add_argument('--mode', choices=('both', 'lci', 'assumptions'), default='both')
    prepare.add_argument('--backend', choices=('auto', 'host', 'pymupdf4llm', 'pymupdf-first'), default='pymupdf4llm')
    prepare.add_argument('--host-pages', type=Path)
    prepare.add_argument('--mineru-dir', type=Path, help='并行 MinerU 任务的结果目录')
    pages = commands.add_parser('pages', help='按文献、文件及物理页读取资料')
    pages.add_argument('--job', type=Path, required=True)
    pages.add_argument('--document-id', required=True)
    pages.add_argument('--source-file-id')
    pages.add_argument('--page', type=int, action='append', default=[])
    pages.add_argument('--find', action='append', default=[])
    tables = commands.add_parser('tables', help='列出本地表题与 MinerU 独有表，或按表键提取材料')
    tables.add_argument('--job', type=Path, required=True)
    tables.add_argument('--document-id', required=True)
    tables.add_argument('--source-file-id')
    tables.add_argument('--table-key', action='append', default=[])
    tables.add_argument('--mineru-key', action='append', default=[])
    tables.add_argument('--output', type=Path, help='将表格材料写入 JSON 文件')
    export = commands.add_parser('export', help='按经宿主复核的草稿生成建模假设和 LCI 工作表（支持免 --job 直出）')
    export.add_argument('--job', type=Path)
    export.add_argument('--draft', type=Path, action='append', default=[])
    export.add_argument('--runs-dir', type=Path, default=PROJECT_DIR / 'runs')
    export.add_argument('--mode', choices=('both', 'lci', 'assumptions'), default='both')
    export.add_argument('--all-documents', action='store_true')
    args = parser.parse_args(argv)
    try:
        if args.command == 'prepare':
            job = prepare_job(args.manifest, args.runs_dir, mode=args.mode, backend=args.backend,
                              selected=args.document_id, host_pages=read_json(args.host_pages)
                              if args.host_pages else None, mineru_dir=args.mineru_dir)
            print(json.dumps({'job': str(job)}, ensure_ascii=False))
        elif args.command == 'pages':
            show_pages(read_job(args.job), args.document_id, args.source_file_id, args.page, args.find)
        elif args.command == 'tables':
            material = table_material(
                read_job(args.job), args.document_id, args.source_file_id,
                args.table_key, args.mineru_key,
            )
            if args.output:
                write_json(args.output, material)
                material = {'output': str(args.output.resolve())}
            print(json.dumps(material, ensure_ascii=False))
        else:
            print(json.dumps(publish(
                args.job, args.draft, runs_dir=args.runs_dir, mode=args.mode,
                all_documents=args.all_documents,
            ), ensure_ascii=False))
    except (OSError, ValueError, KeyError, RuntimeError) as error:
        parser.error(str(error))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
