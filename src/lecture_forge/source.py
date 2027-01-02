"""Load source material. Locations are 1-based and inclusive: pages for PDFs, lines for text."""

import re
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import Literal

import pymupdf
import yaml

from lecture_forge.errors import advised

TEXT_SUFFIXES = {".md", ".markdown", ".txt"}
HEADING = re.compile(
    r"^(#{1,6})\s+(.+?)(?:\s+#+)?\s*$"
)  # closing #s need a space before them
# May open on a list item's own line; ```x``` on one line is inline code, not a fence.
FENCE = re.compile(r"^\s*((?:(?:[-+*]|\d+[.)])\s+)*)(`{3,}(?!.*`)|~{3,})")
# Opens an HTML comment, up to the line with -->. An indented one may be in a list item,
# which would end it too, so it isn't skipped.
COMMENT = re.compile(r"<!--")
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


def chapters_path(src: Source) -> Path:
    """Where the chapters found for a PDF without bookmarks are kept."""
    return src.path.with_name(f"{src.path.stem}.chapters.yaml")


def saved_chapters(src: Source) -> list[tuple[str, int | None]]:
    """(title, first page) of each chapter in that file, which the owner may have edited;
    the page is None where it isn't known. Empty without a file."""
    path = chapters_path(src)
    if not path.is_file():
        return []
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        size = data.get("size")
        found = [
            (" ".join(str(c["title"]).split()), c["page"]) for c in data["chapters"]
        ]
    except (yaml.YAMLError, AttributeError, KeyError, TypeError) as e:
        raise ValueError(f"{path} isn't a list of chapters with title and page") from e
    if size not in (None, src.path.stat().st_size):
        raise ValueError(f"{path} was made for another {src.path.name}; delete it")
    last = 0
    for title, page in found:
        if page is None:
            continue
        if type(page) is not int or not last < page <= src.length:
            raise ValueError(
                f"{path}: page {page!r} of {title!r} must be a page of the PDF "
                f"(1-{src.length}) after the chapter before it"
            )
        last = page
    return found


def unplaced_chapters(src: Source) -> list[str]:
    """Titles of the saved chapters whose first page isn't known."""
    return [title for title, page in saved_chapters(src) if page is None]


def outline(src: Source) -> list[tuple[int, str, int]]:
    """(level, title, location) for each PDF bookmark or Markdown heading. A PDF without
    bookmarks has the chapters saved for it, if any."""
    if src.kind == "pdf":
        with pymupdf.open(src.path) as doc:
            entries = [  # a title can hold line breaks: keep each entry on one line
                (lvl, " ".join(title.split()), page)
                for lvl, title, page in doc.get_toc()
                if page >= 1
            ]
        return entries or [(1, t, page) for t, page in saved_chapters(src) if page]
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
    # In plain text a row of dashes under a paragraph is a separator: only a line on its
    # own can be a title there.
    plain = src.path.suffix.lower() == ".txt"
    # text: (line, title) of the line an underline below it would make a heading
    # fence: what opened the code block or comment this line is in; para: the line above
    # is in a paragraph; item: how far in a list item's text starts, if the fence opened
    # on the item's own line
    entries, fence, text, para, item = [], "", None, False, 0
    for n, line in enumerate(lines[start:], start + 1):
        s, above, para = line.strip(), para, False
        if fence == "<!--":
            fence = "" if "-->" in line else fence
            continue
        wide = line.expandtabs(4)
        # A fence opened on a list item's line ends with the item, closed or not.
        if s and len(wide) - len(wide.lstrip()) < item:
            fence, item = "", 0
        # A fence closes only on the same character, at least as long, nothing after.
        if fence:
            fence = "" if s.startswith(fence) and set(s) == {fence[0]} else fence
            continue
        if m := FENCE.match(line):
            fence, text = m[2], None
            item = len(line[: m.start(2)].expandtabs(4)) if m[1] else 0
        elif COMMENT.match(line):
            fence, text = "" if "-->" in line else "<!--", None
        elif m := HEADING.match(line):
            entries.append((len(m[1]), m[2], n))
            text = None
        elif text and (u := SETEXT.match(line)):
            entries.append((1 if u[1][0] == "=" else 2, text[1], text[0]))
            text = None
        else:  # blank lines and rules are no heading text
            para = bool(s) and not RULE.match(line) and not SETEXT.match(line)
            title = para and not NOT_TEXT.match(line) and not (plain and above)
            text = (n, s) if title else None
    return entries


def chapters(src: Source) -> list[tuple[str, int, int]]:
    """(title, first page, last page) of each top-level PDF bookmark, in order: chapter
    N is the Nth of them, whatever number the book prints. Text sources have none. Nor has
    a PDF while a saved chapter has no page: the numbers after it would be wrong, and the
    chapter before it would run on."""
    if src.kind != "pdf":
        return []
    with pymupdf.open(src.path) as doc:
        bookmarked = any(page >= 1 for _, _, page in doc.get_toc())
    if not bookmarked and unplaced_chapters(src):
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
    breaks = [i for i, (a, b) in enumerate(pairwise(scanned), 1) if b > a + 1]
    runs = [scanned[i:j] for i, j in pairwise([0, *breaks, len(scanned)])]
    where = ", ".join(f"{r[0]}-{r[-1]}" if len(r) > 1 else f"{r[0]}" for r in runs)
    return (
        f"note: {len(scanned)} of {end - start + 1} pages are scans (page images): {where}. "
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
            "; split it into one file per book, use a page range inside one of them, "
            "or say that the file is one book",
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


def split_parts(
    src: Source, ranges: list[tuple[int, int]] | None = None
) -> list[tuple[int, int, Path]]:
    """(first page, last page, new file beside the source) of each part to split a PDF
    into: the books it seems to hold, or the ranges given. Writes nothing, so a front end
    can show the parts first."""
    if src.kind != "pdf":
        raise ValueError("Only PDF sources can be split")
    if ranges is None:
        ranges = [(b.start, b.end) for b in books(src)]
        if len(ranges) == 1:
            raise advised(
                ValueError(f"{src.path.name} seems to be one book"),
                "; give the page range of each part to split it anyway",
                "split_ranges",
            )
    for start, end in ranges:
        _check_range(src, start, end)
    for (a, b), (c, d) in pairwise(sorted(ranges)):
        if c <= b:
            raise ValueError(f"Page ranges {a}-{b} and {c}-{d} overlap")
    parts = [
        (a, b, src.path.with_name(f"{src.path.stem} (pages {a}-{b}).pdf"))
        for a, b in ranges
    ]
    for _, _, out in parts:
        if out.exists():
            raise FileExistsError(f"{out} already exists; move or delete it first")
    return parts


def _part_toc(toc: list[list], start: int, end: int) -> list[list]:
    """The bookmarks on pages start..end, renumbered. One whose parent is on another part's
    page moves up a level: pymupdf's own select() would drop it."""
    kept, parents = [], []
    for level, title, page in toc:
        while parents and parents[-1][0] >= level:
            parents.pop()
        inside = start <= page <= end
        if inside:
            kept.append([1 + sum(k for _, k in parents), title, page - start + 1])
        parents.append((level, inside))
    return kept


def split_pdf(src: Source, parts: list[tuple[int, int, Path]]) -> None:
    """Write each of split_parts() as a PDF with its own bookmarks. Never overwrites a file;
    if one can't be written, none of the parts is left behind."""
    written = []
    try:
        for start, end, out in parts:
            with pymupdf.open(src.path) as doc:
                toc = _part_toc(doc.get_toc(), start, end)
                doc.select(range(start - 1, end))
                doc.set_toc(toc)
                data = doc.tobytes(garbage=3)  # without the other parts' pages
            with out.open("xb") as f:
                written.append(out)
                f.write(data)
    except BaseException:  # Ctrl-C too
        for out in written:
            out.unlink()
        raise
