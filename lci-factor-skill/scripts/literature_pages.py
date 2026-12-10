"""Read public article metadata and links from identity-checked landing pages."""

from collections import defaultdict
import http.client
from http.cookiejar import CookieJar
from html.parser import HTMLParser
from pathlib import PurePosixPath
from time import monotonic
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPCookieProcessor, Request, build_opener

from literature_files import (
    AcquisitionError, SUPPLEMENT, _FastProxyHandler, _PublicRedirectHandler,
    _check_public_url, _http_error, _normal_title, request_url, safe_source_url,
)
from openalex import normalize_doi


ATTACHMENT_EXTENSIONS = {'.pdf', '.xlsx', '.xls', '.csv', '.tsv', '.docx', '.zip', '.xml'}
ATTACHMENT_HINT = re.compile(
    r'supplement|supporting.?information|additional files?|source data|'
    r'suppinfo|\bESM\b|\bSI\s*\d+\b|(?:^|[/_.-])mmc\d|补充|附录|附件|附表', re.I,
)
REPO_HOST = re.compile(r'zenodo\.org|figshare\.com|datadryad\.org', re.I)
REFERENCES_HEADING = re.compile(r'\b(?:references|bibliography)\b|参考文献', re.I)


def _same_site(host_a: str, host_b: str) -> bool:
    a, b = host_a.lower().rstrip('.'), host_b.lower().rstrip('.')
    if not a or not b:
        return False
    if a == b:
        return True
    parts_a, parts_b = a.split('.'), b.split('.')
    return len(parts_a) >= 2 and len(parts_b) >= 2 and parts_a[-2:] == parts_b[-2:]


class ArticlePage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.metadata = defaultdict(list)
        self.links = []
        self.href = None
        self.label = []
        self.heading = None
        self.section = ''
        self.in_references = False
        self.in_h1 = False
        self.h1_parts = []
        self.in_title = False
        self.title_parts = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'meta' and attrs.get('content'):
            self.metadata[(attrs.get('name') or attrs.get('property') or '').casefold()].append(
                attrs['content'].strip())
        elif tag == 'a':
            self.href, self.label = attrs.get('href'), [attrs.get('title') or '']
        elif tag == 'h1' and not self.h1_parts:
            self.in_h1 = True
        elif tag == 'title' and not self.title_parts:
            self.in_title = True
        elif tag in ('h2', 'h3', 'h4', 'h5'):
            self.heading = []

    def handle_data(self, data):
        if self.href and data.strip():
            self.label.append(data.strip())
        if self.heading is not None and data.strip():
            self.heading.append(data.strip())
        if self.in_h1 and data.strip():
            self.h1_parts.append(data.strip())
        if self.in_title and data.strip():
            self.title_parts.append(data.strip())

    def handle_endtag(self, tag):
        if tag == 'a' and self.href:
            self.links.append((self.href, ' '.join(' '.join(self.label).split()), self.section, self.in_references))
            self.href = None
        elif tag == 'h1' and self.in_h1:
            self.in_h1 = False
        elif tag == 'title' and self.in_title:
            self.in_title = False
        elif tag in ('h2', 'h3', 'h4', 'h5') and self.heading is not None:
            self.section, self.heading = ' '.join(' '.join(self.heading).split()), None
            if REFERENCES_HEADING.search(self.section):
                self.in_references = True
            elif self.section:
                self.in_references = False

    def first(self, *keys):
        return next((self.metadata[key][0] for key in keys if self.metadata.get(key)), None)

    @property
    def h1_text(self):
        return ' '.join(self.h1_parts).strip() or None

    @property
    def title_text(self):
        return ' '.join(self.title_parts).strip() or None


def read_page(url):
    _check_public_url(url)
    request = Request(request_url(url), headers={'User-Agent': 'lci-factor-skill/1.0',
                                    'Accept': 'text/html,application/xhtml+xml,*/*;q=0.1'})
    timeout = 10
    deadline = monotonic() + 2 * timeout
    try:
        with build_opener(
            _FastProxyHandler(), HTTPCookieProcessor(CookieJar()), _PublicRedirectHandler(),
        ).open(request, timeout=timeout) as response:
            final_url = response.geturl()
            mime = response.headers.get_content_type()
            if mime in ('application/pdf', 'application/x-pdf') or (
                    mime == 'application/octet-stream' and response.read(5) == b'%PDF-'):
                return {'url': final_url, 'pdf_urls': [final_url], 'direct': True}
            if mime not in ('text/html', 'application/xhtml+xml'):
                raise AcquisitionError('metadata_only', 'landing_response_is_not_article_html')
            maximum = 6 * 1024 * 1024
            body = bytearray()
            read = getattr(response, 'read1', response.read)
            for chunk in iter(lambda: read(64 * 1024), b''):
                body.extend(chunk)
                if len(body) > maximum:
                    raise AcquisitionError('failed', 'article_page_too_large')
                if monotonic() > deadline:
                    raise AcquisitionError('failed', 'article_page_timed_out')
            try:
                html = body.decode(response.headers.get_content_charset() or 'utf-8', errors='replace')
            except LookupError:
                html = body.decode('utf-8', errors='replace')
    except HTTPError as error:
        error.close()
        raise _http_error(error.code) from None
    except (OSError, URLError, http.client.HTTPException, UnicodeError):
        raise AcquisitionError('failed', 'article_page_connection_failed') from None
    return parse_page(html, final_url)


def parse_page(html, url):
    parser = ArticlePage()
    parser.feed(html)
    title = (parser.first('citation_title', 'dc.title', 'dc.title.alternative', 'og:title')
             or parser.h1_text or parser.title_text)
    doi = parser.first('citation_doi', 'dc.identifier.doi', 'prism.doi')
    try:
        doi = normalize_doi(doi) if doi else None
    except ValueError:
        doi = None

    def absolute(value):
        return urljoin(url, value.strip())

    page_parsed = urlsplit(url)
    page_base = page_parsed._replace(fragment='')
    page_host = page_parsed.hostname or ''
    pdfs = [absolute(link) for link in parser.metadata.get('citation_pdf_url', [])]
    attachments, clues, seen_clues = {}, [], set()

    def add_clue(link, text):
        clean = ' '.join((text or '').split())
        if not clean:
            return
        key = (safe_source_url(link) or link, clean)
        if key not in seen_clues:
            seen_clues.add(key)
            clues.append({'url': link, 'label': clean})

    for href, label, section, in_references in parser.links:
        link = absolute(href)
        parsed = urlsplit(link)
        if parsed.scheme not in ('http', 'https'):
            continue
        same_page_anchor = href.strip().startswith('#') or parsed._replace(fragment='') == page_base
        suffix = PurePosixPath(parsed.path).suffix.lower()
        repo_direct_file = (bool(REPO_HOST.search(parsed.netloc)) and suffix in ATTACHMENT_EXTENSIONS
                            and ('/files/' in parsed.path.lower() or '/ndownloader/' in parsed.path.lower()))
        hint = ATTACHMENT_HINT.search(f'{parsed.path} {label}')
        section_hint = ATTACHMENT_HINT.search(section)
        if repo_direct_file or hint or section_hint and suffix in ATTACHMENT_EXTENSIONS:
            filelike = repo_direct_file or suffix in ATTACHMENT_EXTENSIONS or (
                bool(re.search(r'\b(download|下载)\b', label, re.I)) and not same_page_anchor)
            if filelike and not same_page_anchor:
                attachments.setdefault(link, label or section)
            elif label and not same_page_anchor:
                add_clue(link, label)
        elif (suffix == '.pdf' and not in_references and _same_site(parsed.hostname or '', page_host)
              and re.search(r'\bpdf\b|全文|下载', label, re.I)):
            pdfs.append(link)
        elif re.search(r'zenodo\.org|figshare\.com|datadryad\.org|doi\.org', parsed.netloc, re.I) and (
                re.search(r'data availability|数据可用性|supplement|supporting', section, re.I)
                or re.search(r'zenodo|figshare|dataset|数据集', label, re.I)):
            if not same_page_anchor:
                add_clue(link, label or section)
    dated = parser.first('citation_publication_date', 'citation_date', 'dc.date', 'article:published_time') or ''
    year = re.search(r'\b(?:19|20)\d{2}\b', dated)
    language = parser.first('citation_language', 'dc.language')
    return {
        'url': url, 'title': title, 'doi': doi,
        'authors': parser.metadata.get('citation_author') or parser.metadata.get('dc.creator', []),
        'year': int(year[0]) if year else None,
        'journal': parser.first('citation_journal_title', 'prism.publicationname'),
        'language': language,
        'abstract': parser.first('citation_abstract', 'dc.description.abstract'),
        'abstract_snippet': parser.first('og:description', 'description') if title else None,
        'pdf_urls': list(dict.fromkeys(pdfs)),
        'supplements': [{'url': link, 'label': label} for link, label in attachments.items()],
        'supplement_clues': clues,
        'mentions_supplement': bool(attachments or clues or SUPPLEMENT.search(
            parser.first('citation_abstract', 'og:description') or '')),
        'direct': False,
    }


def page_matches(document, page):
    if document.get('doi') and page.get('doi'):
        return document['doi'] == page['doi']
    title = _normal_title(document.get('title') or '')
    if not title or title != _normal_title(page.get('title') or ''):
        return False
    authors, page_authors = document.get('authors') or [], page.get('authors') or []
    if authors and page_authors and _normal_title(authors[0]) != _normal_title(page_authors[0]):
        # Different transliterations alone are inconclusive. An explicit DOI match takes precedence.
        return False
    return not (document.get('year') and page.get('year') and document['year'] != page['year'])

