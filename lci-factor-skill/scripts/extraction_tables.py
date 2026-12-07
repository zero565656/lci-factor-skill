"""Pair original table fragments from one local PDF and its MinerU Markdown."""
from collections import Counter, defaultdict
import html
import re
import unicodedata


_NUMBER = r"(?:(?-i:[A-Z])[.\-]?[ \t]*)?\d+(?:\.\d+)?[a-z]?"
_WORD = r"T[ \t]*A[ \t]*B[ \t]*L[ \t]*E"
_LABEL = rf"(?:{_WORD}|Tab\.?|表)[ \t]*(?P<number>{_NUMBER})(?!\w)"
_MARKER = r"(?:#{1,6}[ \t]+)?(?:\*\*)?"
_CAPTION = re.compile(rf"^[ \t]*{_MARKER}{_LABEL}(?P<rest>[^\n]*)", re.I | re.M)
_LAYOUT_CAPTION = re.compile(rf"(?:^| {{3,}})(?P<label>{_MARKER}{_LABEL})(?P<rest>.*)", re.I)
_BODY = re.compile(
    r"<table\b[^>]*>.*?</table\s*>|(?:^[ \t]*\|[^\n]*\|[ \t]*\r?(?:\n|$)){2,}",
    re.I | re.S | re.M,
)
_REFERENCES = re.compile(
    rf"\b(?:{_WORD}s?|Tab\.?)[ \t]*(?P<numbers>{_NUMBER}"
    rf"(?:[ \t]*(?:,[ \t]*(?:and[ \t]*)?|and|&|to|[-–—])[ \t]*{_NUMBER})*)(?!\w)",
    re.I,
)
_NOTE = re.compile(
    r"^(?:>[ \t]*)?(?:(?i:Notes?\b|Sources?\b|Abbreviations?\b)|注[：:]?|\[\^?[^]]+\]|"
    r"<sup>.*?</sup>|(?:[*_]{1,2})?[a-z](?:[*_]{1,2})?[.)]?(?:\s|$)|[*†‡])",
)
_PARAGRAPH = re.compile(r"\S[\s\S]*?(?=\r?\n[ \t]*\r?\n|\Z)")
_CONTINUED = re.compile(r"^(?:[\[(]?[ \t]*)?(?:continued|cont\.?|续表|续)(?!\w)", re.I)
_CONTINUED_SUFFIX = re.compile(r"[ \t]*(?:\((?:continued|cont\.?|续)\)|（续）)[ \t]*$", re.I)
_REFERENCE_START = re.compile(
    r"^(?:and\b|or\b|[–—,-]|\d|(?:also[ \t]+)?"
    r"(?:shows?|lists?|gives?|presents?|reports?|provides?|summari[sz]es?|indicates?|"
    r"describes?|contains?|compares?|illustrates?|demonstrates?|is|are|was|were|can)\b)",
    re.I,
)
_LAYOUT_CELLS = re.compile(r"\S(?:.*?\S)?(?= {2,}|\t|$)")
_NORMAL_CELL = re.compile(r"^(?:[<>≤≥≈][ \t]*)?[+\-−]?(?:\d|\.\d)")
_NUMERIC_ONLY_CELL = re.compile(r"^[+\-−<>≤≥≈]?\d[\d.,\s%eE+\-−]*$")
_TABLE_SEP_LINE = re.compile(r"^[\s|:\-–—]+$")
_TITLE_CUE = re.compile(
    r"\b(?:inputs?|outputs?|inventor(?:y|ies)|data|results?|emissions?|parameters?|"
    r"specifications?|composition|characteristics?|values?|factors?|"
    r"mass|flow|stream|process|stage|balance|breakdown|summary|comparison|"
    r"consumption|production|evaluation)\b",
    re.I,
)


def _plain(text):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>|[*_#]+", "", html.unescape(text))).strip()


def _title_key(title):
    title = re.sub(r"\s*\[[\d,;eE\s–—\-]+\]\s*[.]?$", "", _plain(title))
    title = unicodedata.normalize("NFKC", title)
    return re.sub(r"\s+", "", title).strip(" .:：").casefold()


def _number(value):
    compact = re.sub(r"\s+", "", value).lower()
    return re.sub(r"(?<=[a-z])[.\-]+", "", compact)


def _caption_title(raw):
    rest = _plain(raw).lstrip(" .:：")
    prefix = _CONTINUED.match(rest)
    suffix = _CONTINUED_SUFFIX.search(rest)
    if prefix:
        rest = _CONTINUED.sub("", rest, count=1).lstrip(" ).]:：")
    elif suffix:
        rest = rest[:suffix.start()]
    return rest, bool(prefix or suffix)


def _caption(match, tail=""):
    rest, continued = _caption_title(match["rest"])
    if not continued and _REFERENCE_START.match(rest):
        return None
    title = _plain(f"{rest}\n{tail}").lstrip(" .:：")
    return _number(match["number"]), title, continued


def _pipe_rows(body_text):
    """Return non-separator pipe rows as lists of cell strings, or None if not a pipe table."""
    stripped = body_text.strip()
    if not stripped.startswith("|"):
        return None
    rows = []
    for line in stripped.splitlines():
        line = line.strip()
        if not line or _TABLE_SEP_LINE.fullmatch(line):
            continue
        if not (line.startswith("|") and line.endswith("|")):
            return None
        rows.append([cell.strip() for cell in line.strip("|").split("|")])
    return rows


def _caption_table(body_text):
    """Detect a 1-column caption-only pipe table (e.g. Wiley TABLE 5) and parse its caption."""
    rows = _pipe_rows(body_text)
    if not rows or any(len(row) != 1 for row in rows):
        return None
    lines = []
    for row in rows:
        for piece in re.split(r"<br\s*/?>", row[0], flags=re.I):
            cleaned = piece.strip()
            if cleaned:
                lines.append(cleaned)
    if not lines:
        return None
    if any(_NUMERIC_ONLY_CELL.fullmatch(_plain(line)) for line in lines):
        return None
    match = _CAPTION.match(lines[0])
    if not match:
        return None
    tail = " ".join(lines[1:])
    return _caption(match, tail)


def _header_row_caption(body_text):
    """Extract a caption swallowed into the first cell of a Markdown pipe table header."""
    rows = _pipe_rows(body_text)
    if not rows or not rows[0]:
        return None
    first_cell = rows[0][0]
    parts = [part.strip() for part in re.split(r"<br\s*/?>", first_cell, flags=re.I) if part.strip()]
    if not parts:
        return None
    match = _CAPTION.match(parts[0])
    if not match:
        return None
    parsed = _caption(match)
    if not parsed:
        return None
    number, title, continued = parsed
    if not continued and not title and len(parts) > 1:
        title = _plain(" ".join(parts[1:]))
    return number, title, continued


def _consume_notes(markdown, pos, limit):
    end = pos
    for block in _PARAGRAPH.finditer(markdown[pos:limit]):
        note = block.group().strip()
        if _CAPTION.match(note) or not _NOTE.match(note):
            break
        end = pos + block.end()
    return end


def _probe_below_caption(markdown, bodies, index):
    """Return (parsed_caption, caption_end, with_notes_end) if a caption immediately follows body."""
    body = bodies[index]
    limit = bodies[index + 1].start() if index + 1 < len(bodies) else len(markdown)
    after = markdown[body.end():limit]
    if not after.strip():
        if index + 1 < len(bodies) and _caption_table(bodies[index + 1].group()):
            return ("table", None, None)
        return None
    for block in _PARAGRAPH.finditer(after):
        text = block.group().strip()
        cap_match = _CAPTION.match(text)
        if cap_match:
            parsed = _caption(cap_match, text[cap_match.end():].strip())
            if not parsed:
                return None
            cap_end = body.end() + block.end()
            with_notes_end = _consume_notes(markdown, cap_end, limit)
            return (parsed, cap_end, with_notes_end)
        if _NOTE.match(text):
            continue
        return None
    return None


def _is_separated_from_next(markdown, cap_end, with_notes_end, next_start, parsed):
    if with_notes_end > cap_end:
        return True
    gap = markdown[cap_end:next_start].strip()
    if not gap:
        return False
    blocks = [block.group().strip() for block in _PARAGRAPH.finditer(gap)]
    if len(blocks) >= 2:
        return True
    if any(_CAPTION.match(block) or _NOTE.match(block) for block in blocks):
        return True
    _, title, _ = parsed
    if title:
        only = blocks[0]
        if len(only) >= 120 or ". " in only or not (only.startswith("(") or only[:1].islower()):
            return True
    return False


def _structured_tables(markdown):
    """Find pipe and HTML bodies, keeping top/bottom captions, 1-col caption tables, and notes."""
    bodies = list(_BODY.finditer(markdown))
    tables, previous_end = [], 0
    index = 0
    while index < len(bodies):
        body = bodies[index]
        limit = bodies[index + 1].start() if index + 1 < len(bodies) else len(markdown)
        prefix = markdown[previous_end:body.start()]
        start, number, title, continued = body.start(), None, "", False

        # 1. Look for a numbered caption above the table.
        for caption in reversed(list(_CAPTION.finditer(prefix))):
            tail = prefix[caption.end():].strip()
            if len(re.split(r"\n\s*\n", tail)) > 2:
                continue
            parsed = _caption(caption, tail)
            if parsed:
                number, title, continued = parsed
                start = previous_end + caption.start()
                break

        end = body.end()
        consumed_next = False

        # 2. If no numbered caption above, check for an immediately following 1-col caption table.
        if number is None and index + 1 < len(bodies) and not markdown[body.end():limit].strip():
            folded = _caption_table(bodies[index + 1].group())
            if folded:
                number, title, continued = folded
                next_limit = bodies[index + 2].start() if index + 2 < len(bodies) else len(markdown)
                end = _consume_notes(markdown, bodies[index + 1].end(), next_limit)
                consumed_next = True

        # 3. If still no numbered caption, probe below the table for a bottom caption.
        if number is None:
            below = _probe_below_caption(markdown, bodies, index)
            if below and below[0] != "table":
                parsed, cap_end, with_notes_end = below
                is_last = index == len(bodies) - 1
                next_has_below = (
                    not is_last and _probe_below_caption(markdown, bodies, index + 1) is not None
                )
                separated = (
                    not is_last
                    and _is_separated_from_next(markdown, cap_end, with_notes_end, limit, parsed)
                )
                if is_last or next_has_below or separated:
                    number, title, continued = parsed
                    end = with_notes_end

        # 4. If still unnumbered, check whether a continuation/caption was swallowed into row 1.
        if number is None:
            in_header = _header_row_caption(body.group())
            if in_header:
                number, title, continued = in_header

        # 5. Only if still unnumbered, check for an unnumbered title immediately above the table.
        if number is None and prefix:
            before = prefix.rstrip()
            gaps = list(re.finditer(r"\r?\n[ \t]*\r?\n", before))
            offset = gaps[-1].end() if gaps else 0
            candidate = before[offset:].strip()
            separated_above = bool(re.search(r"\n[ \t]*\r?\n[ \t]*$", prefix))
            if candidate and not candidate.startswith(("#", "|", "<")) and (
                not separated_above or not candidate.endswith((".", "!", "?"))
                or re.search(r"\[\d[^\]]*\]\.?$", candidate)
                or (len(candidate.split()) <= 18 and _TITLE_CUE.search(candidate))
            ):
                start, title = previous_end + offset, _plain(candidate)

        if not consumed_next and end == body.end():
            end = _consume_notes(markdown, body.end(), limit)

        tables.append(dict(number=number, title=title, continued=continued,
                           start=start, end=end, kind="table"))
        previous_end = end
        index += 2 if consumed_next else 1
    return tables


def _layout_cells(line, column):
    return [part for part in _LAYOUT_CELLS.finditer(line) if part.start() >= column - 3]


def _layout_tables(text):
    """Locate numbered captions and their aligned rows in physical-page text."""
    lines = text.splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    captions = []
    for index, line in enumerate(lines):
        marker = _LAYOUT_CAPTION.search(line.rstrip("\r\n"))
        if not marker:
            continue
        column = marker.start("label")
        raw_rest = marker["rest"].removeprefix("**")
        title = "" if re.match(r"^ {25,}", raw_rest) else re.split(r" {2,}|\t", raw_rest.strip(), maxsplit=1)[0]
        title, continued = _caption_title(title)
        if not continued and _REFERENCE_START.match(title):
            continue
        captions.append((index, column, _number(marker["number"]), title, continued))

    tables = []
    for pos, (index, column, number, title, continued) in enumerate(captions):
        limit = next((line for line, col, *_ in captions[pos + 1:] if abs(col - column) <= 20), len(lines))
        title_end = index
        for row in range(index + 1, min(index + 4, limit)):
            if not lines[row].strip():
                continue
            parts = _layout_cells(lines[row].rstrip("\r\n"), column)
            if not parts or abs(parts[0].start() - column) > 7:
                continue
            piece = parts[0].group()
            if re.match(r"^(?:Value|Units?|Inputs?|Outputs?)(?:\s*$| (?:\(|(?=\d)))", piece, re.I):
                break
            if len(parts) > 1 and _NORMAL_CELL.match(parts[1].group()):
                break
            if title and (title.endswith((".", "]", ":")) or not piece[:1].islower()):
                break
            title = _plain(f"{title} {piece}")
            title_end = row

        end = title_end + 1
        has_rows = False
        for row in range(end, limit):
            if row - end > 8:
                break
            parts = _layout_cells(lines[row].rstrip("\r\n"), column)
            if not parts or parts[0].start() - column > 12:
                continue
            if len(parts) > 1 and any(_NORMAL_CELL.match(part.group()) for part in parts[1:]):
                end = row + 1
                has_rows = True
            elif has_rows and row - end <= 1 and _NOTE.match(parts[0].group()):
                end = row + 1
                while end < limit:
                    pieces = _layout_cells(lines[end].rstrip("\r\n"), column)
                    if not pieces or pieces[0].start() > column + 12 or (
                        pieces[0].start() <= column and not pieces[0].group()[0].islower()
                    ):
                        break
                    end += 1
        tables.append(dict(number=number, title=title, continued=continued,
                           start=offsets[index], end=offsets[end],
                           kind="layout" if has_rows else "caption"))
    return tables


def _paragraphs(text, tables):
    # Table snippets can overlap on two-column pages.
    masked, end = [], 0
    for table in sorted(tables, key=lambda item: item["start"]):
        if table["start"] >= end:
            masked.extend((text[end:table["start"]], "\n\n"))
        end = max(end, table["end"])
    masked.append(text[end:])
    paragraphs = defaultdict(list)
    for block in _PARAGRAPH.finditer("".join(masked)):
        paragraph = block.group().strip()
        for reference in _REFERENCES.finditer(paragraph):
            numbers = reference["numbers"]
            keys = {_number(value) for value in re.findall(_NUMBER, numbers, re.I)}
            for first, last in re.findall(r"(?<![A-Za-z.])(\d+)\s*(?:[-–—]|to)\s*(\d+)", numbers, re.I):
                if 0 <= int(last) - int(first) <= 100:
                    keys.update(str(n) for n in range(int(first), int(last) + 1))
            for prefix, first, last in re.findall(
                r"(?-i:([A-Z]))[.\-]?[ \t]*(\d+)\s*(?:[-–—]|to)\s*(?:\1[.\-]?[ \t]*)?(\d+)",
                numbers,
            ):
                if 0 <= int(last) - int(first) <= 100:
                    keys.update(f"{prefix.lower()}{n}" for n in range(int(first), int(last) + 1))
            for key in keys:
                if paragraph not in paragraphs[key]:
                    paragraphs[key].append(paragraph)
    return paragraphs


def _fragments(text, tables, coordinate_space, page=None):
    fragments = []
    for item in tables:
        start, end = item["start"], item["end"]
        fragment = dict(title=item["title"], number=item["number"], continued=item["continued"],
                        text=text[start:end].strip(), kind=item["kind"],
                        coordinate_space=coordinate_space,
                        start_line=text.count("\n", 0, start) + 1,
                        end_line=text.count("\n", 0, end - 1) + 1)
        if page is not None:
            fragment["page"] = page
        fragments.append(fragment)
    return fragments


def _catalog(fragments, paragraphs):
    table_numbers = Counter(fragment["number"] for fragment in fragments if fragment["number"])
    originals = Counter(fragment["number"] for fragment in fragments
                        if fragment["number"] and not fragment["continued"])
    groups, uses = {}, Counter()
    for fragment in fragments:
        number = fragment["number"]
        if number and (originals[number] <= 1 or table_numbers[number] == 1):
            key = number
        else:
            uses[number] += 1
            key = f"{number}-{uses[number]}" if number else f"unnumbered_{uses[number]}"
        groups.setdefault(key, []).append(fragment)
    catalog = []
    for key, pieces in groups.items():
        number = pieces[0]["number"]
        title = next((piece["title"] for piece in pieces if not piece["continued"] and piece["title"]),
                     pieces[0]["title"])
        table = dict(key=key, title=title, number=number, fragments=pieces,
                     text="\n\n".join(piece["text"] for piece in pieces),
                     paragraphs=paragraphs.get(number, []))
        if "page" in pieces[0]:
            table["pages"] = list(dict.fromkeys(piece["page"] for piece in pieces))
        catalog.append(table)
    return catalog


def catalog_pages(pages):
    """Return local candidates in page order, with 1-based physical page and line locators."""
    fragments, paragraphs = [], defaultdict(list)
    for page in sorted(pages, key=lambda item: item["page"]):
        text = page.get("text") or ""
        structure = page.get("table_text") or text
        coord = "table_text" if page.get("table_text") else "text"
        structured = _structured_tables(structure)
        local = _fragments(structure, structured, coord, page["page"])
        known = {fragment["number"] for fragment in local if fragment["number"]}
        layout = [item for item in _layout_tables(text) if item["number"] not in known]
        local.extend(_fragments(text, layout, "text", page["page"]))
        fragments.extend(sorted(local, key=lambda frag: (frag["coordinate_space"] != coord,
                                                        frag["start_line"])))
        contexts = ((text, [*structured, *layout]),) if structure == text else (
            (structure, structured), (text, _layout_tables(text)),
        )
        for raw, tables in contexts:
            for number, quoted in _paragraphs(raw, tables).items():
                paragraphs[number].extend(part for part in quoted if part not in paragraphs[number])
    return _catalog(fragments, paragraphs)


def catalog_mineru(mineru_markdown):
    """Return MinerU tables in document order along with linked paragraphs."""
    if not mineru_markdown or not mineru_markdown.strip():
        return []
    tables = _structured_tables(mineru_markdown)
    references = _paragraphs(mineru_markdown, tables)
    return _catalog(_fragments(mineru_markdown, tables, "markdown"), references)


def _pair_catalogs(local, other, references, keys):
    local_index = {table["key"]: table for table in local}
    local_titles = Counter(_title_key(table["title"]) for table in local)
    results = []
    for key in dict.fromkeys(keys):
        item = local_index.get(key)
        if not item:
            results.append(dict(key=key, title="", status="unmatched", reason="unknown_local_key",
                                local=None, mineru=None))
            continue
        number, title = item["number"], _title_key(item["title"])
        numbered = [table for table in other if number and table["number"] == number]
        matches, reason = numbered, "number"
        if not matches and title:
            matches = [table for table in other
                       if (not number or not table["number"]) and _title_key(table["title"]) == title]
            reason = "exact_title"
            if matches and (local_titles[title] != 1 or sum(_title_key(t["title"]) == title for t in other) != 1):
                reason, matches = "ambiguous_title", []
        if len(matches) > 1 or (numbered and sum(table["number"] == number for table in local) != 1):
            reason, matches = f"ambiguous_{reason}", []
        if not matches and not reason.startswith("ambiguous_"):
            reason = "no_counterpart"
        match = matches[0] if matches else None
        if match and match["number"] is None and number:
            match = dict(match, paragraphs=references.get(number, []))
        results.append(dict(key=key, title=item["title"], status="matched" if match else "unmatched",
                            reason=reason, local=item, mineru=match))
    return results


def pair_tables(pages, mineru_markdown, keys):
    """Match by actual number first, then unique exact title with a missing number."""
    local = catalog_pages(pages)
    if mineru_markdown and mineru_markdown.strip():
        tables = _structured_tables(mineru_markdown)
        references = _paragraphs(mineru_markdown, tables)
        other = _catalog(_fragments(mineru_markdown, tables, "markdown"), references)
    else:
        references, other = {}, []
    return _pair_catalogs(local, other, references, keys)


def unmatched_mineru_tables(pages, mineru_markdown):
    """Return MinerU tables that did not pair with any local table."""
    if not mineru_markdown or not mineru_markdown.strip():
        return []
    local = catalog_pages(pages)
    tables = _structured_tables(mineru_markdown)
    references = _paragraphs(mineru_markdown, tables)
    other = _catalog(_fragments(mineru_markdown, tables, "markdown"), references)
    pairs = _pair_catalogs(local, other, references, [item["key"] for item in local])
    matched_keys = {pair["mineru"]["key"] for pair in pairs
                    if pair["status"] == "matched" and pair["mineru"]}
    return [table for table in other if table["key"] not in matched_keys]
