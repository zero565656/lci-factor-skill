"""Obtain a hash-bound MinerU Markdown supplement for registered PDFs."""

import argparse
import json
from pathlib import Path
import re
from uuid import uuid4


ORIGINS = ('legacy_cache', 'flash')
FLASH_MAX_BYTES = 10 * 1024 * 1024
FLASH_MAX_PAGES = 20
FAILURE_REASONS = {
    'cache_miss', 'mineru_sdk_unavailable', 'mineru_failed',
    'mineru_incomplete', 'mineru_empty_result', 'mineru_flash_limit_exceeded',
}


def valid_sha256(value):
    return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value) is not None


def nonempty_text(value):
    return isinstance(value, str) and bool(value.strip())


def load_mineru_result(folder, sha256):
    """Read a sidecar for exactly this PDF and reject corrupt or foreign records."""
    if not valid_sha256(sha256):
        raise ValueError('mineru_result_invalid')
    path = Path(folder) / f'{sha256}.json'
    try:
        result = json.loads(path.read_text(encoding='utf-8-sig'))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise ValueError('mineru_result_invalid') from None
    if not isinstance(result, dict) or result.get('sha256') != sha256:
        raise ValueError('mineru_result_invalid')
    origin = result.get('origin')
    if origin not in ORIGINS:
        raise ValueError('mineru_result_invalid')
    if result.get('status') == 'ok' and nonempty_text(markdown := result.get('markdown')):
        return dict(sha256=sha256, status='ok', origin=origin, markdown=markdown)
    if result.get('status') == 'failed' and isinstance(reason := result.get('reason'), str):
        if reason in FAILURE_REASONS:
            return dict(sha256=sha256, status='failed', origin=origin, reason=reason)
    raise ValueError('mineru_result_invalid')


def read_legacy_cache(cache_dir, wanted):
    markdown_by_sha = {}
    if cache_dir is None:
        return markdown_by_sha
    for metadata_path in sorted(cache_dir.glob('*/run.json')):
        try:
            record = json.loads(metadata_path.read_text(encoding='utf-8-sig'))
            sha256 = record.get('sha256') if isinstance(record, dict) else None
            if not valid_sha256(sha256) or sha256 not in wanted or sha256 in markdown_by_sha:
                continue
            markdown = metadata_path.with_name('mineru.md').read_text(encoding='utf-8-sig')
        except (OSError, ValueError):
            continue
        if nonempty_text(markdown):
            markdown_by_sha[sha256] = markdown
    return markdown_by_sha


def _flash_limit_exceeded(path: Path) -> bool:
    try:
        if path.stat().st_size > FLASH_MAX_BYTES:
            return True
    except OSError:
        return False
    try:
        import pymupdf

        with pymupdf.open(path) as document:
            if document.is_pdf and not document.needs_pass and document.page_count > FLASH_MAX_PAGES:
                return True
    except Exception:
        pass
    return False


def flash_markdown(path):
    if _flash_limit_exceeded(Path(path)):
        return None, 'mineru_flash_limit_exceeded'
    try:
        try:
            from mineru import MinerU
        except ImportError:
            return None, 'mineru_sdk_unavailable'
        with MinerU() as client:
            result = client.flash_extract(str(path), timeout=300)
        if result.state != 'done':
            return None, 'mineru_incomplete'
        markdown = result.markdown
    except Exception:
        return None, 'mineru_failed'
    if not nonempty_text(markdown):
        return None, 'mineru_empty_result'
    return markdown, None


def write_result(folder, result):
    path = folder / f"{result['sha256']}.json"
    pending = folder / f'.{path.name}.{uuid4().hex}.tmp'
    try:
        pending.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n',
                           encoding='utf-8')
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)


def run_mineru(manifest_path, output_dir, *, selected=(), cache_dir=None, cache_only=False):
    from extraction import read_manifest, verified_source_path

    manifest_path = manifest_path.resolve()
    _, documents, files = read_manifest(manifest_path, selected)
    sources = [source for source in files if source.get('document_id') in documents
               and source.get('format') == 'pdf']
    wanted = {source['sha256'] for source in sources if valid_sha256(source.get('sha256'))}
    historical = read_legacy_cache(cache_dir, wanted)
    output_dir.mkdir(parents=True, exist_ok=True)

    results = []
    for source in sources:
        sha256 = source.get('sha256')
        item = {key: source.get(key) for key in ('document_id', 'source_file_id', 'sha256')}
        try:
            path = verified_source_path(manifest_path.parent, source)
            if not valid_sha256(sha256):
                raise ValueError('invalid_sha256')
            with path.open('rb') as stream:
                if b'%PDF-' not in stream.read(1024):
                    raise ValueError('invalid_pdf_signature')
        except (OSError, ValueError):
            results.append(dict(item, status='failed', reason='source_unavailable'))
            continue

        try:
            existing = load_mineru_result(output_dir, sha256)
        except ValueError:
            existing = None
        if existing and existing['status'] == 'ok':
            result = existing
        else:
            markdown, reason, origin = historical.get(sha256), None, 'legacy_cache'
            if markdown is None:
                if cache_only:
                    reason = 'cache_miss'
                else:
                    origin = 'flash'
                    markdown, reason = flash_markdown(path)
            if reason:
                result = dict(sha256=sha256, status='failed', origin=origin, reason=reason)
            else:
                result = dict(sha256=sha256, status='ok', origin=origin, markdown=markdown)
            try:
                write_result(output_dir, result)
            except OSError:
                results.append(dict(item, status='failed', reason='sidecar_unavailable'))
                continue
        results.append(dict(item, **{key: value for key, value in result.items()
                                    if key not in ('markdown', 'sha256')}))
    ok = sum(item['status'] == 'ok' for item in results)
    return dict(ok=ok, failed=len(results) - ok, results=results)


def main(argv=None):
    parser = argparse.ArgumentParser(description='为已登记的 PDF 准备 MinerU 辅助解析。')
    parser.add_argument('--manifest', type=Path, required=True)
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--document-id', action='append', default=[])
    parser.add_argument('--cache-dir', type=Path, help='历史 LCI 双解析的 papers 目录。')
    parser.add_argument('--cache-only', action='store_true', help='只读取本地缓存。')
    args = parser.parse_args(argv)
    try:
        result = run_mineru(args.manifest, args.output_dir, selected=args.document_id,
                            cache_dir=args.cache_dir, cache_only=args.cache_only)
    except (OSError, ValueError, KeyError, TypeError):
        parser.exit(2, 'MinerU 任务失败，请核对文献登记和输出位置。\n')
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result['ok'] and result['failed'] == 0 else 1


if __name__ == '__main__':
    raise SystemExit(main())
