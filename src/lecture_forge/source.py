"""Load source material. Locations are 1-based and inclusive: pages for PDFs, lines for text."""

import re
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import Literal

import pymupdf

from lecture_forge.errors import advised

TEXT_SUFFIXES = {".md", ".markdown", ".txt"}
HEADING = re.compile(
    r"^(#{1,6})\s+(.+?)(?:\s+#+)?\s*$"
)  # closing #s need a space before them
FENCE = re.compile(r"^\s*(`{3,}|~{3,})")
SETEXT = re.compile(r"^ {0,3}(=+|-+)\s*$")  # underlines the text line above it
# Lines a rule below can't make a heading: list items, quotes, tables, HTML, indented.
NOT_TEXT = re.compile(r"\s|[>|<]|[-+*]\s|\d+[.)]\s")
YAML_KEY = re.compile(r"[\w-]+\s*:")
RULE = re.compile(r"^\s*([-*_])(?:\s*\1){2,}\s*$")  # ---, ***, _ _ _: a thematic break


@dataclass(frozen=True)
class Source:
    path: Path
    kind: Literal["pdf", "text"]
    length: int  # pages for PDFs, lines for text


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig")  # -sig: drop a byte order mark


def open_source(path: str | Path) -> Source:
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(path)
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        try:
            doc = pymupdf.open(path)
        except pymupdf.FileDataError as e:
            raise ValueError(f"Cannot open {path.name} as a PDF: {e}") from e
        with doc:
            if doc.needs_pass:
                raise ValueError(
                    f"{path.name} is password-protected; remove the password first"
                )
            return Source(path, "pdf", doc.page_count)
    if suffix in TEXT_SUFFIXES:
        return Source(path, "text", len(_read(path).splitlines()))
    raise ValueError(f"Unsupported source type {suffix!r}: use .pdf, .md or .txt")


def outline(src: Source) -> list[tuple[int, str, int]]:
    """(level, title, location) for each PDF bookmark or Markdown heading."""
    if src.kind == "pdf":
        with pymupdf.open(src.path) as doc:
            return [  # a title can hold line breaks: keep each entry on one line
                (lvl, " ".join(title.split()), page)
                for lvl, title, page in doc.get_toc()
                if page >= 1
            ]
    lines = _read(src.path).splitlines()
    start = 0
    # YAML front matter: its closing --- underlines nothing. It has no blank lines, so a
    # blank before the closer means the first --- was a rule.
    if len(lines) > 1 and lines[0].strip() == "---" and YAML_KEY.match(lines[1]):
        stops = (
            i for i in range(1, len(lines)) if lines[i].strip() in ("", "---", "...")
        )
        end = next(stops, 0)
        start = end + 1 if end and lines[end].strip() else 0
    # text: (line, title) of the line an underline below it would make a heading
    entries, fence, text = [], "", None
    for n, line in enumerate(lines[start:], start + 1):
        s = line.strip()
        # A fence closes only on the same character, at least as long, nothing after.
        if fence:
            fence = "" if s.startswith(fence) and set(s) == {fence[0]} else fence
            continue
        if m := FENCE.match(line):
            fence, text = m[1], None
        elif m := HEADING.match(line):
            entries.append((len(m[1]), m[2], n))
            text = None
        elif text and (u := SETEXT.match(line)):
            entries.append((1 if u[1][0] == "=" else 2, text[1], text[0]))
            text = None
        else:  # blank lines and rules are no heading text
            text = (
                None
                if not s
                or NOT_TEXT.match(line)
                or RULE.match(line)
                or SETEXT.match(line)
                else (n, s)
            )
    return entries


def chapters(src: Source) -> list[tuple[str, int, int]]:
    """(title, first page, last page) of each top-level PDF bookmark, in order: chapter
    N is the Nth of them, whatever number the book prints. Text sources have none."""
    if src.kind != "pdf":
        return []
    starts: list[tuple[str, int]] = []
    for level, title, page in outline(src):
        # A bookmark that isn't after the chapter before it would start an empty or
        # backwards chapter: it is dropped.
        if level == 1 and (not starts or page > starts[-1][1]):
            starts.append((title, page))
    starts.append(("", src.length + 1))  # the last chapter ends on the last page
    return [(title, page, after - 1) for (title, page), (_, after) in pairwise(starts)]


def _check_range(src: Source, start: int, end: int) -> None:
    if not 1 <= start <= end <= src.length:
        raise ValueError(f"Bad range {start}-{end}: {src.path.name} has 1-{src.length}")


def extract_text(src: Source, start: int = 1, end: int | None = None) -> str:
    end = src.length if end is None else end
    _check_range(src, start, end)
    if src.kind == "text":
        lines = _read(src.path).splitlines(keepends=True)
        return "".join(lines[start - 1 : end])
    # The text layer only: a scanned page comes back (nearly) empty (see scanned_pages).
    with pymupdf.open(src.path) as doc:
        return "\n".join(doc[i].get_text() for i in range(start - 1, end))


def _is_scan(page: pymupdf.Page) -> bool:
    """A page drawn, not typed: at most a stamped page number or scanner footer as text,
    and an image over most of the page, or its text drawn letter by letter as small
    images or outlines (Microsoft Print to PDF)."""
    # ponytail: fixed thresholds; a full-page figure or cover with a short caption counts,
    # and so does a drawing of 200 shapes, about three lines of drawn text
    if len(page.get_text().split()) > 10:
        return False
    images = page.get_image_info()
    covered = sum(abs(pymupdf.Rect(i["bbox"]) & page.rect) for i in images)
    return (
        covered >= 0.5 * abs(page.rect)
        or len(images) + len(page.get_cdrawings()) >= 200
    )


def scanned_pages(src: Source, start: int = 1, end: int | None = None) -> list[int]:
    """PDF pages that are scans, whose words the text layer doesn't hold. Nothing is
    OCR'd: every provider is sent the pages themselves and reads them as images."""
    if src.kind != "pdf":
        return []
    end = src.length if end is None else end
    _check_range(src, start, end)
    with pymupdf.open(src.path) as doc:
        return [n for n in range(start, end + 1) if _is_scan(doc[n - 1])]


def scanned_note(src: Source, start: int = 1, end: int | None = None) -> str | None:
    """A note for the user when pages in the range are scans, else None."""
    end = src.length if end is None else end
    if not (scanned := scanned_pages(src, start, end)):
        return None
    return (
        f"note: {len(scanned)} of {end - start + 1} pages are scans (page images). "
        "The LLM reads them as images; nothing is OCR'd."
    )


BOOK_PAGES = 40  # fewer pages of a kind are covers, fold-outs or an insert, not a book


@dataclass(frozen=True)
class Book:
    start: int
    end: int
    why: str  # what changes at its first page; "" for the first book


def _size(page: pymupdf.Page) -> tuple[int, int]:
    """In points, short side first: a landscape page is the same size as a portrait one."""
    short, long = sorted((page.rect.width, page.rect.height))
    return round(short), round(long)


def _size_gap(a: tuple[int, int], b: tuple[int, int]) -> float:
    return sum(abs(x - y) / max(x, y) for x, y in zip(a, b, strict=True))


def _alike(sizes: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """The sizes, with those within 2% of a commoner one replaced by it: the scanned pages
    of one book are not cropped alike."""
    common = {}
    for size, _ in Counter(sizes).most_common():
        common[size] = next(
            (
                c for c in common.values()
                if all(abs(x - y) <= 0.02 * max(x, y) for x, y in zip(size, c, strict=True))
            ),
            size,
        )  # fmt: skip
    return [common[size] for size in sizes]


def _cuts[K](pages: list[K], gap: Callable[[K, K], float]) -> list[tuple[int, K, K]]:
    """(index, kind before, kind after) of each lasting change in the kind of page. Kinds
    that take turns, or come back after an insert, belong to one book."""
    where = defaultdict(list)
    for i, kind in enumerate(pages):
        where[kind].append(i)
    spans = []
    for kind, at in where.items():
        if len(at) >= BOOK_PAGES:
            # blank pages, or a cover like the other book
            stray = 1 + len(at) // 50
            spans.append((at[stray], at[-1 - stray], kind))
    bodies = []
    for span in sorted(spans, key=lambda s: s[:2]):
        if bodies and span[0] <= bodies[-1][1]:
            bodies[-1] = max(bodies[-1], span, key=lambda s: s[1])
        else:
            bodies.append(span)
    cuts = []
    for (_, last, a), (first, _, b) in pairwise(bodies):
        # Covers sit between the two: cut where the pages on each side fit it best.
        misfits = [
            sum(gap(kind, a) for kind in pages[last + 1 : cut])
            + sum(gap(kind, b) for kind in pages[cut : first + 1])
            for cut in range(last + 1, first + 1)
        ]
        cuts.append((last + 1 + misfits.index(min(misfits)), a, b))
    return cuts


def books(src: Source) -> list[Book]:
    """The books a file seems to hold, in order; one Book for an ordinary source. A guess
    from a lasting change of page size, or between scans and typed pages: two books alike
    in both look like one."""
    if src.kind != "pdf":
        return [Book(1, src.length, "")]
    with pymupdf.open(src.path) as doc:
        sizes, scans = zip(
            *((_size(page), _is_scan(page)) for page in doc), strict=True
        )
    starts = {0: ""}
    for cut, a, b in _cuts(_alike(sizes), _size_gap):
        starts[cut] = (
            f"the page size changes from {a[0]}x{a[1]} to {b[0]}x{b[1]} points"
        )
    for start, end in list(pairwise([*starts, src.length])):
        for cut, _, scan in _cuts(list(scans[start:end]), lambda a, b: a != b):
            starts[start + cut] = (
                "scans follow typed pages" if scan else "typed pages follow scans"
            )
    ends = [*sorted(starts), src.length]
    return [Book(s + 1, e, starts[s]) for s, e in pairwise(ends)]


def _books_note(src: Source, found: list[Book]) -> str | None:
    if len(found) == 1:
        return None
    ranges = ", ".join(f"{b.start}-{b.end}" for b in found)
    whys = "; ".join(f"{b.why} at page {b.start}" for b in found[1:])
    return f"{src.path.name} seems to hold {len(found)} books: pages {ranges} ({whys})"


def books_note(src: Source) -> str | None:
    """What to tell the user when the file seems to hold several books, else None."""
    return _books_note(src, books(src))


def check_one_book(
    src: Source, start: int, end: int, *, chapter: bool = False
) -> str | None:
    """Refuse a part of a file that seems to hold several books, unless it is inside one of
    them: then return the note on them. With `chapter`, the part came from the bookmarks,
    which may all be another book's: that is refused wherever it is. For a front end to ask
    before it spends a planning call, and to skip when the user says it is one book."""
    found = books(src)
    note = _books_note(src, found)
    inside = any(b.start <= start and end <= b.end for b in found)
    if note and (chapter or not inside):
        raise advised(
            ValueError(note),
            "; use a page range inside one of them, or say that the file is one book",
            "one_book",
        )
    return note


def slice_pdf(src: Source, start: int, end: int, out: str | Path) -> Path:
    """Write pages start..end to a new PDF, so providers only see the episode's pages."""
    if src.kind != "pdf":
        raise ValueError("Only PDF sources can be sliced")
    _check_range(src, start, end)
    out = Path(out)
    with pymupdf.open(src.path) as doc, pymupdf.open() as part:
        part.insert_pdf(doc, from_page=start - 1, to_page=end - 1)
        part.save(out)
    return out
