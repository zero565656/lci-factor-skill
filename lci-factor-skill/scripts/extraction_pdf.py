"""Build physically page-scoped evidence from a registered PDF using PyMuPDF4LLM."""

from collections import Counter
from pathlib import Path
import re


STATUSES = {'ok', 'empty', 'image_only', 'needs_review'}
DEFAULT_REASONS = {
    'empty': 'page_has_no_extractable_text',
    'image_only': 'image_page_needs_visual_review',
    'needs_review': 'page_requires_review',
}
PRINTED_PAGE_NUMBER = re.compile(r'(?:page\s+)?\d+(?:\s+of\s+\d+)?', re.IGNORECASE)
PRINTED_PAGE_LABEL = re.compile(r'page\s+(\d+)(?:\s+of\s+\d+)?', re.IGNORECASE)
WATERMARK_LINE = re.compile(
    r'downloaded\s+(?:from|via)\s+https?://|'
    r'see\s+the\s+terms\s+and\s+conditions|'
    r'wiley\s+online\s+library\s+for\s+rules\s+of\s+use|'
    r'oa\s+articles\s+are\s+governed\s+by|'
    r'applicable\s+creative\s+commons\s+license',
    re.IGNORECASE,
)
TABLE_RULE_LINE = re.compile(r'^[\s|:\-–—]+$')


class ParseError(Exception):
    """A parser could not produce a reliable page representation."""


def _page_count(path):
    try:
        import pymupdf

        with pymupdf.open(path) as document:
            if document.is_pdf and not document.needs_pass and document.page_count > 0:
                return document.page_count
    except (ImportError, ValueError, RuntimeError, OSError):
        pass
    return None


def _page(page, text='', *, page_label=None, status='ok', reason=None, has_images=None,
          has_replacement_chars=False):
    record = {
        'page': page,
        'page_label': page_label,
        'text': text,
        'status': status,
        'reason': reason or DEFAULT_REASONS.get(status),
        'has_images': has_images,
    }
    if has_replacement_chars:
        record['has_replacement_chars'] = True
    return record


def _clean_line(line):
    text = re.sub(r'<br\s*/?>', ' ', line, flags=re.IGNORECASE)
    text = re.sub(r'</?(?:u|b|i|em|strong|sup|sub|span)[^>]*>', '', text, flags=re.IGNORECASE)
    text = re.sub(r'[#*_>|`]+', ' ', text)
    text = ' '.join(text.casefold().split())
    if not text or TABLE_RULE_LINE.fullmatch(text):
        return ''
    return text


def _clean_lines(text):
    return [cleaned for line in text.splitlines() if (cleaned := _clean_line(line))]


def _running_lines(texts):
    occurrences = Counter()
    for text in texts:
        lines = _clean_lines(text)
        occurrences.update(set(lines[:3] + lines[-3:]))
    return {line for line, count in occurrences.items() if count >= 3}


def _is_noise_line(line, running_lines):
    return bool(line in running_lines or PRINTED_PAGE_NUMBER.fullmatch(line)
                or WATERMARK_LINE.search(line))


def _printed_label(text):
    lines = _clean_lines(text)
    labels = {match[1] for line in lines[:3] + lines[-3:]
              if (match := PRINTED_PAGE_LABEL.fullmatch(line))}
    return labels.pop() if len(labels) == 1 else None


def _replacement_stats(text):
    non_ws = re.sub(r'\s+', '', text)
    cid_matches = re.findall(r'\(cid:\d+\)', non_ws)
    fffd_count = non_ws.count('\ufffd')
    has_repl = bool(fffd_count or cid_matches)
    if not non_ws:
        return has_repl, False
    corrupted_chars = fffd_count + sum(len(match) for match in cid_matches)
    return has_repl, (corrupted_chars / len(non_ws)) >= 0.30


def _page_status(text, has_images):
    body = text.strip()
    cleaned = _clean_lines(body)
    if not body or not cleaned or (has_images and len(cleaned) == 1
                                   and PRINTED_PAGE_NUMBER.fullmatch(cleaned[0])):
        return 'image_only' if has_images else 'empty'
    _, garbled = _replacement_stats(body)
    if garbled:
        return 'needs_review'
    return 'ok'


def _classify_pymupdf_page(md_text, src_text, has_images, running_lines):
    has_repl_md, garbled_md = _replacement_stats(md_text)
    md_lines = _clean_lines(md_text)
    src_lines = _clean_lines(src_text)

    if not md_lines and not src_lines:
        return ('image_only' if has_images else 'empty'), None, has_repl_md
    if has_images and len(md_lines) <= 1 and len(src_lines) <= 1:
        only_line = (md_lines or src_lines)[0]
        if PRINTED_PAGE_NUMBER.fullmatch(only_line):
            return 'image_only', None, has_repl_md
    if not md_lines:
        if has_images:
            return 'needs_review', 'pymupdf4llm_text_loss_on_image_page', has_repl_md
        return 'empty', None, has_repl_md
    if garbled_md:
        return 'needs_review', 'garbled_replacement_chars', True
    if has_images:
        md_eff = [line for line in md_lines if not _is_noise_line(line, running_lines)]
        src_eff = [line for line in src_lines if not _is_noise_line(line, running_lines)]
        md_chars = sum(len(line) for line in md_eff)
        src_chars = sum(len(line) for line in src_eff)
        if src_chars > 0 and md_chars < 150 and md_chars < 0.30 * src_chars:
            return 'needs_review', 'pymupdf4llm_text_loss_on_image_page', has_repl_md
        if md_chars < 80 or (len(md_eff) <= 2 and md_chars < 160):
            return 'needs_review', 'image_content_with_only_running_text', has_repl_md
    return 'ok', None, has_repl_md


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
            if len(chunks) >= 3:
                running_lines |= _running_lines([chunk.get('text', '') for chunk in chunks])
            parsed = []
            for number, chunk in zip(numbers, chunks):
                metadata = chunk.get('metadata', {})
                if metadata.get('page_number', number) != number:
                    raise ParseError('pymupdf4llm_physical_page_mismatch')
                source = document[number - 1]
                has_images = bool(source.get_image_info())
                text = chunk['text'].strip('\r\n')
                status, reason, has_repl = _classify_pymupdf_page(
                    text, source_text[number - 1], has_images, running_lines,
                )
                if status in {'empty', 'image_only'}:
                    text = ''
                label = source.get_label() or _printed_label(source_text[number - 1])
                parsed.append(_page(
                    number, text, page_label=label, status=status, reason=reason,
                    has_images=has_images, has_replacement_chars=has_repl,
                ))
    except ParseError:
        raise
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
    """Parse a PDF locally via PyMuPDF4LLM (no OCR, no Poppler), or merge explicit host_pages."""
    if backend not in {'auto', 'host', 'pymupdf4llm', 'pymupdf-first'}:
        raise ValueError('PDF parser must be auto, host, pymupdf4llm, or pymupdf-first')
    path = Path(path).resolve()
    try:
        with path.open('rb') as source:
            if b'%PDF-' not in source.read(1024):
                raise ParseError('invalid_pdf_signature')
    except OSError:
        return _result('pymupdf4llm', [], [{'page': None, 'reason': 'pdf_file_unavailable'}])
    except ParseError as error:
        return _result('pymupdf4llm', [], [{'page': None, 'reason': str(error)}])

    if host_pages is None or backend in {'pymupdf4llm', 'pymupdf-first'}:
        try:
            return _result('pymupdf4llm', _pymupdf_pages(path), [])
        except ParseError as error:
            return _result('pymupdf4llm', [], [{'page': None, 'reason': str(error)}])

    issues = []
    count = _page_count(path)
    try:
        pages, issues = _host_capture(host_pages, count)
    except ParseError as error:
        pages = []
        issues.append({'page': None, 'reason': str(error)})

    pending = [page['page'] for page in pages if page['status'] != 'ok']
    if backend == 'host' or (pages and not pending):
        return _result('host', pages, issues)
    try:
        replacement = _pymupdf_pages(path, pages=pending if pages else None)
    except ParseError as error:
        return _result('host', pages, [*issues, {'page': None, 'reason': str(error)}])
    if not pages:
        return _result('pymupdf4llm', replacement, [], [page['page'] for page in replacement])

    candidates = {page['page']: page for page in replacement}
    recovered = []
    for index, original in enumerate(pages):
        original['backend'] = 'host'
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
    return _result('host+pymupdf4llm' if recovered else 'host', pages, issues, recovered)
