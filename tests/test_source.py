import random

import pymupdf
import pytest

from lecture_forge.source import (
    Book,
    books,
    books_note,
    chapters,
    check_one_book,
    extract_text,
    open_source,
    outline,
    scanned_pages,
    slice_pdf,
    split_parts,
    split_pdf,
)


def scanned_pdf(path, pages):
    """One page per letter: t has text, f text and a figure, s is a scan (a page image,
    no text layer), n a scan with a stamped page number, o an OCR'd scan (a page image
    under an invisible text layer), b is blank. g and v have their text drawn letter by
    letter, as 200 small images or 200 vector paths; d is a drawing of 199 paths."""
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 8, 8), False)
    pix.clear_with(200)
    doc = pymupdf.open()
    for kind in pages:
        page = doc.new_page()
        if kind in "tf":
            page.insert_text((72, 72), "Some words here")
        if kind == "f":
            page.insert_image(pymupdf.Rect(72, 100, 300, 328), pixmap=pix)
        if kind in "sno":
            page.insert_image(page.rect, pixmap=pix)
        if kind == "o":
            ocr = "A group is a set with an operation that is associative. " * 3
            page.insert_textbox(pymupdf.Rect(72, 72, 540, 760), ocr, render_mode=3)
        if kind == "n":
            page.insert_text((72, 820), "12  Scanned by HP 12 Oct 2026 14:32")
        for i in range({"g": 200, "v": 200, "d": 199}.get(kind, 0)):
            x, y = 72 + 10 * (i % 40), 72 + 14 * (i // 40)
            if kind == "g":
                page.insert_image(pymupdf.Rect(x, y, x + 8, y + 8), pixmap=pix)
            else:
                page.draw_line((x, y), (x + 8, y + 8))
    doc.save(path)
    return path


def toc_pdf(path, pages, toc):
    """Blank pages with the given bookmarks: [level, title, page] each."""
    doc = pymupdf.open()
    for _ in range(pages):
        doc.new_page()
    doc.set_toc(toc)
    doc.save(path)
    return path


def paged_pdf(path, *runs, toc=()):
    """A PDF of (count, size, kind) runs of pages: t has typed text, s is a scan, b is
    blank."""
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 8, 8), False)
    doc = pymupdf.open()
    for count, (width, height), kind in runs:
        for _ in range(count):
            page = doc.new_page(width=width, height=height)
            if kind == "t":
                page.insert_text((72, 72), "a b c d e f g h i j k l")
            if kind == "s":
                page.insert_image(page.rect, pixmap=pix)
    doc.set_toc(list(toc))
    doc.save(path)
    return path


OCTAVO, LETTER, A4 = (548, 666), (612, 792), (595, 842)
SIZES_CHANGE = "the page size changes from 548x666 to 612x792 points"


def two_books(path):
    """A scanned book, then a typed one whose bookmarks are the only ones. Each has covers:
    the first book's of their own sizes, the second's images."""
    return paged_pdf(
        path, (1, (548, 766), "s"), (48, OCTAVO, "s"), (1, (548, 742), "s"),
        (2, LETTER, "s"), (48, LETTER, "t"), toc=[[1, "One", 53], [1, "Two", 70]],
    )  # fmt: skip


BOOK_TOC = [[1, "Ch 1", 1], [2, "1.1", 2], [1, "Ch 2", 5], [1, "Index", 9]]


@pytest.fixture
def book(tmp_path):
    """Five-page PDF with two chapters bookmarked, like a real textbook."""
    path = tmp_path / "book.pdf"
    doc = pymupdf.open()
    for n in range(1, 6):
        doc.new_page().insert_text((72, 72), f"Page {n} body")
    doc.set_toc([[1, "Chapter 1", 1], [2, "Section 1.1", 2], [1, "Chapter 2", 4]])
    doc.save(path)
    return path


@pytest.fixture
def notes(tmp_path):
    path = tmp_path / "notes.md"
    path.write_text(
        "# Groups\nintro\n## Cosets\nbody\n```\n# not a heading\n```\n# Rings\nend\n"
    )
    return path


def test_pdf_source_reports_page_count(book):
    src = open_source(book)
    assert src.kind == "pdf" and src.length == 5


def test_text_source_length_is_line_count(notes):
    src = open_source(notes)
    assert src.kind == "text" and src.length == 9


def test_missing_file_is_rejected(tmp_path):
    with pytest.raises(FileNotFoundError):
        open_source(tmp_path / "missing.pdf")


def test_corrupt_pdf_is_a_value_error(tmp_path):
    p = tmp_path / "bad.pdf"
    p.write_text("not a pdf")
    with pytest.raises(ValueError, match="Cannot open"):
        open_source(p)


def test_encrypted_pdf_is_rejected_up_front(tmp_path):
    p = tmp_path / "locked.pdf"
    doc = pymupdf.open()
    doc.new_page()
    doc.save(p, encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="u", owner_pw="o")
    with pytest.raises(ValueError, match="password"):
        open_source(p)


def test_text_is_read_as_utf8(tmp_path):
    p = tmp_path / "n.md"
    p.write_bytes("# Part 1 — Euler’s idea\n".encode())
    assert outline(open_source(p)) == [(1, "Part 1 — Euler’s idea", 1)]


def test_dangling_bookmarks_are_dropped(tmp_path):
    p = tmp_path / "b.pdf"
    doc = pymupdf.open()
    doc.new_page()
    doc.set_toc([[1, "Real", 1], [1, "Nowhere", -1]])
    doc.save(p)
    assert outline(open_source(p)) == [(1, "Real", 1)]


def test_a_bookmark_title_with_line_breaks_is_one_line(tmp_path):
    src = open_source(toc_pdf(tmp_path / "b.pdf", 4, [[1, "Ch 1\r\n  Vectors ", 2]]))
    assert outline(src) == [(1, "Ch 1 Vectors", 2)]
    assert chapters(src) == [("Ch 1 Vectors", 2, 4)]


def test_unsupported_extension_is_rejected(tmp_path):
    p = tmp_path / "book.epub"
    p.write_text("x")
    with pytest.raises(ValueError, match="Unsupported"):
        open_source(p)


def test_pdf_outline_comes_from_bookmarks(book):
    assert outline(open_source(book)) == [
        (1, "Chapter 1", 1),
        (2, "Section 1.1", 2),
        (1, "Chapter 2", 4),
    ]


def test_markdown_outline_skips_code_fences(notes):
    assert outline(open_source(notes)) == [
        (1, "Groups", 1),
        (2, "Cosets", 3),
        (1, "Rings", 8),
    ]


def test_extract_pdf_page_range_is_one_based_inclusive(book):
    text = extract_text(open_source(book), 2, 3)
    assert "Page 2 body" in text and "Page 3 body" in text
    assert "Page 1 body" not in text and "Page 4 body" not in text


def test_extract_whole_source_by_default(notes):
    assert extract_text(open_source(notes)) == notes.read_text()


def test_extract_text_line_range(notes):
    assert extract_text(open_source(notes), 3, 4) == "## Cosets\nbody\n"


@pytest.mark.parametrize("start,end", [(0, 2), (3, 2), (4, 6)])
def test_out_of_range_is_rejected(book, start, end):
    with pytest.raises(ValueError, match="range"):
        extract_text(open_source(book), start, end)


def test_slice_pdf_keeps_only_requested_pages(book, tmp_path):
    out = slice_pdf(open_source(book), 4, 5, tmp_path / "ep.pdf")
    with pymupdf.open(out) as doc:
        assert doc.page_count == 2
        assert "Page 4 body" in doc[0].get_text()


def test_slice_rejects_text_source(notes, tmp_path):
    with pytest.raises(ValueError, match="PDF"):
        slice_pdf(open_source(notes), 1, 2, tmp_path / "x.pdf")


def test_heading_keeps_hashes_that_belong_to_the_title(tmp_path):
    p = tmp_path / "langs.md"
    p.write_text("# C#\n## F# basics ##\n### Closed ###\n")
    assert outline(open_source(p)) == [
        (1, "C#", 1),
        (2, "F# basics", 2),
        (3, "Closed", 3),
    ]


def md_outline(tmp_path, text):
    p = tmp_path / "n.md"
    p.write_text(text, encoding="utf-8")
    return outline(open_source(p))


def test_setext_headings_have_their_level_and_text_line(tmp_path):
    text = "Groups\n======\nintro\n\nCosets  \n---\nbody\n# Rings\n"
    assert md_outline(tmp_path, text) == [
        (1, "Groups", 1),
        (2, "Cosets", 5),
        (1, "Rings", 8),
    ]


def test_a_rule_under_nothing_or_under_a_heading_is_no_heading(tmp_path):
    text = "intro\n\n---\n# Groups\n---\n***\n---\n"
    assert md_outline(tmp_path, text) == [(1, "Groups", 4)]


def test_tilde_fences_hide_headings_until_the_same_fence_closes_them(tmp_path):
    text = (
        "~~~python\n# not a heading\n```\nNot one\n===\n~~~\n# Groups\n"
        "````\n# hidden\n```\n````\n# Rings\n"
    )
    assert md_outline(tmp_path, text) == [(1, "Groups", 7), (1, "Rings", 12)]
    # an underline after a fence underlines the fence, not the text before it
    assert md_outline(tmp_path, "Intro\n```\ncode\n```\n===\n") == []


def test_yaml_front_matter_is_no_heading(tmp_path):
    text = "---\ntitle: Algebra notes\ntags: [math]\n---\nGroups\n======\n"
    assert md_outline(tmp_path, text) == [(1, "Groups", 5)]
    # a leading rule that never closes is no front matter: nothing is hidden
    assert md_outline(tmp_path, "---\nGroups\n======\n") == [(1, "Groups", 2)]


def test_a_note_opening_with_a_rule_is_no_front_matter(tmp_path):
    assert md_outline(tmp_path, "---\n# One\n\n---\n# Two\n") == [
        (1, "One", 2),
        (1, "Two", 5),
    ]


def test_front_matter_after_a_byte_order_mark_is_still_skipped(tmp_path):
    p = tmp_path / "n.md"
    p.write_bytes("---\ntitle: x\n---\n# Real\n".encode("utf-8-sig"))
    assert outline(open_source(p)) == [(1, "Real", 4)]


@pytest.mark.parametrize(
    "line", ["- item one", "* item", "1. first", "2) second", "> quote", "| 1 | 2 |",
             "    indented code", "  list continuation", "<div>"],
)  # fmt: skip
def test_a_rule_under_a_list_quote_table_or_indented_line_is_no_heading(tmp_path, line):
    assert md_outline(tmp_path, f"{line}\n---\n{line}\n===\n") == []


def test_front_matter_ends_before_its_first_blank_line(tmp_path):
    text = "---\nDate: 2026-10-08\n\nGroups\n======\n\nbody\n\n---\n\nRings\n======\n"
    assert md_outline(tmp_path, text) == [(1, "Groups", 4), (1, "Rings", 11)]


def test_an_underline_indented_four_spaces_continues_the_paragraph(tmp_path):
    assert md_outline(tmp_path, "Para\n    ===\nPara\n    ---\n") == []


def test_a_fence_opened_on_a_list_item_line_hides_no_heading_after_it(tmp_path):
    text = (
        "- ```bash\n  # a comment\n  ```\n# Groups\n1. * ~~~\n     # no\n     ~~~\n"
        "# Rings\n- ```inline``` code\n# Fields\n```also inline```\n# Ideals\n"
    )
    assert md_outline(tmp_path, text) == [
        (1, "Groups", 4),
        (1, "Rings", 8),
        (1, "Fields", 10),
        (1, "Ideals", 12),
    ]


def test_a_fence_in_a_list_item_ends_with_the_item(tmp_path):
    text = (
        "- ```python\n  print(1)\n\n  # no\n- Another item\n\n  Cosets\n# Groups\n"
        "1.\t~~~\n\t# no\n# Rings\n"
    )
    assert md_outline(tmp_path, text) == [(1, "Groups", 8), (1, "Rings", 11)]


def test_a_heading_in_an_html_comment_is_left_out(tmp_path):
    text = (
        "# Groups\n<!--\n## Cut for now\n\nOld\n---\n-->\n## Cosets\n"
        "<!-- one line -->\n## Orders\nprose <!-- not\n## Lagrange\n"
        "```\n<!--\n```\n## Rings\n"
    )
    assert md_outline(tmp_path, text) == [
        (1, "Groups", 1),
        (2, "Cosets", 8),
        (2, "Orders", 10),
        (2, "Lagrange", 12),
        (2, "Rings", 16),
    ]
    # never closed, but it ends with its list item
    assert md_outline(tmp_path, "- item\n  <!--\n  note\n\n# Groups\n") == [
        (1, "Groups", 5)
    ]


def test_a_separator_under_a_paragraph_of_plain_text_is_no_heading(tmp_path):
    text = (
        "1. a list item\nthat ends here.\n-----\n"
        "A paragraph that wraps\nover three\nlines.\n------\n"
        "Groups\n======\nCosets\n------\n\nRings\n=====\n"
        "=====\nFields\n=====\n"
    )
    p = tmp_path / "book.txt"
    p.write_text(text, encoding="utf-8")
    assert outline(open_source(p)) == [
        (1, "Groups", 8),
        (2, "Cosets", 10),
        (1, "Rings", 13),
        (1, "Fields", 16),
    ]
    # in Markdown the same underline does make a heading, of the paragraph's last line
    assert (2, "lines.", 6) in md_outline(tmp_path, text)


def test_scanned_pages_are_page_images_with_at_most_a_stamped_number(tmp_path):
    src = open_source(scanned_pdf(tmp_path / "scan.pdf", "tsbsfno"))
    # blank, figure and OCR'd pages are no scans; one with a stamped page number is
    assert scanned_pages(src) == [2, 4, 6]
    assert len(extract_text(src, 7, 7).split()) == 33  # counted like any text page
    assert scanned_pages(src, 3, 4) == [4]
    assert extract_text(src, 2, 2).strip() == ""  # what the planner can't count


def test_text_drawn_letter_by_letter_is_a_scan_too(tmp_path):
    """Microsoft Print to PDF leaves no text layer: each letter is a small image or an
    outline. Those pages cover little of the page, so they are told by how many there are."""
    src = open_source(scanned_pdf(tmp_path / "printed.pdf", "gvdb"))
    assert extract_text(src).strip() == ""  # no page has a word to count
    assert scanned_pages(src) == [1, 2]  # not the 199-path drawing or the blank page


def test_text_sources_have_no_scanned_pages(notes):
    assert scanned_pages(open_source(notes)) == []


# --- chapters: what --chapter N counts ------------------------------------------------


def test_chapters_are_the_top_level_bookmarks_each_up_to_the_next(tmp_path):
    src = open_source(toc_pdf(tmp_path / "b.pdf", 10, BOOK_TOC))
    assert chapters(src) == [("Ch 1", 1, 4), ("Ch 2", 5, 8), ("Index", 9, 10)]


def test_one_chapter_runs_to_the_last_page(tmp_path):
    src = open_source(toc_pdf(tmp_path / "b.pdf", 6, [[1, "Only", 3], [2, "Sec", 4]]))
    assert chapters(src) == [("Only", 3, 6)]


def test_a_bookmark_not_after_the_chapter_before_it_starts_no_chapter(tmp_path):
    toc = [[1, "Cover", 1], [1, "Title", 1], [1, "Ch 1", 3], [1, "Back", 2], [1, "Ch 2", 6]]  # fmt: skip
    src = open_source(toc_pdf(tmp_path / "b.pdf", 8, toc))
    assert chapters(src) == [("Cover", 1, 2), ("Ch 1", 3, 5), ("Ch 2", 6, 8)]


def test_sources_without_top_level_bookmarks_have_no_chapters(tmp_path, notes):
    assert chapters(open_source(notes)) == []  # headings aren't chapters: use --range
    assert chapters(open_source(toc_pdf(tmp_path / "plain.pdf", 3, []))) == []
    dangling = toc_pdf(tmp_path / "d.pdf", 3, [[1, "Nowhere", -1], [2, "Sec", 2]])
    assert chapters(open_source(dangling)) == []


# --- several books in one file ----------------------------------------------------------


def test_two_books_in_one_file_split_at_the_second_ones_cover(tmp_path):
    src = open_source(two_books(tmp_path / "b.pdf"))
    assert books(src) == [Book(1, 50, ""), Book(51, 100, SIZES_CHANGE)]
    assert books_note(src) == (
        f"b.pdf seems to hold 2 books: pages 1-50, 51-100 ({SIZES_CHANGE} at page 51)"
    )


@pytest.mark.parametrize(
    "first,second,why",
    [("s", "t", "typed pages follow scans"), ("t", "s", "scans follow typed pages")],
)
def test_books_of_one_page_size_are_told_by_scans(tmp_path, first, second, why):
    # a blank page in the scanned book is no scan: it doesn't hide the change
    runs = [(60, A4, first), (60, A4, second)]
    blank = 0 if first == "s" else 1
    count, size, kind = runs[blank]
    runs[blank : blank + 1] = [(5, size, kind), (1, size, "b"), (count - 6, size, kind)]
    src = open_source(paged_pdf(tmp_path / "b.pdf", *runs))
    assert books(src) == [Book(1, 60, ""), Book(61, 120, why)]


@pytest.mark.parametrize(
    "runs",
    [
        [(45, OCTAVO, "t"), (45, LETTER, "s"), (45, LETTER, "t")],
        [(45, OCTAVO, "s"), (45, OCTAVO, "t"), (45, LETTER, "t")],
    ],
)
def test_three_books_told_by_size_and_by_scans(tmp_path, runs):
    src = open_source(paged_pdf(tmp_path / "b.pdf", *runs))
    assert [(b.start, b.end) for b in books(src)] == [(1, 45), (46, 90), (91, 135)]


def test_a_cover_goes_to_the_book_its_size_is_closer_to(tmp_path):
    back, front = (550, 700), (640, 820)
    runs = [(45, OCTAVO, "t"), (1, back, "t"), (1, front, "t"), (45, LETTER, "t")]
    src = open_source(paged_pdf(tmp_path / "b.pdf", *runs))
    assert books(src) == [Book(1, 46, ""), Book(47, 92, SIZES_CHANGE)]


def test_pages_cropped_a_little_apart_count_together(tmp_path):
    crops = [(1, (548 + i % 5, 666 - i % 7), "s") for i in range(60)]
    src = open_source(paged_pdf(tmp_path / "b.pdf", *crops, (40, LETTER, "s")))
    assert [(b.start, b.end) for b in books(src)] == [(1, 60), (61, 100)]


@pytest.mark.parametrize("first,back", [(40, 1), (100, 3)])
def test_back_pages_the_size_of_the_first_book_hide_nothing(tmp_path, first, back):
    runs = [(first, OCTAVO, "t"), (40, LETTER, "t"), (back, OCTAVO, "t")]
    src = open_source(paged_pdf(tmp_path / "b.pdf", *runs))
    second = Book(first + 1, src.length, SIZES_CHANGE)
    assert books(src) == [Book(1, first, ""), second]


def test_an_insert_does_not_stand_for_the_book_around_it(tmp_path):
    runs = [(50, OCTAVO, "t"), (45, A4, "t"), (50, OCTAVO, "t"), (50, LETTER, "t")]
    src = open_source(paged_pdf(tmp_path / "b.pdf", *runs))
    assert books(src) == [Book(1, 145, ""), Book(146, 195, SIZES_CHANGE)]


@pytest.mark.parametrize(
    "runs",
    [
        [(1, (500, 700), "s"), (100, A4, "t"), (1, (510, 710), "s")],  # covers
        [(50, A4, "t"), (3, (842, 595), "t"), (2, (842, 1191), "t"), (50, A4, "t")],
        [(50, A4, "t"), (45, A4, "s"), (50, A4, "t")],  # a scanned insert
        [(50, A4, "t"), (45, LETTER, "s"), (50, A4, "t")],  # of its own size
        [(90, A4, "t"), (39, LETTER, "s")],  # too short to be a book
        [(50, (548, 666), "s"), (50, (551, 664), "s")],  # scans cropped a little apart
        [(40, (600, 800), "s"), (40, (609, 812), "s")],  # 1.5% each way
        [(50, A4, "t"), (50, (842, 595), "t")],  # turned pages
        [(30, A4, "b"), (80, A4, "t")],  # blank pages
        [(5, A4, "t")],
    ],
)
def test_one_book_is_not_taken_for_several(tmp_path, runs):
    src = open_source(paged_pdf(tmp_path / "b.pdf", *runs))
    assert books(src) == [Book(1, src.length, "")]
    assert books_note(src) is None
    assert check_one_book(src, 1, src.length, chapter=True) is None


def test_a_text_source_is_one_book(notes):
    src = open_source(notes)
    assert books(src) == [Book(1, src.length, "")]


@pytest.mark.parametrize("start,end", [(1, 100), (50, 51), (40, 60)])
def test_a_part_over_two_books_is_refused(tmp_path, start, end):
    src = open_source(two_books(tmp_path / "b.pdf"))
    with pytest.raises(
        ValueError,
        match="2 books.*; split it into one file per book, use a page range inside one",
    ):
        check_one_book(src, start, end)


@pytest.mark.parametrize("start,end", [(1, 50), (51, 100), (60, 69)])
def test_a_part_inside_one_book_is_refused_only_as_a_chapter(tmp_path, start, end):
    src = open_source(two_books(tmp_path / "b.pdf"))
    assert check_one_book(src, start, end) == books_note(src)
    with pytest.raises(ValueError, match="seems to hold 2 books"):
        check_one_book(src, start, end, chapter=True)


# --- splitting --------------------------------------------------------------------------


def split(src, ranges=None):
    parts = split_parts(src, ranges)
    split_pdf(src, parts)
    return [open_source(out) for _, _, out in parts]


def looks(path, start, end):
    """The text and the pixels of pages start..end."""
    with pymupdf.open(path) as doc:
        return [
            (doc[i].rect, doc[i].get_text(), doc[i].get_pixmap().samples)
            for i in range(start - 1, end)
        ]


def test_split_writes_each_book_with_its_own_bookmarks(tmp_path):
    src = open_source(two_books(tmp_path / "b.pdf"))
    before = src.path.read_bytes()
    first, second = split(src)
    assert (first.path.name, second.path.name) == (
        "b (pages 1-50).pdf", "b (pages 51-100).pdf"
    )  # fmt: skip
    assert looks(first.path, 1, first.length) == looks(src.path, 1, 50)
    assert looks(second.path, 1, second.length) == looks(src.path, 51, 100)
    assert outline(first) == []
    assert chapters(second) == [("One", 3, 19), ("Two", 20, 50)]
    assert books_note(first) is None and books_note(second) is None
    assert src.path.read_bytes() == before


def test_split_leaves_out_the_other_parts_data(tmp_path):
    doc = pymupdf.open()
    noise = pymupdf.Pixmap(pymupdf.csRGB, 200, 200, random.Random(1).randbytes(120_000), False)  # fmt: skip
    doc.new_page().insert_image(pymupdf.Rect(0, 0, 200, 200), pixmap=noise)
    doc.new_page().insert_text((72, 72), "small")
    doc.save(tmp_path / "b.pdf")
    _, small = split(open_source(tmp_path / "b.pdf"), [(1, 1), (2, 2)])
    assert small.path.stat().st_size < 20_000


def test_a_bookmark_whose_parent_is_in_another_part_moves_up(tmp_path):
    toc = [
        [1, "All", 1], [2, "A", 2], [3, "A.1", 3], [2, "B", 6], [3, "B.1", 7],
        [2, "C", 8], [1, "Nowhere", -1], [1, "Index", 9],
    ]  # fmt: skip
    src = open_source(toc_pdf(tmp_path / "b.pdf", 10, toc))
    first, second = split(src, [(1, 5), (6, 10)])
    assert outline(first) == [(1, "All", 1), (2, "A", 2), (3, "A.1", 3)]
    assert outline(second) == [(1, "B", 1), (2, "B.1", 2), (1, "C", 3), (1, "Index", 4)]


def test_a_bookmark_that_moves_up_does_not_join_the_one_before_it(tmp_path):
    toc = [[1, "Intro", 2], [1, "Part", 1], [2, "Chapter", 3], [3, "Section", 4]]
    (part,) = split(open_source(toc_pdf(tmp_path / "b.pdf", 5, toc)), [(2, 4)])
    assert outline(part) == [(1, "Intro", 1), (1, "Chapter", 2), (2, "Section", 3)]


@pytest.mark.parametrize(
    "ranges,message",
    [
        ([(1, 3), (3, 5)], "1-3 and 3-5 overlap"),
        ([(4, 5), (1, 4)], "1-4 and 4-5 overlap"),
        ([(1, 2), (3, 6)], "Bad range 3-6"),
        ([(0, 2)], "Bad range 0-2"),
        ([(3, 2)], "Bad range 3-2"),
        (None, "book.pdf seems to be one book; give the page range"),
    ],
)
def test_split_refuses_bad_ranges_and_a_single_book(book, ranges, message):
    with pytest.raises(ValueError, match=message):
        split_parts(open_source(book), ranges)


def test_split_rejects_a_text_source(notes):
    with pytest.raises(ValueError, match="Only PDF"):
        split_parts(open_source(notes), [(1, 2)])


def test_split_never_overwrites_and_leaves_no_half_split(book):
    src = open_source(book)
    parts = split_parts(src, [(1, 3), (4, 5)])
    (_, _, first), (_, _, second) = parts
    second.write_text("mine")
    with pytest.raises(FileExistsError, match="already exists"):
        split_parts(src, [(1, 3), (4, 5)])
    with pytest.raises(FileExistsError):  # it appeared after the parts were shown
        split_pdf(src, parts)
    assert second.read_text() == "mine" and not first.exists()
