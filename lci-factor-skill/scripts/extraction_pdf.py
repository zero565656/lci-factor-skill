"""Build physically page-scoped evidence from a registered PDF."""

from collections import Counter
import os
from pathlib import Path
import re
import shutil
import subprocess


STATUSES = {'ok', 'empty', 'image_only', 'needs_review'}
DEFAULT_REASONS = {
    'empty': 'page_has_no_extractable_text',
    'image_only': 'image_page_needs_visual_review',
    'needs_review': 'page_requires_review',
}
TEXT_TIMEOUT = 90
PRINTED_PAGE_NUMBER = re.compile(r'(?:page\s+)?\d+(?:\s+of\s+\d+)?', re.IGNORECASE)
PRINTED_PAGE_LABEL = re.compile(r'page\s+(\d+)(?:\s+of\s+\d+)?', re.IGNORECASE)


class ParseError(Exception):
    """A parser could not produce a reliable page representation."""


def _tool(name, *arguments):
    executable = shutil.which(name)
    if not executable:
        raise ParseError(f'{name}_unavailable')
    try:
        result = subprocess.run([executable, *map(str, arguments)], capture_output=True,
                                timeout=TEXT_TIMEOUT, check=False,
                                env=dict(os.environ, LC_ALL='C'))
    except subprocess.TimeoutExpired:
        raise ParseError(f'{name}_timeout') from None
    except OSError:
        raise ParseError(f'{name}_unavailable') from None
    if result.returncode:
        raise ParseError(f'{name}_could_not_read_pdf')
    return result.stdout.decode('utf-8', errors='replace')


def _page_count(path):
    try:
        match = re.search(r'^Pages:\s*(\d+)', _tool('pdfinfo', path), re.MULTILINE)
        if match and int(match[1]) > 0:
            return int(match[1])
    except ParseError:
        pass
    try:
        import pymupdf

        with pymupdf.open(path) as document:
            if document.is_pdf and not document.needs_pass and document.page_count > 0:
                return document.page_count
    except (ImportError, ValueError, RuntimeError, OSError):
        pass
    return None


def _page(page, text='', *, page_label=None, status='ok', reason=None, has_images=None):
    return {'page': page, 'page_label': page_label, 'text': text, 'status': status,
            'reason': reason or DEFAULT_REASONS.get(status), 'has_images': has_images}


def _page_status(text, has_images):
    body = text.strip()
    if not body or (has_images and PRINTED_PAGE_NUMBER.fullmatch(body)):
        return 'image_only' if has_images else 'empty'
    if '\ufffd' in body or re.search(r'\(cid:\d+\)', body):
        return 'needs_review'
    return 'ok'


def _lines(text):
    return [' '.join(line.casefold().split()) for line in text.splitlines() if line.strip()]


def _running_lines(texts):
    occurrences = Counter()
    for text in texts:
        lines = _lines(text)
        occurrences.update(set(lines[:3] + lines[-3:]))
    return {line for line, count in occurrences.items() if count >= 3}


def _printed_label(text):
    lines = _lines(text)
    labels = {match[1] for line in lines[:3] + lines[-3:]
              if (match := PRINTED_PAGE_LABEL.fullmatch(line))}
    return labels.pop() if len(labels) == 1 else None


def _classify_page(text, has_images, running_lines):
    status = _page_status(text, has_images)
    if status == 'ok' and has_images:
        lines = _lines(text)
        if len(lines) <= 5 and all(line in running_lines or PRINTED_PAGE_NUMBER.fullmatch(line)
                                   for line in lines):
            return 'needs_review', 'image_content_with_only_running_text'
    return status, None


def _image_pages(path):
    try:
        listing = _tool('pdfimages', '-list', path)
    except ParseError:
        return None
    return {int(match) for match in re.findall(r'^\s*(\d+)\s+\d+\s+image\s+', listing, re.MULTILINE)}


def _poppler_pages(path, page_count):
    chunks = _tool('pdftotext', '-layout', '-enc', 'UTF-8', path, '-').split('\f')
    if chunks and not chunks[-1]:
        chunks.pop()
    if not chunks or (page_count is not None and len(chunks) != page_count):
        raise ParseError('poppler_physical_page_count_mismatch')
    image_pages = _image_pages(path)
    running_lines = _running_lines(chunks)
    pages = []
    for number, chunk in enumerate(chunks, 1):
        text = chunk.strip('\r\n')
        has_images = number in image_pages if image_pages is not None else None
        status, reason = _classify_page(text, has_images, running_lines)
        pages.append(_page(number, text, page_label=_printed_label(text), status=status,
                           reason=reason, has_images=has_images))
    return pages


def _pymupdf_pages(path, *, pages=None):
    try:
        import pymupdf
        import pymupdf4llm
    except ImportError:
        raise ParseError('pymupdf4llm_unavailable') from None
    try:
        with pymupdf.open(path) as document:
            if not document.is_pdf or document.needs_pass or document.page_count < 1:
                raise ParseError('pymupdf4llm_could_not_read_pdf')
            numbers = list(range(1, document.page_count + 1)) if pages is None else pages
            requested = [number - 1 for number in numbers]
            chunks = pymupdf4llm.to_markdown(document, pages=requested, page_chunks=True,
                                             use_ocr=False, show_progress=False)
            if not isinstance(chunks, list) or len(chunks) != len(numbers):
                raise ParseError('pymupdf4llm_physical_page_count_mismatch')
            source_text = [source.get_text() for source in document]
            running_lines = _running_lines(source_text)
            parsed = []
            for number, chunk in zip(numbers, chunks):
                metadata = chunk.get('metadata', {})
                if metadata.get('page_number', number) != number:
                    raise ParseError('pymupdf4llm_physical_page_mismatch')
                source = document[number - 1]
                has_images = bool(source.get_image_info())
                text = chunk['text'].strip('\r\n')
                status, reason = _classify_page(source_text[number - 1], has_images, running_lines)
                if status == 'ok':
                    status = _page_status(text, has_images)
                if status in {'empty', 'image_only'}:
                    text = ''
                label = source.get_label() or _printed_label(source_text[number - 1])
                parsed.append(_page(number, text, page_label=label,
                                    status=status, reason=reason, has_images=has_images))
    except (ValueError, TypeError, AttributeError, IndexError, KeyError, RuntimeError, OSError):
        raise ParseError('pymupdf4llm_could_not_read_pdf') from None
    return parsed


def _host_capture(host_pages, page_count):
    if page_count is None:
        raise ParseError('host_capture_pdf_page_count_unavailable')
    candidates = {}
    duplicates = set()
    issues = []
    for entry in host_pages:
        number = entry.get('page') if isinstance(entry, dict) else None
        if not isinstance(number, int) or isinstance(number, bool) or number < 1:
            issues.append({'page': None, 'reason': 'invalid_host_page_number'})
            continue
        if number > page_count:
            issues.append({'page': number, 'reason': 'host_page_outside_pdf'})
            continue
        if number in candidates:
            duplicates.add(number)
        candidates[number] = entry

    pages = []
    for number in range(1, page_count + 1):
        if number in duplicates or number not in candidates:
            reason = 'duplicate_host_page' if number in duplicates else 'host_page_missing'
            pages.append(_page(number, status='needs_review', reason=reason))
            continue
        entry = candidates[number]
        text = entry.get('text', '')
        has_images = entry.get('has_images')
        if not isinstance(text, str):
            pages.append(_page(number, status='needs_review', reason='invalid_host_page_text'))
            continue
        label = entry.get('page_label')
        status = entry.get('status') or _page_status(text, has_images)
        reason = entry.get('reason')
        if not isinstance(status, str) or status not in STATUSES:
            status, reason = 'needs_review', 'invalid_host_page_status'
        if status == 'ok' and not text.strip():
            status = _page_status(text, has_images)
        if status in {'empty', 'image_only'}:
            text = ''
        pages.append(_page(number, text.strip('\r\n'), page_label=label if isinstance(label, str) else None,
                           status=status, reason=reason if isinstance(reason, str) else None,
                           has_images=has_images if isinstance(has_images, bool) else None))
    return pages, issues


def _result(name, pages, issues, fallback_pages=None):
    all_issues = [*issues]
    for page in pages:
        page.setdefault('backend', name)
        if page['status'] != 'ok':
            all_issues.append({'page': page['page'], 'reason': page['reason']})
    return {'backend': name, 'pages': pages, 'issues': all_issues,
            'fallback_pages': fallback_pages or []}


def parse_pdf(path: Path, *, backend: str = 'auto', host_pages: list[dict] | None = None) -> dict:
    """Use native page captures, Poppler host text, or local PyMuPDF4LLM without OCR."""
    if backend not in {'auto', 'host', 'pymupdf4llm'}:
        raise ValueError('PDF parser must be auto, host, or pymupdf4llm')
    path = Path(path).resolve()
    try:
        with path.open('rb') as source:
            if b'%PDF-' not in source.read(1024):
                raise ParseError('invalid_pdf_signature')
    except OSError:
        return _result(backend, [], [{'page': None, 'reason': 'pdf_file_unavailable'}])
    except ParseError as error:
        return _result(backend, [], [{'page': None, 'reason': str(error)}])

    if backend == 'pymupdf4llm':
        try:
            return _result(backend, _pymupdf_pages(path), [])
        except ParseError as error:
            return _result(backend, [], [{'page': None, 'reason': str(error)}])

    name = 'host' if host_pages is not None else 'poppler'
    issues = []
    count = _page_count(path)
    try:
        if host_pages is not None:
            pages, issues = _host_capture(host_pages, count)
        else:
            pages = _poppler_pages(path, count)
    except ParseError as error:
        pages = []
        issues.append({'page': None, 'reason': str(error)})

    pending = [page['page'] for page in pages if page['status'] != 'ok']
    if backend == 'host' or (pages and not pending):
        return _result(name, pages, issues)
    try:
        replacement = _pymupdf_pages(path, pages=pending if pages else None)
    except ParseError as error:
        return _result(name, pages, [*issues, {'page': None, 'reason': str(error)}])
    if not pages:
        return _result('pymupdf4llm', replacement, [], [page['page'] for page in replacement])

    candidates = {page['page']: page for page in replacement}
    recovered = []
    for index, original in enumerate(pages):
        original['backend'] = name
        candidate = candidates.get(original['page'])
        if not candidate:
            continue
        better_text = candidate['status'] == 'ok' and candidate['text'].strip() != original['text'].strip()
        confirmed_image = original['status'] == 'empty' and candidate['status'] == 'image_only'
        missing_capture = original['reason'] in {'host_page_missing', 'duplicate_host_page',
                                                'invalid_host_page_text'}
        if better_text or confirmed_image or missing_capture:
            candidate['backend'] = 'pymupdf4llm'
            candidate['page_label'] = candidate.get('page_label') or original.get('page_label')
            pages[index] = candidate
            recovered.append(original['page'])
    return _result(f'{name}+pymupdf4llm' if recovered else name, pages, issues, recovered)
