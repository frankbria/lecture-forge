"""Chapters for a PDF without bookmarks, read by a fake LLM that sees only the pages it is
sent: it finds a page by the label above it, as the real one is told to."""

import json
import re

import pymupdf
import pytest
from test_plan import episode, plan_json
from test_render import FakeTTS
from test_source import A4, paged_pdf, scanned_pdf, toc_pdf
from test_write import TEMPLATE, critique_reply, draft_reply

from lecture_forge import providers, render
from lecture_forge.cli import main
from lecture_forge.contents import (
    CONFIRM,
    CONTENTS,
    _window,
    check_findable,
    find_chapters,
    save_chapters,
)
from lecture_forge.plan import RULES, PlanError
from lecture_forge.progress import Progress
from lecture_forge.providers import ProviderError
from lecture_forge.source import chapters, chapters_path, open_source, outline

# title: (printed page, page of the PDF). The shift is 5 pages, then 4, then 10.
BOOK = {
    "1 Vectors": (1, 6),
    "2 Fields": (11, 16),
    "3 Waves": (21, 25),
    "4 Light": (41, 51),
    "Index": (51, 61),
}


class Reader:
    """Answers about BOOK from the labels on the pages it is sent."""

    def __init__(self, book=BOOK, first=6, **headings):
        self.book, self.first, self.headings = book, first, headings
        self.calls = []  # the source pages each call was sent

    def __call__(self, system, user, pdf, settings=None):
        with pymupdf.open(pdf) as doc:
            shown = [int(re.search(r"SOURCE PAGE (\d+)", p.get_text())[1]) for p in doc]
        self.calls.append(shown)
        if system == CONTENTS:
            return self.contents()
        assert system == CONFIRM
        return json.dumps({"starts": [self.start(m, shown) for m in re.finditer(
            r"chapter (\d+): '(.+)', source pages (\d+)-(\d+)", user
        )]})  # fmt: skip

    def contents(self):
        listed = [{"title": t, "printed_page": p} for t, (p, _) in self.book.items()]
        return json.dumps({"chapters": listed, "source_page_1": self.first})

    def start(self, asked, shown):
        n, title, page = int(asked[1]), asked[2], self.book[asked[2]][1]
        assert set(range(int(asked[3]), int(asked[4]) + 1)) <= set(shown)
        if page not in shown:
            return {"chapter": n, "source_page": None, "heading": None}
        heading = self.headings.get(f"ch{n}", title.upper())
        return {"chapter": n, "source_page": page, "heading": heading}


@pytest.fixture
def scan(tmp_path):
    return open_source(paged_pdf(tmp_path / "scan.pdf", (70, A4, "s")))


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A style guide, no terminal, and a function that puts an LLM behind the commands."""
    guide = tmp_path / "guide.md"
    guide.write_text(f"## Part 1\nS\n## Part 2\nC\n## Part 3\n```\n{TEMPLATE}\n```\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("STYLE_GUIDE_PATH", str(guide))
    monkeypatch.setenv("LECTURE_FORGE_PROVIDER", "anthropic")
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    return lambda llm: monkeypatch.setitem(providers.PROVIDERS, "anthropic", llm)


def test_chapters_are_found_where_the_shift_changes_partway(scan):
    llm, events = Reader(), []
    found = find_chapters(scan, llm, on_progress=events.append)
    assert found == [(title, page) for title, (_, page) in BOOK.items()]
    front, near, far = llm.calls
    assert front == list(range(1, 41))
    assert near == [*range(4, 9), *range(14, 19), *range(24, 29), *range(44, 49), *range(54, 59)]  # fmt: skip
    # only the two not confirmed yet, moved by the shift of the chapter before them
    assert far == list(range(37, 64))
    assert events == [
        Progress("contents"),
        Progress("confirm", done=0, total=5),
        Progress("confirm", done=3, total=5),
    ]


@pytest.mark.parametrize(
    "pages,where",
    [
        ({}, (14, 18)),  # printed 11, with printed page 1 on page 6
        ({0: 6}, (14, 18)),
        ({0: 6, 2: 30}, (14, 22)),  # shifted by 5 before it and by 9 after it
        ({0: 15, 2: 17}, (16, 16)),  # never past the confirmed ones around it
    ],
)
def test_a_start_is_looked_for_between_the_confirmed_chapters(pages, where):
    window = _window(1, [1, 11, 21], pages, 6, 2, 70)
    assert (window[0], window[-1]) == where


def test_a_shift_that_is_wrong_for_every_chapter_gets_the_wider_look(scan):
    llm = Reader({"1 Vectors": (1, 11), "2 Fields": (11, 21)}, first=6)
    assert find_chapters(scan, llm) == [("1 Vectors", 11), ("2 Fields", 21)]


def test_two_calls_are_enough_when_every_chapter_is_where_it_should_be(scan):
    llm = Reader({"1 Vectors": (1, 6), "2 Fields": (11, 16)})
    assert find_chapters(scan, llm) == [("1 Vectors", 6), ("2 Fields", 16)]
    assert len(llm.calls) == 2


@pytest.mark.parametrize(
    "headings,pages",
    [
        ({"ch2": "Some other title"}, [6, None, 25]),  # not its heading
        ({"ch2": "Fields"}, [6, 16, 25]),  # the number is printed apart
        ({"ch2": None}, [6, None, 25]),
    ],
)
def test_a_start_whose_heading_is_not_the_chapters_is_not_taken(scan, headings, pages):
    book = dict(list(BOOK.items())[:3])
    found = find_chapters(scan, Reader(book, **headings))
    assert [page for _, page in found] == pages


def test_one_word_of_a_long_title_is_not_its_heading(scan):
    title = "1 Special Relativity and Flat Spacetime"
    running = Reader({title: (1, 6)}, ch1="Relativity")
    with pytest.raises(PlanError, match="none of the 1 chapters"):
        find_chapters(scan, running)
    short = Reader({title: (1, 6)}, ch1="Special relativity, flat")
    assert find_chapters(scan, short) == [(title, 6)]


def test_a_page_outside_the_ones_named_for_the_chapter_is_not_taken(scan):
    llm = Reader({"1 Vectors": (1, 6), "2 Fields": (11, 16)})
    real = llm.start
    llm.start = lambda m, shown: (
        real(m, shown) | ({"source_page": 7} if m[1] == "2" else {})
    )
    assert find_chapters(scan, llm) == [("1 Vectors", 6), ("2 Fields", None)]


def test_chapters_never_share_a_page_or_go_backwards(scan):
    llm = Reader({"1 Vectors": (1, 6), "2 Fields": (2, 6)})
    assert find_chapters(scan, llm) == [("1 Vectors", 6), ("2 Fields", None)]


@pytest.mark.parametrize(
    "book,first,message",
    [
        ({}, 6, "no table of contents could be read in the first 40 pages of scan.pdf"),
        (BOOK, None, "no printed page number could be read"),
        (BOOK, 30, "none of the 5 chapters"),
        (BOOK, 1000, "none of the 5 chapters"),  # no such page: nothing to look at
    ],
)
def test_a_book_whose_chapters_cannot_be_found_is_an_error(scan, book, first, message):
    with pytest.raises(PlanError, match=message):
        find_chapters(scan, Reader(book, first))


@pytest.mark.parametrize(
    "bad,problem",
    [
        ("no json", "no JSON object"),
        ('{"chapters": 3}', "chapters is not a list"),
        ('{"chapters": ["x"]}', "chapter 1 needs a title"),
        ('{"chapters": [{"title": "A", "printed_page": "ix"}]}', "whole printed_page"),
        (
            '{"chapters": [{"title": "A", "printed_page": 9}, {"title": "B", "printed_page": 3}]}',
            "chapter 2 starts before",
        ),
        ('{"chapters": [], "source_page_1": "x"}', "source_page_1 must be"),
    ],
)
def test_a_bad_reply_gets_one_repair_round(scan, bad, problem):
    llm, prompts = Reader(), []

    def call(system, user, pdf):
        prompts.append(user)
        return bad if len(prompts) == 1 else llm(system, user, pdf)

    assert find_chapters(scan, call)[0] == ("1 Vectors", 6)
    assert bad in prompts[1] and re.search(problem, prompts[1])
    with pytest.raises(PlanError, match=problem):
        find_chapters(scan, lambda s, u, p: bad)


@pytest.mark.parametrize("failure", [ProviderError("x", "quota"), "not json"])
def test_a_failed_second_look_keeps_what_was_confirmed(scan, failure):
    llm, notes = Reader(), []

    def call(system, user, pdf):
        if len(llm.calls) < 2:
            return llm(system, user, pdf)
        if isinstance(failure, str):
            return failure
        raise failure

    found = find_chapters(scan, call, on_progress=lambda e: notes.append(e.note))
    assert [page for _, page in found] == [6, 16, 25, None, None]
    assert notes[-1].startswith("note: the second look at the pages failed: ")


def test_a_failed_first_look_is_the_error_itself(scan):
    def call(system, user, pdf):
        if system == CONFIRM:
            raise ProviderError("x", "quota")
        return Reader()(system, user, pdf)

    with pytest.raises(ProviderError, match="quota"):
        find_chapters(scan, call)


def test_blank_pages_among_the_first_ones_are_sent_too(tmp_path):
    src = open_source(scanned_pdf(tmp_path / "b.pdf", "bsbs"))
    llm = Reader({"1 Vectors": (1, 2)}, first=2)
    assert find_chapters(src, llm) == [("1 Vectors", 2)]
    assert llm.calls[0] == [1, 2, 3, 4]


def test_turned_pages_are_sent_upright_under_their_label(tmp_path):
    doc = pymupdf.open()
    for turn in (0, 90, 180, 270):
        page = doc.new_page(width=300, height=400)
        page.insert_text((40, 200), "HEADING", rotate=turn)
        page.set_rotation(turn)
    doc.save(tmp_path / "b.pdf")
    seen = []

    def call(system, user, pdf):
        with pymupdf.open(pdf) as sent:
            for page in sent:
                lines = [
                    line["dir"]
                    for block in page.get_text("dict")["blocks"]
                    for line in block["lines"]
                ]
                seen.append([(round(x), round(y)) for x, y in lines])
        return '{"chapters": [], "source_page_1": null}'

    with pytest.raises(PlanError):
        find_chapters(open_source(tmp_path / "b.pdf"), call)
    assert seen == [[(1, 0), (1, 0)]] * 4


def test_there_is_nothing_to_find_in_a_text_or_a_bookmarked_source(tmp_path, scan):
    (tmp_path / "n.md").write_text("# A\n")
    with pytest.raises(ValueError, match="only be found in PDF"):
        check_findable(open_source(tmp_path / "n.md"))
    with pytest.raises(ValueError, match="already has bookmarks"):
        check_findable(open_source(toc_pdf(tmp_path / "t.pdf", 3, [[1, "A", 1]])))
    save_chapters(scan, [("A", None)])
    with pytest.raises(FileExistsError, match="already holds the chapters"):
        check_findable(scan)


# --- the saved file -----------------------------------------------------------------------


def test_saved_chapters_stand_in_for_bookmarks(scan):
    before = scan.path.read_bytes()
    path = save_chapters(scan, [("1 Café: waves", 6), ("2 Fields", 16)])
    assert path.name == "scan.chapters.yaml"
    assert outline(scan) == [(1, "1 Café: waves", 6), (1, "2 Fields", 16)]
    assert chapters(scan) == [("1 Café: waves", 6, 15), ("2 Fields", 16, 70)]
    assert scan.path.read_bytes() == before


def test_a_chapters_file_is_never_overwritten(scan):
    path = chapters_path(scan)
    path.write_text("mine")
    with pytest.raises(FileExistsError, match="it is kept"):
        save_chapters(scan, [("A", 6)])
    assert path.read_text() == "mine"


def test_there_are_no_chapters_while_one_has_no_page(scan):
    save_chapters(scan, [("A", 6), ("B", None), ("C", 30)])
    assert outline(scan) == [(1, "A", 6), (1, "C", 30)]
    assert chapters(scan) == []


def test_the_pdfs_own_bookmarks_win(tmp_path):
    src = open_source(toc_pdf(tmp_path / "t.pdf", 9, [[1, "Own", 2]]))
    save_chapters(src, [("Saved", None)])
    assert outline(src) == [(1, "Own", 2)] and chapters(src) == [("Own", 2, 9)]


@pytest.mark.parametrize(
    "text,message",
    [
        ("- a\n", "isn't a list of chapters"),
        ("chapters: [{title: A}]\n", "isn't a list of chapters"),
        ("chapters: 3\n", "isn't a list of chapters"),
        ("a: [\n", "isn't a list of chapters"),
        ("chapters: [{title: A, page: 71}]\n", "page 71 of 'A'"),
        ("chapters: [{title: A, page: x}]\n", "page 'x' of 'A'"),
        ("chapters: [{title: A, page: 5}, {title: B, page: 5}]\n", "page 5 of 'B'"),
        ("size: 1\nchapters: []\n", "made for another scan.pdf"),
    ],
)
def test_a_saved_file_that_cannot_be_used_says_why(scan, text, message):
    chapters_path(scan).write_text(text)
    with pytest.raises(ValueError, match=message):
        outline(scan)


def test_a_chapters_file_can_be_written_by_hand(scan):
    chapters_path(scan).write_text("chapters:\n- {title: 1984, page: 3}\n")
    assert chapters(scan) == [("1984", 3, 70)]


# --- the commands -------------------------------------------------------------------------


def test_outline_finds_chapters_only_when_asked_then_plan_takes_them(
    scan, project, capsys
):
    llm = Reader()
    sent = []

    def fake(system, user, pdf, settings):
        if system.startswith(RULES):
            sent.append(user)
            return plan_json(episode(16, 24))
        return llm(system, user, pdf)

    project(fake)
    pdf = str(scan.path)
    assert main(["outline", pdf]) == 0
    out = capsys.readouterr().out
    assert "note: 70 of 70 pages are scans (page images): 1-70. " in out
    assert f'contents pages: lecture-forge outline "{pdf}" --find-chapters\n' in out
    assert main(["plan", pdf, "--series", "s", "--chapter", "2", "--auto"]) == 1
    assert f'lecture-forge outline "{pdf}" --find-chapters' in capsys.readouterr().err
    assert llm.calls == []

    assert main(["outline", pdf, "--find-chapters"]) == 0
    out = capsys.readouterr().out
    assert "Reading the contents pages with anthropic..." in out
    assert "Looking for the first page of 2 chapters..." in out
    listed = "1. 1 Vectors  [6]\n2. 2 Fields  [16]\n3. 3 Waves  [25]\n4. 4 Light  [51]\n5. Index  [61]\n"
    assert out.endswith(listed)
    paid = len(llm.calls)
    main(["outline", pdf])
    assert capsys.readouterr().out.endswith(listed)
    assert main(["outline", pdf, "--find-chapters"]) == 1  # not paid for twice
    assert "already holds the chapters" in capsys.readouterr().err
    assert main(["plan", pdf, "--series", "s", "--chapter", "2", "--auto"]) == 0
    assert "Chapter 2: 2 Fields, pages 16-24" in capsys.readouterr().out
    assert "2 Fields [16]" in sent[0] and len(llm.calls) == paid


def test_a_chapter_that_is_not_confirmed_is_reported(scan, project, capsys):
    project(Reader(dict(list(BOOK.items())[:3]), ch2="Something else"))
    pdf = str(scan.path)
    assert main(["outline", pdf, "--find-chapters"]) == 0
    out = capsys.readouterr().out
    saved = chapters_path(scan)
    problem = (
        f"the first page of '2 Fields' couldn't be confirmed. Put it in {saved}, or "
        "delete the entry there; --chapter works after that\n"
    )
    assert out.endswith(f"1 Vectors  [6]\n3 Waves  [25]\nproblem: {problem}")
    assert main(["plan", pdf, "--series", "s", "--chapter", "1", "--auto"]) == 1
    assert capsys.readouterr().err == f"error: {problem}"
    saved.write_text(saved.read_text().replace("page: null", "page: 16"))
    main(["outline", pdf])
    assert capsys.readouterr().out.endswith(
        "1. 1 Vectors  [6]\n2. 2 Fields  [16]\n3. 3 Waves  [25]\n"
    )


@pytest.mark.parametrize(
    "pages,note",
    [
        ("ssss", "note: 4 of 4 pages are scans (page images): 1-4. "),
        ("stss", "note: 3 of 4 pages are scans (page images): 1, 3-4. "),
        ("tttt", None),
    ],
)
def test_every_command_works_on_scanned_mixed_and_text_pdfs(
    tmp_path, project, monkeypatch, capsys, pages, note
):
    pdf = str(scanned_pdf(tmp_path / "b.pdf", pages))

    def fake(system, user, sent, settings):
        with pymupdf.open(sent) as doc:
            assert doc.page_count == 4  # the pages themselves, scans or not
        if system.startswith(RULES):
            return plan_json(episode(1, 4))
        return critique_reply() if "SCRIPT TO REVIEW" in user else draft_reply()

    project(fake)
    monkeypatch.setenv("ELEVENLABS_API_KEY", "k")
    monkeypatch.setenv("ELEVENLABS_VOICE_ID", "voice-1")
    monkeypatch.setenv("LECTURE_FORGE_OUTPUT_DIR", str(tmp_path / "Lectures"))
    tts = FakeTTS()
    monkeypatch.setattr(render, "elevenlabs_tts", lambda s, **kw: tts)
    monkeypatch.setattr(render, "characters_left", lambda s: 100_000)
    for command in (
        ["outline", pdf],
        ["plan", pdf, "--series", "s", "--auto"],
        ["write", "s", "--all", "--auto"],
        ["run", pdf, "--series", "r", "--auto", "--yes"],
    ):
        assert main(command) == 0
        out = capsys.readouterr().out
        assert (note in out) if note else ("note:" not in out), command
    assert (tmp_path / "series/s/episodes/01/script.txt").is_file()
    assert len(list((tmp_path / "Lectures").rglob("*.mp3"))) == 1
