"""Chapters for a PDF without bookmarks: the LLM reads the book's contents pages, then each
chapter's start is confirmed on the page itself. Costs two LLM calls, or three when some
starts aren't where the contents pages put them."""

import os
import re
import tempfile
from collections.abc import Callable
from pathlib import Path

import pymupdf
import yaml

from lecture_forge.plan import Call, PlanError, parse_plan, save
from lecture_forge.progress import OnProgress, Progress, ignore, tell
from lecture_forge.providers import ProviderError
from lecture_forge.source import Source, chapters_path, outline

FRONT = 40  # pages searched for the contents, and for a printed page number
NEAR, FAR = 2, 8  # pages looked at each side of where a chapter should start

LABELS = """Each attached page has a label above it, "SOURCE PAGE n". Always give that
number for a page, never the page number printed in the book, unless asked for it."""

CONTENTS = f"""You find the chapters of a book from its table of contents. The first pages
of the book are attached. {LABELS}

List every chapter, appendix and back-matter section (bibliography, index) in the table of
contents, in order, as printed, with its number or letter in the title. Leave out parts,
the sections inside chapters, and front matter with roman page numbers. "printed_page" is
the page number the table of contents gives.

"source_page_1" is the source page on which the book's printed page 1 falls. Work it out
from an attached page whose printed arabic number you can read: its source page, minus its
printed number, plus 1. Use null if you can't read any.

Return only a JSON object, no other text. Use an empty list if there is no table of
contents; never list a chapter you can't read there.
{{"chapters": [{{"title": "1 Vectors", "printed_page": 1}}], "source_page_1": 13}}
"""

CONFIRM = f"""You check on which page each chapter of a book starts. Some pages of the book
are attached. {LABELS}

For each chapter you are asked about, look at the source pages named for it and find the one
where the chapter opens, with its title printed as a heading. A running head at the top of
an ordinary page is not an opening. Copy the heading, number and title, exactly as that page
prints it. Use null for both if none of those pages shows the opening; never work the page
out from page numbers.

Return only a JSON object, no other text:
{{"starts": [{{"chapter": 1, "source_page": 13, "heading": "1 Vectors"}}]}}
"""

HEADER = """# The chapters of {name}, read from its contents pages. Edit freely: "page" is the
# page of the PDF, not the number printed on it. Where it is null, the start couldn't be
# confirmed: put the page in, or delete the entry. Delete this file to find them again.

"""


def check_findable(src: Source) -> None:
    """Refuse to look for chapters where there is no need or no way to keep them, before an
    LLM call is spent."""
    if src.kind != "pdf":
        raise ValueError("Chapters can only be found in PDF sources")
    path = chapters_path(src)
    if path.exists():
        raise FileExistsError(f"{path} already holds the chapters; delete it first")
    if outline(src):
        raise ValueError(f"{src.path.name} already has bookmarks")
    if not os.access(path.parent, os.W_OK):
        raise PermissionError(f"can't write {path}")


def _labelled(src: Source, pages: list[int], out: Path) -> Path:
    """The pages as a PDF, each under a label with its number: counting pages in a long PDF
    is what a model gets wrong."""
    band = 30
    with pymupdf.open(src.path) as doc, pymupdf.open() as part:
        for n in pages:
            page = doc[n - 1]
            width, height = page.rect.width, page.rect.height
            new = part.new_page(width=width, height=height + band)
            new.show_pdf_page(
                pymupdf.Rect(0, band, width, height + band), doc, n - 1,
                rotate=-page.rotation,
            )  # fmt: skip
            new.insert_text((10, 20), f"SOURCE PAGE {n}", fontsize=16)
        part.save(out, garbage=3)
    return out


def _ask[T](
    src: Source, call: Call, system: str, user: str, pages: list[int],
    read: Callable[[dict], T],
) -> T:  # fmt: skip
    """read() of the JSON reply about those pages; one repair round if it can't be read."""
    with tempfile.TemporaryDirectory() as tmp:
        pdf = _labelled(src, pages, Path(tmp) / "source.pdf")
        prompt = user
        for attempt in range(2):
            reply = call(system, prompt, pdf)
            try:
                return read(parse_plan(reply))
            except PlanError as e:
                if attempt:
                    raise
                prompt = (
                    f"{user}\n\nYour previous reply:\n{reply}\n\nIt has this problem: "
                    f"{e}. Return a corrected JSON object only."
                )


def _read_contents(reply: dict) -> tuple[list[tuple[str, int]], int | None]:
    """(title, printed page) of each chapter, and the source page of printed page 1."""
    found, entries = [], reply.get("chapters")
    if not isinstance(entries, list):
        raise PlanError("chapters is not a list")
    for i, e in enumerate(entries, 1):
        title, page = (
            (e.get("title"), e.get("printed_page")) if isinstance(e, dict) else (0, 0)
        )
        if not isinstance(title, str) or not title.strip() or type(page) is not int:
            raise PlanError(f"chapter {i} needs a title and a whole printed_page")
        if found and page < found[-1][1]:
            raise PlanError(f"chapter {i} starts before the one above it")
        found.append((" ".join(title.split()), page))
    first = reply.get("source_page_1")
    if first is not None and type(first) is not int:
        raise PlanError("source_page_1 must be a whole number or null")
    return found, first


def _read_starts(reply: dict) -> dict[int, tuple[int, str]]:
    """{chapter: (source page, heading)} of the starts the model saw."""
    starts = reply.get("starts")
    if not isinstance(starts, list) or not all(isinstance(s, dict) for s in starts):
        raise PlanError("starts is not a list of objects")
    return {
        s["chapter"]: (s["source_page"], s["heading"])
        for s in starts
        if type(s.get("chapter")) is int
        and type(s.get("source_page")) is int
        and isinstance(s.get("heading"), str)
    }


def _same_title(title: str, heading: str) -> bool:
    """At least half the title's words are in the heading: the contents and the page rarely
    print a chapter's title quite alike."""
    words, seen = (re.findall(r"\w+", s.casefold()) for s in (title, heading))
    return bool(words) and 2 * sum(w in seen for w in words) >= len(words)


def _window(
    i: int, printed: list[int], pages: dict[int, int], first: int, reach: int, last: int
) -> range:
    """Where chapter i should start: its printed page, moved by as much as the confirmed
    chapters around it are (the shift can change partway through a book), give or take."""
    before = max((j for j in pages if j < i), default=None)
    after = min((j for j in pages if j > i), default=None)
    shifts = [pages[j] - printed[j] for j in (before, after) if j is not None]
    shifts = shifts or [first - 1]
    lo = 1 if before is None else pages[before] + 1
    hi = last if after is None else pages[after] - 1
    return range(
        max(lo, printed[i] + min(shifts) - reach),
        min(hi, printed[i] + max(shifts) + reach) + 1,
    )


def find_chapters(
    src: Source, call: Call, *, on_progress: OnProgress = ignore
) -> list[tuple[str, int | None]]:
    """(title, first page) of each chapter in the book's table of contents; the page is None
    where no page looked at shows the chapter's opening. Nothing is saved: save_chapters."""
    check_findable(src)
    on_progress(Progress("contents"))
    front = list(range(1, min(FRONT, src.length) + 1))
    user = f"Source: {src.path.name}, pages 1-{front[-1]} of {src.length}."
    listed, first = _ask(src, call, CONTENTS, user, front, _read_contents)
    if not listed or first is None:
        what = "printed page number" if listed else "table of contents"
        raise PlanError(
            f"no {what} could be read in the first {front[-1]} pages of {src.path.name}"
        )
    titles, printed = [t for t, _ in listed], [p for _, p in listed]
    pages: dict[int, int] = {}  # chapter index: confirmed page
    for reach in (NEAR, FAR):
        windows = {
            i: w
            for i in range(len(titles))
            if i not in pages
            and (w := _window(i, printed, pages, first, reach, src.length))
        }
        if not windows:
            continue
        on_progress(Progress("confirm", done=len(pages), total=len(titles)))
        asked = "\n".join(
            f"chapter {i + 1}: {titles[i]!r}, source pages {w[0]}-{w[-1]}"
            for i, w in windows.items()
        )
        shown = sorted({n for w in windows.values() for n in w})
        try:
            starts = _ask(src, call, CONFIRM, asked, shown, _read_starts)
        except (PlanError, ProviderError) as e:
            if not pages:
                raise
            # what the calls before this one confirmed is paid for: keep it
            tell(on_progress, f"note: the second look at the pages failed: {e}")
            break
        for i, window in windows.items():
            page, heading = starts.get(i + 1, (0, ""))
            earlier = max((p for j, p in pages.items() if j < i), default=0)
            if page in window and page > earlier and _same_title(titles[i], heading):
                pages[i] = page
    if not pages:
        raise PlanError(
            f"none of the {len(titles)} chapters in the table of contents of "
            f"{src.path.name} could be confirmed on its page"
        )
    return [(title, pages.get(i)) for i, title in enumerate(titles)]


def save_chapters(src: Source, found: list[tuple[str, int | None]]) -> Path:
    """Keep the chapters in a file beside the PDF, which is never changed itself."""
    path = chapters_path(src)
    if path.exists():  # made, perhaps by hand, while the LLM was reading
        raise FileExistsError(f"{path} already holds the chapters; it is kept")
    data = {
        "size": src.path.stat().st_size,  # tells another PDF by the same name
        "chapters": [{"title": title, "page": page} for title, page in found],
    }
    body = yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=100)
    save(path, HEADER.format(name=src.path.name) + body)
    return path
