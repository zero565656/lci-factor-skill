"""Acquire and validate article files before publishing them to a task directory."""

import csv
import hashlib
import http.client
from html import unescape
from html.parser import HTMLParser
import ipaddress
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import tempfile
import time
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener, getproxies, proxy_bypass
from xml.etree import ElementTree
import zipfile


MAX_FILE_BYTES = 80 * 1024 * 1024
TIMEOUT_SECONDS = 20
ELSEVIER_HOST = "api.elsevier.com"
SOURCE_MIME = {
    "application/pdf": "pdf",
    "application/x-pdf": "pdf",
    "application/xml": "xml",
    "text/xml": "xml",
    "text/html": "html",
    "application/xhtml+xml": "html",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "application/vnd.ms-excel": "xls",
    "text/csv": "csv",
    "text/tab-separated-values": "tsv",
}
DOI_LINE = re.compile(
    r"(?im)^\s*(?:(?:doi\s*:\s*)|(?:https?://)?(?:dx\.)?doi\.org/)?"
    r"(10\.\d{4,9}/[^\s<>]+)"
)
SUPPLEMENT = re.compile(
    r"\b(?:supplement(?:ary|al) (?:materials?|information|data|files?|tables?)|"
    r"supporting information|online appendix|appendix [a-z][.:]? data)\b|补充材料|附录数据",
    re.IGNORECASE,
)


class AcquisitionError(Exception):
    def __init__(self, status: str, reason: str):
        super().__init__(reason)
        self.status = status
        self.reason = reason


def elsevier_url(doi: str) -> str:
    return f"https://{ELSEVIER_HOST}/content/article/doi/{quote(doi, safe='/')}?view=FULL"


def safe_source_url(url: str) -> str:
    """Keep public provenance while discarding signed URL credentials and fragments."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return ""
    allowed_values = {"download": {"0", "1", "true", "false"}, "view": {"FULL"}}
    public_query = [
        (name, value) for name, value in parse_qsl(parsed.query)
        if value in allowed_values.get(name, set())
    ]
    return urlunsplit((parsed.scheme, parsed.netloc.rsplit("@", 1)[-1], parsed.path,
                      urlencode(public_query), ""))


def _check_public_url(url: str):
    try:
        parsed = urlsplit(url)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        raise AcquisitionError("invalid_url", "malformed_download_url") from None
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname or "@" in parsed.netloc
            or "\\" in url or any(ord(char) < 32 for char in url)):
        raise AcquisitionError("invalid_url", "download_requires_public_http_or_https")
    hostname = parsed.hostname.rstrip(".")
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        address = None
    if address is not None:
        if not address.is_global:
            raise AcquisitionError("invalid_url", "download_host_is_not_public")
        return parsed
    try:
        domain = hostname.encode("idna").decode("ascii")
    except UnicodeError:
        raise AcquisitionError("invalid_url", "malformed_download_host") from None
    if (not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]*", domain)
            or domain.endswith((".local", ".localhost", ".internal", ".lan", ".home.arpa"))):
        raise AcquisitionError("invalid_url", "download_host_is_not_public")
    # When urllib uses a configured proxy, its resolver owns the destination.
    if getproxies().get(parsed.scheme) and not proxy_bypass(parsed.netloc):
        return parsed
    try:
        addresses = socket.getaddrinfo(domain, port, type=socket.SOCK_STREAM)
    except OSError:
        raise AcquisitionError("failed", "download_host_dns_failed") from None
    if not addresses or any(not ipaddress.ip_address(item[4][0]).is_global for item in addresses):
        raise AcquisitionError("invalid_url", "download_host_is_not_public")
    return parsed


class _PublicRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_public_url(newurl)
        # urllib carries only ordinary headers to a redirected request.
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _http_error(code: int) -> AcquisitionError:
    statuses = {401: "unauthorized", 402: "unauthorized", 403: "unauthorized", 404: "not_found",
                406: "format_unavailable", 410: "not_found", 429: "rate_limited", 451: "unauthorized"}
    return AcquisitionError(statuses.get(code, "failed"), f"http_{code}")


def fetch_file(url: str, destination: Path, *, title: str | None = None,
               doi: str | None = None, elsevier_key: str | None = None,
               elsevier_token: str | None = None, accept: str | None = None,
               expected_format: str | None = None) -> dict:
    """Fetch a public URL or authenticate specifically to Elsevier Article Retrieval."""
    parsed = _check_public_url(url)
    request = Request(url, headers={"User-Agent": "lci-factor-skill/0.1", "Accept": accept or "*/*"})
    if elsevier_key:
        if (parsed.scheme != "https" or parsed.hostname != ELSEVIER_HOST
                or parsed.port not in (443, None) or not parsed.path.startswith("/content/article/")):
            raise AcquisitionError("invalid_url", "elsevier_credentials_require_article_endpoint")
        request.add_unredirected_header("X-ELS-APIKey", elsevier_key)
        if elsevier_token:
            request.add_unredirected_header("X-ELS-Insttoken", elsevier_token)
    deadline = time.monotonic() + TIMEOUT_SECONDS * 3
    try:
        with build_opener(_PublicRedirectHandler()).open(request, timeout=TIMEOUT_SECONDS) as response:
            final_url = response.geturl()
            size = response.headers.get("Content-Length", "")
            declared_size = int(size) if len(size) <= 16 and size.isascii() and size.isdecimal() else None
            if declared_size is not None and declared_size > MAX_FILE_BYTES:
                raise AcquisitionError("invalid_file", "file_size_limit_exceeded")
            result = _stage_file(response, destination, Path(urlsplit(final_url).path).suffix,
                                 expected_format, response.headers.get("Content-Type", ""), title, doi,
                                 declared_size=declared_size, deadline=deadline)
            result["final_url"] = safe_source_url(final_url)
            return result
    except HTTPError as exc:
        exc.close()
        raise _http_error(exc.code) from None
    except (OSError, URLError, http.client.HTTPException, ValueError):
        raise AcquisitionError("failed", "download_connection_or_transfer_failed") from None


def register_file(source: Path, destination: Path, *, title: str | None = None,
                  doi: str | None = None, expected_format: str | None = None) -> dict:
    """Copy an explicitly supplied file after validating its basic format."""
    if not source.is_file():
        raise AcquisitionError("not_found", "local_file_not_found")
    try:
        with source.open("rb") as stream:
            result = _stage_file(stream, destination, source.suffix, expected_format, "", title, doi)
    except OSError:
        raise AcquisitionError("failed", "local_file_read_failed") from None
    if result["identity_status"] == "not_checked":
        result["identity_status"] = "user_provided"
    return result


def _stage_file(stream, destination: Path, suffix: str, expected_format: str | None,
                content_type: str, title: str | None, doi: str | None, *,
                declared_size: int | None = None, deadline: float | None = None) -> dict:
    digest = hashlib.sha256()
    size = 0
    temporary = None
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=destination.parent, suffix=".part", delete=False) as handle:
            temporary = Path(handle.name)
            read_chunk = getattr(stream, "read1", stream.read)
            for chunk in iter(lambda: read_chunk(64 * 1024), b""):
                if deadline is not None and time.monotonic() > deadline:
                    raise AcquisitionError("failed", "download_transfer_timed_out")
                size += len(chunk)
                if size > MAX_FILE_BYTES:
                    raise AcquisitionError("invalid_file", "file_size_limit_exceeded")
                handle.write(chunk)
                digest.update(chunk)
        if not size:
            raise AcquisitionError("invalid_file", "empty_file")
        if declared_size is not None and size != declared_size:
            raise AcquisitionError("invalid_file", "received_file_size_differs_from_content_length")
        response_format = _detect_format(temporary, suffix, expected_format, content_type)
        if expected_format and response_format != expected_format:
            raise AcquisitionError("invalid_file", f"expected_{expected_format}_received_{response_format}")
        identity, reason, mentions_supplement = _validate(temporary, response_format, title, doi)
        output = Path(f"{destination}.{response_format}")
        os.replace(temporary, output)
        temporary = None
        return {"path": str(output.resolve()), "format": response_format, "sha256": digest.hexdigest(),
                "identity_status": identity, "identity_reason": reason,
                "mentions_supplement": mentions_supplement}
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _detect_format(path: Path, suffix: str, expected_format: str | None, content_type: str) -> str:
    with path.open("rb") as handle:
        start = handle.read(8192)
    advertised = SOURCE_MIME.get(content_type.lower().split(";", 1)[0].strip())
    suffix_format = suffix.lstrip(".").lower()
    indicated = expected_format or advertised or suffix_format
    if start.startswith(b"%PDF-") and advertised in (None, "pdf"):
        return "pdf"
    if start.startswith(b"PK\x03\x04") and indicated == "xlsx":
        return "xlsx"
    if start.startswith(bytes.fromhex("D0CF11E0A1B11AE1")) and indicated == "xls":
        return "xls"
    text_start = start.removeprefix(b"\xef\xbb\xbf").lstrip().lower()
    if (re.match(rb"<(?:!doctype\s+html\b|html\b|head\b|body\b)", text_start)
            or advertised == "html" and re.search(rb"<html\b", text_start)):
        return "html"
    if text_start.startswith(b"<") and (indicated == "xml" or text_start.startswith(b"<?xml")):
        return "xml"
    tabular_format = indicated if indicated in {"csv", "tsv"} else suffix_format
    if tabular_format in {"csv", "tsv"} and advertised in (None, "csv", "tsv", "xls"):
        return tabular_format
    raise AcquisitionError("invalid_file", "unsupported_or_inconsistent_file_signature")


def _normal_title(value: str) -> str:
    return "".join(char for char in unicodedata.normalize("NFKC", unescape(value)).casefold() if char.isalnum())


def _prove_identity(title: str | None, doi: str | None, actual_title: str, explicit_dois: set[str],
                    page_text: str = "") -> tuple[str, str | None]:
    if not title and not doi:
        return "not_checked", None
    if doi and explicit_dois:
        if doi.casefold() in explicit_dois:
            return "verified", "doi_matches"
        raise AcquisitionError("identity_mismatch", "document_doi_differs_from_target")
    if title:
        normalized_title = _normal_title(title)
        same_title = normalized_title and normalized_title == _normal_title(actual_title)
        first_page_match = len(normalized_title) >= 16 and normalized_title in _normal_title(page_text)
        if same_title or first_page_match:
            return "verified", "title_matches"
    raise AcquisitionError("identity_unverified", "could_not_match_document_doi_or_title")


def _pdftotext_first_page(path: Path) -> str:
    pdftotext = shutil.which("pdftotext")
    if not pdftotext:
        raise AcquisitionError("dependency_missing", "pdf_reader_unavailable")
    try:
        result = subprocess.run([pdftotext, "-f", "1", "-l", "1", "-enc", "UTF-8", str(path), "-"],
                                capture_output=True, timeout=TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise AcquisitionError("invalid_file", "pdf_read_failed_or_timed_out") from None
    if result.returncode:
        raise AcquisitionError("invalid_file", "pdf_cannot_open_first_page")
    return result.stdout.decode("utf-8", errors="replace")


def _pdfinfo_metadata(path: Path) -> str:
    pdfinfo = shutil.which("pdfinfo")
    if not pdfinfo:
        return ""
    try:
        result = subprocess.run([pdfinfo, "-enc", "UTF-8", str(path)], capture_output=True,
                                timeout=TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout.decode("utf-8", errors="replace") if result.returncode == 0 else ""


def _pdf_text(path: Path) -> str:
    try:
        import pymupdf
    except ImportError:
        return _pdftotext_first_page(path)
    try:
        data = path.read_bytes()
        with pymupdf.open(stream=data, filetype="pdf") as document:
            if not document.is_pdf or document.needs_pass or document.page_count < 1:
                raise AcquisitionError("invalid_file", "pdf_cannot_open_first_page")
            return document[0].get_text()
    except AcquisitionError:
        raise
    except (RuntimeError, ValueError, OSError):
        raise AcquisitionError("invalid_file", "pdf_cannot_open_first_page") from None


def _pdf_metadata(path: Path) -> str:
    try:
        import pymupdf
    except ImportError:
        return _pdfinfo_metadata(path)
    try:
        data = path.read_bytes()
        with pymupdf.open(stream=data, filetype="pdf") as document:
            if not document.is_pdf or document.needs_pass or document.page_count < 1:
                return ""
            meta = document.metadata or {}
            lines = []
            if meta.get("title"):
                lines.append(f"Title: {meta['title']}")
            if meta.get("subject"):
                lines.append(f"Subject: {meta['subject']}")
            if meta.get("keywords"):
                lines.append(f"Keywords: {meta['keywords']}")
            return "\n".join(lines)
    except (RuntimeError, ValueError, OSError):
        return ""


def _pdf_scan_text(path: Path, first_page: str) -> str:
    """Scan first few and last pages with pymupdf to detect Supporting Information mentions."""
    try:
        import pymupdf
    except ImportError:
        return first_page
    try:
        data = path.read_bytes()
        with pymupdf.open(stream=data, filetype="pdf") as document:
            if not document.is_pdf or document.needs_pass or document.page_count < 1:
                return first_page
            total = document.page_count
            if total <= 20:
                indices = list(range(total))
            else:
                indices = sorted(set(range(min(8, total))) | set(range(max(0, total - 4), total)))
            parts = [first_page if idx == 0 else document[idx].get_text() for idx in indices]
            return "\n".join(parts)
    except (RuntimeError, ValueError, OSError):
        return first_page


def _clean_doi(value: str) -> str:
    return re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi\s*:\s*)", "", value.strip().casefold()).rstrip(".,;")


def _validate_pdf(path: Path, title: str | None, doi: str | None) -> tuple[str, str | None, bool]:
    text = _pdf_text(path)
    # The title block precedes the article body, where third-party DOIs may be cited.
    masthead = re.split(r"(?im)^\s*(?:abstract\b|introduction\b|references\b|摘要)", text, maxsplit=1)[0]
    dois = {_clean_doi(match) for match in DOI_LINE.findall(masthead[:8000])}
    try:
        identity, reason = _prove_identity(title, doi, "", dois, text[:6000])
    except AcquisitionError as exc:
        if exc.status != "identity_unverified":
            raise
        metadata = _pdf_metadata(path)
        explicit_dois = {
            _clean_doi(match) for match in re.findall(
                r"(?im)^\s*(?:subject|keywords)\s*:\s*(?:(?:doi\s*:\s*)|(?:https?://)?(?:dx\.)?doi\.org/)?"
                r"(10\.\d{4,9}/[^\s<>]+)", metadata)
        }
        match = re.search(r"(?im)^Title:\s*(.+)$", metadata)
        identity, reason = _prove_identity(title, doi, match[1] if match else "", explicit_dois)
    scan_text = _pdf_scan_text(path, text)
    return identity, reason, bool(SUPPLEMENT.search(scan_text))


def _validate_spreadsheet(path: Path, file_format: str) -> None:
    try:
        if file_format == "xlsx":
            with zipfile.ZipFile(path) as archive:
                members = set(archive.namelist())
                if {"[Content_Types].xml", "xl/workbook.xml"} <= members and any(
                    name.startswith("xl/worksheets/") and name.endswith(".xml") for name in members
                ):
                    return
        elif file_format == "xls":
            # A compound-file signature alone also matches legacy Word documents.
            data = path.read_bytes()
            if any(marker.encode("utf-16-le") + b"\x00\x00" in data for marker in ("Workbook", "Book")):
                return
        else:
            delimiter = "\t" if file_format == "tsv" else ","
            for encoding in ("utf-8-sig", "utf-16", "gb18030"):
                try:
                    with path.open(newline="", encoding=encoding) as stream:
                        row = next(csv.reader(stream, delimiter=delimiter, strict=True), [])
                    if len(row) >= 2 and any(value.strip() for value in row):
                        return
                except UnicodeError:
                    continue
    except (csv.Error, OSError, zipfile.BadZipFile):
        pass
    raise AcquisitionError("invalid_file", "spreadsheet_structure_cannot_be_validated")


class _ArticleHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.metadata = {}
        self.in_article = False
        self.sections = 0
        self.article_text = []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "meta" and (name := attributes.get("name")):
            self.metadata[name.lower()] = attributes.get("content") or ""
        elif tag == "article":
            self.in_article = True
        elif self.in_article and tag == "section":
            self.sections += 1

    def handle_endtag(self, tag):
        if tag == "article":
            self.in_article = False

    def handle_data(self, data):
        if self.in_article and data.strip():
            self.article_text.append(data.strip())


def _validate_text_article(path: Path, file_format: str, title: str | None, doi: str | None):
    if file_format == "html":
        parser = _ArticleHTML()
        parser.feed(path.read_text(encoding="utf-8", errors="replace"))
        article_text = " ".join(parser.article_text)
        if parser.sections < 2 or len(article_text) < 500:
            raise AcquisitionError("metadata_only", "html_has_no_confirmed_article_body")
        actual_title = parser.metadata.get("citation_title", "")
        actual_doi = parser.metadata.get("citation_doi", "")
    else:
        try:
            root = ElementTree.parse(path).getroot()
        except ElementTree.ParseError:
            raise AcquisitionError("invalid_file", "malformed_xml") from None
        if root.tag.rsplit("}", 1)[-1] in {"service-error", "error-response", "error"}:
            raise AcquisitionError("failed", "provider_returned_xml_error")
        body = root.find(".//{*}body")
        if body is None:
            body = root.find(".//{*}originalText//{*}rawtext")
        article_text = " ".join(body.itertext()).strip() if body is not None else ""
        if not article_text:
            raise AcquisitionError("metadata_only", "xml_has_no_article_body")
        coredata = root.find(".//{*}coredata")
        article_meta = root.find(".//{*}article-meta")
        actual_title = ""
        actual_doi = ""
        if coredata is not None:
            actual_title = coredata.findtext("{*}title", "")
            actual_doi = coredata.findtext("{*}doi", "")
        elif article_meta is not None:
            title_node = article_meta.find(".//{*}article-title")
            actual_title = "" if title_node is None else "".join(title_node.itertext())
            actual_doi = article_meta.findtext("{*}article-id[@pub-id-type='doi']", "")
    identity, reason = _prove_identity(title, doi, actual_title, {_clean_doi(actual_doi)} if actual_doi else set())
    return identity, reason, bool(SUPPLEMENT.search(article_text))


def _validate(path: Path, file_format: str, title: str | None, doi: str | None):
    if file_format == "pdf":
        return _validate_pdf(path, title, doi)
    if file_format in {"html", "xml"}:
        return _validate_text_article(path, file_format, title, doi)
    _validate_spreadsheet(path, file_format)
    identity, reason = _prove_identity(title, doi, "", set())
    return identity, reason, False
