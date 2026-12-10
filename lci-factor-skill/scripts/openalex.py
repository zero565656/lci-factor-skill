"""OpenAlex Works discovery and normalization for the literature collection stage."""

from collections import defaultdict
import json
import re
from time import sleep
import unicodedata
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urlencode, urlsplit
from urllib.request import Request

from literature_files import http_open as urlopen


BASE_URL = "https://api.openalex.org"
FIELDS = ",".join((
    "id", "doi", "title", "publication_year", "type", "abstract_inverted_index",
    "authorships", "language", "open_access", "primary_location", "best_oa_location", "locations",
))
MAX_RESPONSE_BYTES = 12 * 1024 * 1024
MAX_BASIC_RESULTS = 10_000
LCI_PATTERN = re.compile(
    r"\blife[ -]cycle inventor(?:y|ies)\b|\bLCI (?:data|table|dataset)s?\b"
    r"|\bmaterial inventor(?:y|ies)\b|\b(?:material and energy|energy and mass) (?:inputs|balances)\b"
    r"|生命周期清单|物料和能源投入|物质和能量平衡", re.I,
)
SUPPLEMENT_PATTERN = re.compile(
    r"\bsupplement(?:ary|al) (?:information|materials?|data|tables?)\b"
    r"|\bsupporting information\b|补充材料|补充清单", re.I,
)
REVIEW_PATTERN = re.compile(r"\breview\b|\bmeta[ -]analysis\b|文献综述|系统综述", re.I)
IMPACT_PATTERN = re.compile(
    r"\blife[ -]cycle impact assessment\b|\bcarbon footprint\b|\bglobal warming potential\b"
    r"|\bGWP(?:\s*-?\s*\d{2,3})?\b|\bCO\s*[2₂][- ]?eq\b"
    r"|生命周期影响评价|碳足迹|全球变暖潜[势值]|温室气体排放", re.I,
)


class OpenAlexError(Exception):
    """A safe provider error suitable for writing to task records."""

    def __init__(self, reason: str, status: int | None = None):
        super().__init__(reason)
        self.status = status


def normalize_doi(value: str) -> str:
    doi = re.sub(r"^doi:\s*", "", value.strip(), flags=re.I)
    if doi.lower().startswith(("https://", "http://")):
        parsed = urlsplit(doi)
        if parsed.netloc.lower() not in {"doi.org", "dx.doi.org"}:
            raise ValueError("DOI URLs must use doi.org")
        doi = unquote(parsed.path.lstrip("/"))
    if not re.fullmatch(r"10\.\d{4,9}/[^\s\x00-\x1f\x7f]+", doi):
        raise ValueError("Invalid DOI")
    return doi.lower()


def _doi_url(doi: str) -> str:
    return f"https://doi.org/{quote(doi, safe='/')}"


def _get_json(path: str, params: dict, api_key: str | None) -> dict:
    request = Request(f"{BASE_URL}{path}?{urlencode(params)}", headers={
        "Accept": "application/json", "User-Agent": "lci-factor-skill/1.0",
    })
    if api_key:
        request.add_unredirected_header("Authorization", f"Bearer {api_key}")
    for attempt in range(2):
        try:
            with urlopen(request, timeout=20) as response:
                payload = response.read(MAX_RESPONSE_BYTES + 1)
            break
        except HTTPError as error:
            status = error.code
            retry_after = error.headers.get("Retry-After", "1") if error.headers else "1"
            error.close()
            if attempt == 0 and status in {429, 500, 502, 503, 504}:
                if retry_after.isdecimal() and int(retry_after) <= 5:
                    sleep(max(1, int(retry_after)))
                    continue
            raise OpenAlexError(f"openalex_http_{status}", status) from None
        except OSError:
            raise OpenAlexError("openalex_network_error") from None
    if len(payload) > MAX_RESPONSE_BYTES:
        raise OpenAlexError("openalex_response_too_large")
    try:
        data = json.loads(payload)
    except (ValueError, UnicodeError):
        raise OpenAlexError("openalex_invalid_response") from None
    if not isinstance(data, dict):
        raise OpenAlexError("openalex_invalid_response")
    return data


def _abstract(index: dict | None) -> str:
    if not isinstance(index, dict):
        return ""
    words = [(position, word) for word, positions in index.items() if isinstance(positions, list)
             for position in positions if isinstance(position, int)]
    return " ".join(word for _, word in sorted(words))


def _relevance(title: str, abstract: str, work_type: str | None) -> list[str]:
    text = f"{title} {abstract}"
    tags = []
    if LCI_PATTERN.search(text):
        tags.append("lci_data")
    if SUPPLEMENT_PATTERN.search(text):
        tags.append("possible_supplement")
    if work_type == "review" or REVIEW_PATTERN.search(title):
        tags.append("review")
    if "lci_data" not in tags and IMPACT_PATTERN.search(text):
        tags.append("impact_only")
    return tags


def _rank(document: dict) -> int:
    tags = document["relevance_tags"]
    return (3 * ("lci_data" in tags) + ("possible_supplement" in tags)
            - 4 * ("review" in tags) - ("impact_only" in tags))


def _open_locations(work: dict) -> tuple[list[dict], list[str]]:
    best = work.get("best_oa_location")
    locations = [best, *(work.get("locations") or [])]
    pdf_locations = {}
    landings = {}
    for location in locations:
        if not location or not (location is best or location.get("is_oa") is True):
            continue
        url = location.get("pdf_url")
        if url:
            pdf_locations.setdefault(url, {
                "url": url, "version": location.get("version"), "license": location.get("license"),
            })
        landing = location.get("landing_page_url")
        if landing:
            landings.setdefault(landing, None)
    access = work.get("open_access") or {}
    oa_url = access.get("oa_url") if access.get("is_oa") is True else None
    if oa_url and urlsplit(oa_url).path.lower().endswith(".pdf"):
        pdf_locations.setdefault(oa_url, {"url": oa_url, "version": None, "license": None})
    return list(pdf_locations.values()), list(landings)


def _document(work: dict, query: str | None = None) -> dict:
    doi = None
    if work.get("doi"):
        try:
            doi = normalize_doi(work["doi"])
        except ValueError:
            pass
    title = work.get("title") or work.get("display_name") or ""
    primary = work.get("primary_location") or {}
    abstract = _abstract(work.get("abstract_inverted_index"))
    access = work.get("open_access") or {}
    pdf_locations, landings = _open_locations(work)
    return {
        "title": title or None,
        "doi": doi,
        "year": work.get("publication_year"),
        "language": work.get("language"),
        "type": work.get("type"),
        "journal": (primary.get("source") or {}).get("display_name"),
        "authors": [name for authorship in (work.get("authorships") or [])
                    if (name := (authorship.get("author") or {}).get("display_name")
                        or authorship.get("raw_author_name"))],
        "landing_url": primary.get("landing_page_url") or (_doi_url(doi) if doi else None)
        or next(iter(landings), None) or work.get("id"),
        "metadata_source": "openalex",
        "openalex_id": work.get("id"),
        "abstract": abstract,
        "open_pdf_locations": pdf_locations,
        "open_landing_urls": landings,
        "open_access": access.get("oa_status"),
        "is_open_access": access.get("is_oa"),
        "is_elsevier": bool(doi and doi.startswith("10.1016/")),
        "metadata_status": "found",
        "metadata_reason": None,
        "queries": [query] if query else [],
        "relevance_tags": _relevance(title, abstract, work.get("type")),
    }


def _lookup_doi(doi: str, api_key: str | None) -> dict:
    try:
        path = f"/works/doi:{quote(doi, safe='/')}"
        work = _get_json(path, {"select": FIELDS}, api_key)
        if not work.get("id") or normalize_doi(work.get("doi") or "") != doi:
            raise OpenAlexError("openalex_doi_mismatch")
        return _document(work)
    except (OpenAlexError, ValueError) as error:
        document = _document({"doi": doi})
        status = getattr(error, "status", None)
        document["metadata_status"] = "not_found" if status == 404 else "failed"
        document["metadata_reason"] = (
            str(error) if isinstance(error, OpenAlexError) else "openalex_doi_mismatch"
        )
        return document


def _search(query: str, limit: int, date_filter: str, api_key: str | None) -> tuple[list[dict], str | None]:
    page_size = min(100, max(10, 2 * limit))
    target = min(MAX_BASIC_RESULTS, max(page_size, 2 * limit))
    params = {"search": query, "select": FIELDS, "per_page": page_size}
    if date_filter:
        params["filter"] = date_filter
    documents = []
    for page in range(1, min(MAX_BASIC_RESULTS // page_size, (target + page_size - 1) // page_size) + 1):
        try:
            result = _get_json("/works", {**params, "page": page}, api_key)
            works = result.get("results")
            if not isinstance(works, list) or any(not isinstance(work, dict) for work in works):
                raise OpenAlexError("openalex_invalid_response")
        except OpenAlexError as error:
            return documents, str(error)
        documents.extend(_document(work, query) for work in works if work.get("id"))
        total = (result.get("meta") or {}).get("count")
        if len(works) < page_size or (isinstance(total, int) and page * page_size >= total):
            break
    return documents, None


def _title_year(document: dict) -> tuple[str, int] | None:
    title = unicodedata.normalize("NFKC", document["title"] or "").casefold()
    normalized = " ".join(re.findall(r"[^\W_]+", title))
    if normalized and document["year"]:
        return normalized, document["year"]
    return None


def _combine(group: list[dict]) -> dict:
    def quality(document: dict) -> tuple:
        return (document["metadata_status"] == "found", bool(document["doi"]),
                bool(document["abstract"]), bool(document["title"]), len(document["open_pdf_locations"]))

    best = max(group, key=quality)
    links = {}
    for document in sorted(group, key=quality, reverse=True):
        for location in document["open_pdf_locations"]:
            links.setdefault(location["url"], location)
    return {
        **best,
        "queries": list(dict.fromkeys(query for doc in group for query in doc["queries"])),
        "open_pdf_locations": list(links.values()),
        "open_landing_urls": list(dict.fromkeys(url for doc in group for url in doc["open_landing_urls"])),
        "relevance_tags": list(dict.fromkeys(tag for doc in group for tag in doc["relevance_tags"])),
    }


def _deduplicate(documents: list[dict]) -> list[dict]:
    title_dois = defaultdict(set)
    id_dois = defaultdict(set)
    for document in documents:
        if document["doi"]:
            if (title_year := _title_year(document)) is not None:
                title_dois[title_year].add(document["doi"])
            if document["openalex_id"]:
                id_dois[document["openalex_id"]].add(document["doi"])

    groups = defaultdict(list)
    for document in documents:
        title_year = _title_year(document)
        identity = document["openalex_id"]
        possible = id_dois[identity] or title_dois[title_year]
        doi = document["doi"] or (next(iter(possible)) if len(possible) == 1 else None)
        if doi:
            key = ("doi", doi)
        elif title_year:
            key = ("title_year", title_year)
        else:
            key = ("openalex_id", identity)
        groups[key].append(document)
    return [_combine(group) for group in groups.values()]


def discover(
    *, queries: list[str], dois: list[str], limit: int, from_year: int | None = None,
    to_year: int | None = None, api_key: str | None = None,
) -> tuple[list[dict], list[dict]]:
    """Return explicit DOI records and up to limit additional ranked search records."""
    if not 1 <= limit <= MAX_BASIC_RESULTS:
        raise ValueError(f"Search limit must be between 1 and {MAX_BASIC_RESULTS}")
    if from_year is not None and to_year is not None and from_year > to_year:
        raise ValueError("Start year must not exceed end year")
    explicit_dois = list(dict.fromkeys(normalize_doi(value) for value in dois))
    date_filter = ",".join(part for part in (
        f"from_publication_date:{from_year:04d}-01-01" if from_year is not None else "",
        f"to_publication_date:{to_year:04d}-12-31" if to_year is not None else "",
    ) if part)
    documents = []
    logs = []
    for doi in explicit_dois:
        document = _lookup_doi(doi, api_key)
        documents.append(document)
        status = document["metadata_status"]
        logs.append({
            "provider": "openalex", "kind": "doi", "query": doi,
            "count": int(status == "found"), "status": "ok" if status == "found" else status,
            "reason": document["metadata_reason"],
        })
    for query in dict.fromkeys(query.strip() for query in queries if query.strip()):
        found, reason = _search(query, limit, date_filter, api_key)
        documents.extend(found)
        logs.append({
            "provider": "openalex", "kind": "search", "query": query, "count": len(found),
            "status": ("partial" if found else "failed") if reason else "ok", "reason": reason,
        })
    explicit = []
    discovered = []
    for document in _deduplicate(documents):
        if document["doi"] in explicit_dois:
            explicit.append(document)
        else:
            discovered.append(document)
    return [*explicit, *sorted(discovered, key=_rank, reverse=True)[:limit]], logs
