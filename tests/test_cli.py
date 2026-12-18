import subprocess
import sys
from pathlib import Path

import pytest
from test_source import BOOK_TOC, SIZES_CHANGE, scanned_pdf, toc_pdf, two_books

from lecture_forge.cli import main


def test_outline_prints_headings_indented(tmp_path, capsys):
    p = tmp_path / "n.md"
    p.write_text("# A\n## B\n")
    assert main(["outline", str(p)]) == 0
    assert capsys.readouterr().out == "n.md: 2 lines\nA  [1]\n  B  [2]\n"


def test_outline_numbers_the_chapters_of_a_pdf(tmp_path, capsys):
    assert main(["outline", str(toc_pdf(tmp_path / "book.pdf", 10, BOOK_TOC))]) == 0
    assert capsys.readouterr().out == (
        "book.pdf: 10 pages\n1. Ch 1  [1]\n  1.1  [2]\n2. Ch 2  [5]\n3. Index  [9]\n"
    )


def test_outline_leaves_a_bookmark_that_is_no_chapter_unnumbered(tmp_path, capsys):
    toc = [[1, "Cover", 1], [1, "Cover", 1], [2, "Ch 1", 3], [1, "Ch 1", 3], [1, "Back", 2], [1, "Ch 2", 6]]  # fmt: skip
    main(["outline", str(toc_pdf(tmp_path / "book.pdf", 8, toc))])
    assert capsys.readouterr().out.splitlines()[1:] == [
        "1. Cover  [1]",
        "Cover  [1]",
        "  Ch 1  [3]",
        "2. Ch 1  [3]",
        "Back  [2]",
        "3. Ch 2  [6]",
    ]


def test_outline_without_headings_says_so(tmp_path, capsys):
    p = tmp_path / "n.txt"
    p.write_text("plain\n")
    main(["outline", str(p)])
    assert "no bookmarks" in capsys.readouterr().out


def test_bad_source_returns_error_code(tmp_path, capsys):
    assert main(["outline", str(tmp_path / "x.pdf")]) == 1
    assert "error:" in capsys.readouterr().err


def test_os_errors_print_as_error_lines(monkeypatch, capsys):
    from lecture_forge import cli

    def locked(args):
        raise PermissionError("locked by Dropbox")

    monkeypatch.setattr(cli, "cmd_outline", locked)
    assert main(["outline", "x.pdf"]) == 1
    assert "error: locked by Dropbox" in capsys.readouterr().err


def test_outline_notes_scanned_pages(tmp_path, capsys):
    assert main(["outline", str(scanned_pdf(tmp_path / "scan.pdf", "tssb"))]) == 0
    out = capsys.readouterr().out
    assert "note: 2 of 4 pages are scans (page images)" in out
    assert "nothing is OCR'd" in out
    main(["outline", str(scanned_pdf(tmp_path / "text.pdf", "tb"))])
    assert "note:" not in capsys.readouterr().out


def test_outline_reports_several_books_in_one_file(tmp_path, capsys):
    assert main(["outline", str(two_books(tmp_path / "b.pdf"))]) == 0
    assert capsys.readouterr().out.splitlines()[:2] == [
        "b.pdf: 100 pages",
        f"problem: b.pdf seems to hold 2 books: pages 1-50, 51-100 ({SIZES_CHANGE} at page 51)",
    ]


def test_split_shows_the_parts_and_writes_them(tmp_path, capsys):
    path = two_books(tmp_path / "b.pdf")
    assert main(["split", str(path)]) == 0
    first, second = tmp_path / "b (pages 1-50).pdf", tmp_path / "b (pages 51-100).pdf"
    assert capsys.readouterr().out == (
        f"Splitting b.pdf (100 pages):\n  pages 1-50 -> {first}\n"
        f"  pages 51-100 -> {second}\nDone. b.pdf is unchanged.\n"
    )
    assert main(["split", str(path)]) == 1
    assert f"error: {first} already exists" in capsys.readouterr().err
    assert main(["outline", str(second)]) == 0
    assert "problem:" not in capsys.readouterr().out


def test_split_takes_the_ranges_given(tmp_path, capsys):
    path = toc_pdf(tmp_path / "b.pdf", 10, BOOK_TOC)
    assert main(["split", str(path)]) == 1
    assert "error: b.pdf seems to be one book; to split it anyway, give the pages of each part, e.g. --range" in capsys.readouterr().err  # fmt: skip
    assert main(["split", str(path), "--range", "1-4", "five"]) == 1
    assert "--range must look like 12-30, got 'five'" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == [path]
    assert main(["split", str(path), "--range", "1-4", "5-9"]) == 0
    assert {p.name for p in tmp_path.iterdir()} == {
        "b.pdf", "b (pages 1-4).pdf", "b (pages 5-9).pdf"
    }  # fmt: skip


@pytest.mark.parametrize("name", ["lecture-forge", "lforge"])
def test_each_command_name_runs_and_shows_itself(name):
    exe = Path(sys.executable).parent / name
    usage = subprocess.run([exe, "--help"], capture_output=True, text=True, check=False)
    assert usage.returncode == 0
    assert usage.stdout.startswith(f"usage: {name} ")
    bad = subprocess.run([exe, "nonsense"], capture_output=True, text=True, check=False)
    assert bad.returncode == 2
    assert f"{name}: error:" in bad.stderr
