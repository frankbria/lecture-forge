import functools
import io
import json
import math
import os
import subprocess
import wave
from array import array
from pathlib import Path

import pytest
import yaml

from lecture_forge import render as r
from lecture_forge.cli import main
from lecture_forge.plan import load_plan
from lecture_forge.render import (
    RenderError,
    char_limit,
    render_episode,
    safe_filename,
    split_text,
)
from lecture_forge.write import episode_dir


@pytest.fixture(scope="session")
def beep(tmp_path_factory):
    """A real 0.4 s MP3, as ElevenLabs would return for one piece."""
    p = tmp_path_factory.mktemp("audio") / "beep.mp3"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=0.4",
         "-ar", "44100", "-b:a", "128k", str(p)], check=True,
    )  # fmt: skip
    return p.read_bytes()


def probe(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration:format_tags",
         "-of", "json", str(path)], capture_output=True, text=True, check=True,
    )  # fmt: skip
    fmt = json.loads(out.stdout)["format"]
    return float(fmt["duration"]), {
        k.lower(): v for k, v in fmt.get("tags", {}).items()
    }


TONE, GAP = 0.3, 0.3  # FakeTTS speaks each paragraph as a 0.3 s tone, 0.3 s apart


def speak(texts, lead=0.02, gap=GAP, shift=0.1):
    """(PCM, alignment) as ElevenLabs returns one request: a tone per paragraph with `gap`
    of silence between, a short lead, no tail. Like the real times, the alignment starts
    each paragraph `shift` early, inside the pause."""
    rate = r.RATE
    tone = array("h", (int(9000 * math.sin(2 * math.pi * 440 * i / rate)) for i in range(int(TONE * rate))))  # fmt: skip
    pcm, chars, starts, ends = array("h", bytes(2 * int(lead * rate))), [], [], []
    for k, text in enumerate(texts):
        t0 = len(pcm) / rate
        pcm += tone
        span = [t0 - (shift if k else 0), t0 + TONE]
        step = (span[1] - span[0]) / len(text)
        for i, c in enumerate(text):
            chars.append(c)
            starts.append(span[0] + i * step)
            ends.append(span[0] + (i + 1) * step)
        if k < len(texts) - 1:
            sep = [t0 + TONE, t0 + TONE + gap - shift]
            for i, c in enumerate("\n\n"):
                chars.append(c)
                starts.append(sep[0] + i * (sep[1] - sep[0]) / 2)
                ends.append(sep[0] + (i + 1) * (sep[1] - sep[0]) / 2)
            pcm += array("h", bytes(2 * int(gap * rate)))
    alignment = {"characters": chars, "character_start_times_seconds": starts,
                 "character_end_times_seconds": ends}  # fmt: skip
    return pcm, alignment


def mp3(pcm):
    return subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-f", "s16le", "-ar", str(r.RATE), "-ac", "1",
         "-i", "pipe:0", "-b:a", "128k", "-f", "mp3", "pipe:1"],
        input=pcm.tobytes(), capture_output=True, check=True,
    ).stdout  # fmt: skip


@functools.cache
def _spoken(text, fmt):
    pcm, alignment = speak(text.split("\n\n"))
    return (pcm.tobytes() if fmt == "pcm" else mp3(pcm)), alignment


class FakeTTS:
    """Stands in for ElevenLabs: records what it was asked, returns real audio (MP3, or
    with fmt="pcm" raw PCM) and its character alignment."""

    def __init__(self, fail_at=None, fmt="mp3"):
        self.fail_at, self.fmt, self.calls = fail_at, fmt, []

    def __call__(self, text, previous_ids):
        if self.fail_at is not None and len(self.calls) == self.fail_at:
            self.calls.append(("FAILED", text))
            raise RenderError("simulated outage")
        self.calls.append((text, list(previous_ids)))
        audio, alignment = _spoken(text, self.fmt)
        return audio, alignment, f"req-{len(self.calls)}"


PARA = (
    "This is one spoken paragraph about cosets and the clock with six hours on it. "
    * 10
)


@pytest.fixture
def series(tmp_path):
    """A plan with two written episodes and one unwritten."""
    src = tmp_path / "notes.md"
    src.write_text("x\n" * 30, encoding="utf-8")
    sdir = tmp_path / "series" / "algebra"
    sdir.mkdir(parents=True)
    episodes = [{"n": n, "title": t, "central_idea": "i", "lines": [n, n]}
                for n, t in [(1, "Cosets: Equal Pieces?"), (2, "Rings/Ideals"), (3, "Later")]]  # fmt: skip
    (sdir / "plan.yaml").write_text(
        yaml.safe_dump({"title": 'Algebra: "Groups" & Rings', "author": "A. Author",
                        "source": str(src), "episodes": episodes}), encoding="utf-8",
    )  # fmt: skip
    for n in (1, 2):
        d = episode_dir(sdir, n)
        d.mkdir(parents=True)
        paras = [f"Paragraph {i}. {PARA * 5}" for i in range(2)]  # one request each
        (d / "script.txt").write_text("\n\n".join(paras) + "\n", encoding="utf-8")
    return sdir


def settings(tmp_path, model="eleven_v3"):
    from lecture_forge.config import Settings

    return Settings(
        elevenlabs_api_key="k", voice_id="voice-1", model_id=model,
        style_guide_path=tmp_path / "g.md", output_dir=tmp_path / "Lectures",
        provider="claude-code", llm_model="", anthropic_api_key="", openai_api_key="",
    )  # fmt: skip


# --- splitting ---------------------------------------------------------------------


def test_char_limits_per_model():
    assert char_limit("eleven_v3") == 5000
    assert char_limit("eleven_multilingual_v2") == 10000
    assert char_limit("something_new") == 5000  # unknown: the conservative limit


def test_split_packs_whole_paragraphs_under_the_limit():
    paras = [
        (f"Paragraph {i}. " + "word " * 180).strip() for i in range(10)
    ]  # ~910 chars each
    pieces = split_text("\n\n".join(paras), 5000)
    assert all(len(p) <= 5000 for p in pieces) and len(pieces) == 2
    assert "\n\n".join(pieces) == "\n\n".join(paras)  # nothing lost, nothing reordered
    assert all(
        p.startswith("Paragraph") for p in pieces
    )  # cuts fall on paragraph breaks


def test_split_breaks_a_huge_paragraph_at_sentences_then_words():
    sentences = " ".join(
        f"Sentence number {i} keeps going for a while." for i in range(300)
    )
    giant_word_run = "a " * 4000  # one "sentence" longer than the limit
    for text in (sentences, giant_word_run.strip()):
        pieces = split_text(text, 1000)
        assert all(0 < len(p) <= 1000 for p in pieces)
        assert " ".join(pieces).split() == text.split()


def test_split_of_empty_script_is_an_error():
    with pytest.raises(RenderError, match="empty"):
        split_text("   \n\n ", 5000)


# --- filenames -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "title,expected",
    [
        ("Cosets: Equal Pieces?", "Cosets - Equal Pieces"),
        ("Rings/Ideals\\Quotients", "Rings-Ideals-Quotients"),
        ('He said "why" <now>|*', "He said why now"),
        ("Trailing dots...  ", "Trailing dots"),
        ("CON", "_CON"),
        ("com1", "_com1"),
        ("\x00\x1f", "untitled"),
        ("x" * 300, "x" * 120),
    ],
)
def test_safe_filename_is_valid_on_windows(title, expected):
    assert safe_filename(title) == expected


# --- rendering an episode --------------------------------------------------------------


def run(series, tmp_path, tts, n=1, model="eleven_v3", **kw):
    plan = load_plan(series / "plan.yaml")
    ep = next(e for e in plan["episodes"] if e["n"] == n)
    return render_episode(plan, ep, series, settings(tmp_path, model), tts, **kw)


def test_episode_is_split_rendered_joined_and_tagged(series, tmp_path):
    tts = FakeTTS()
    result = run(series, tmp_path, tts)
    script = (episode_dir(series, 1) / "script.txt").read_text(encoding="utf-8")
    assert len(tts.calls) == len(split_text(script, 5000)) > 1
    assert all(prev == [] for _, prev in tts.calls)  # eleven_v3: no request stitching
    out = (
        tmp_path
        / "Lectures"
        / "Algebra - Groups & Rings"
        / "01 - Cosets - Equal Pieces.mp3"
    )
    assert result.path == out and out.is_file()
    duration, tags = probe(out)
    # two paragraphs, each its own request: its tone, and the default pause either side
    assert duration == pytest.approx(2 * TONE + 4 * r.PAUSE, abs=0.06)
    assert (
        tags["title"] == "Cosets: Equal Pieces?"
        and tags["album"] == 'Algebra: "Groups" & Rings'
    )
    assert tags["track"] == "1/3" and tags["artist"] == "A. Author"
    assert result.billed == sum(len(t) for t, _ in tts.calls) and result.reused == 0


def test_stitching_models_get_up_to_three_previous_request_ids(series, tmp_path):
    script = episode_dir(series, 1) / "script.txt"
    # ~47k chars: 5 pieces at 10k. Distinct paragraphs, or the cache dedupes identical pieces.
    paras = [f"Paragraph {i}. {PARA}" for i in range(60)]
    script.write_text("\n\n".join(paras), encoding="utf-8")
    tts = FakeTTS()
    run(series, tmp_path, tts, model="eleven_multilingual_v2")
    texts_and_prev = [prev for _, prev in tts.calls]
    assert texts_and_prev[0] == []
    assert texts_and_prev[1] == ["req-1"]
    assert texts_and_prev[4] == ["req-2", "req-3", "req-4"]  # only the 3 most recent
    assert all(len(p) <= 3 for p in texts_and_prev)


def test_failure_mid_episode_keeps_paid_pieces_and_resumes_without_paying_twice(
    series, tmp_path
):
    failing = FakeTTS(fail_at=1)
    with pytest.raises(RenderError, match="outage"):
        run(series, tmp_path, failing)
    assert not list((tmp_path / "Lectures").rglob("*.mp3"))  # no half-episode published
    resumed = FakeTTS()
    result = run(series, tmp_path, resumed)
    first_piece = failing.calls[0][0]
    assert first_piece not in [t for t, _ in resumed.calls]  # piece 1 reused from cache
    assert result.reused == 1 and result.path.is_file()


def test_unchanged_episode_is_skipped_and_changed_script_rerenders(series, tmp_path):
    run(series, tmp_path, FakeTTS())
    again = FakeTTS()
    assert run(series, tmp_path, again).skipped and again.calls == []
    script = episode_dir(series, 1) / "script.txt"
    script.write_text(
        script.read_text(encoding="utf-8") + "\nOne more sentence.\n", encoding="utf-8"
    )
    changed = FakeTTS()
    result = run(series, tmp_path, changed)
    assert (
        not result.skipped and len(changed.calls) == 1
    )  # only the edited last piece is paid for


def test_force_rerenders_but_still_reuses_identical_pieces(series, tmp_path):
    run(series, tmp_path, FakeTTS())
    again = FakeTTS()
    result = run(series, tmp_path, again, force=True)
    assert not result.skipped and again.calls == [] and result.path.is_file()


def test_voice_change_invalidates_the_cache(series, tmp_path):
    run(series, tmp_path, FakeTTS())
    plan = load_plan(series / "plan.yaml")
    import dataclasses

    other = dataclasses.replace(settings(tmp_path), voice_id="voice-2")
    tts = FakeTTS()
    render_episode(plan, plan["episodes"][0], series, other, tts)
    assert len(tts.calls) > 1


def test_unwritten_episode_cannot_be_rendered(series, tmp_path):
    with pytest.raises(RenderError, match="^write episode 3 first$"):
        run(series, tmp_path, FakeTTS(), n=3)


def test_output_dir_is_never_invented_when_its_drive_is_missing(series, tmp_path):
    import dataclasses

    plan = load_plan(series / "plan.yaml")
    s = dataclasses.replace(
        settings(tmp_path), output_dir=tmp_path / "no-drive" / "Dropbox" / "Lectures"
    )
    with pytest.raises(RenderError, match="no-drive"):
        render_episode(plan, plan["episodes"][0], series, s, FakeTTS())
    assert not (tmp_path / "no-drive").exists()


def test_cost_counts_only_pieces_not_yet_paid_for(series, tmp_path, caplog):
    plan = load_plan(series / "plan.yaml")
    s = settings(tmp_path)
    ep = plan["episodes"][0]
    full = r.cost(plan, ep, series, s)
    script = (episode_dir(series, 1) / "script.txt").read_text(encoding="utf-8").strip()
    assert full == sum(len(p) for p in split_text(script, 5000))
    with pytest.raises(RenderError):
        render_episode(plan, ep, series, s, FakeTTS(fail_at=1))
    assert r.cost(plan, ep, series, s) == full - len(split_text(script, 5000)[0])
    assert not caplog.messages  # a piece that was never cached isn't a bad one


def test_cost_is_zero_for_a_rendered_episode_even_without_its_piece_cache(
    series, tmp_path
):
    plan = load_plan(series / "plan.yaml")
    s, ep = settings(tmp_path), plan["episodes"][0]
    run(series, tmp_path, FakeTTS())
    for f in (episode_dir(series, 1) / "audio").iterdir():
        f.unlink()  # the cache is gone, but the MP3 is current: nothing to pay for
    assert r.cost(plan, ep, series, s) == 0
    assert r.cost(plan, ep, series, s, force=True) > 0  # --force really would re-render


def _three_pieces(series):
    script = episode_dir(series, 1) / "script.txt"
    paras = [f"Paragraph {i}. {PARA}" for i in range(27)]  # 3 pieces at 10k, 6 at 5k
    script.write_text("\n\n".join(paras), encoding="utf-8")
    return script, paras


def test_editing_a_piece_rerenders_the_stitched_pieces_after_it(series, tmp_path):
    script, paras = _three_pieces(series)
    run(series, tmp_path, FakeTTS(), model="eleven_multilingual_v2")
    script.write_text(
        "\n\n".join(["Edited. " + paras[0], *paras[1:]]), encoding="utf-8"
    )
    tts = FakeTTS()
    result = run(series, tmp_path, tts, model="eleven_multilingual_v2")
    assert len(tts.calls) == 3 and result.reused == 0  # 2 and 3 continue from new 1


def test_unstitched_pieces_after_an_edit_are_still_reused(series, tmp_path):
    script, paras = _three_pieces(series)
    run(series, tmp_path, FakeTTS())
    script.write_text(
        "\n\n".join(["Edited. " + paras[0], *paras[1:]]), encoding="utf-8"
    )
    tts = FakeTTS()
    assert run(series, tmp_path, tts).reused > 0 and len(tts.calls) == 1


def test_expired_or_missing_request_ids_are_never_stitched(series, tmp_path):
    import os

    _three_pieces(series)
    with pytest.raises(RenderError):  # piece 1 is paid for, then an outage
        run(series, tmp_path, FakeTTS(fail_at=1), model="eleven_multilingual_v2")
    for meta in (episode_dir(series, 1) / "audio").glob("*.json"):
        os.utime(meta, (0, 0))  # resumed long after: its id has expired
    tts = FakeTTS()
    run(series, tmp_path, tts, model="eleven_multilingual_v2")
    assert tts.calls[0][1] == [] and tts.calls[1][1] == ["req-1"]


# --- ElevenLabs adapter: retries -----------------------------------------------------------


@pytest.mark.parametrize("status,calls", [(429, 3), (503, 3), (400, 1), (401, 1)])
def test_elevenlabs_errors_retry_only_when_transient(status, calls, monkeypatch):
    from elevenlabs.core.api_error import ApiError

    attempts = []

    def convert(**kw):
        attempts.append(kw)
        raise ApiError(status_code=status, body={"detail": "x"})

    tts = r.elevenlabs_tts(
        settings_obj(), convert=convert, sleep=lambda _: None, attempts=3
    )
    with pytest.raises(RenderError, match=str(status)):
        tts("hello", [])
    assert len(attempts) == calls
    assert attempts[0]["seed"] == r.SEED and attempts[0]["model_id"] == "eleven_v3"
    assert "previous_request_ids" not in attempts[0]  # v3 rejects stitching


def settings_obj():
    from pathlib import Path

    return settings(Path("/tmp"))


# --- CLI ---------------------------------------------------------------------------------


@pytest.fixture
def project(series, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ELEVENLABS_API_KEY", "k")
    monkeypatch.setenv("ELEVENLABS_VOICE_ID", "voice-1")
    monkeypatch.setenv("ELEVENLABS_MODEL_ID", "eleven_v3")
    monkeypatch.setenv("LECTURE_FORGE_OUTPUT_DIR", str(tmp_path / "Lectures"))
    tts = FakeTTS()
    monkeypatch.setattr(r, "elevenlabs_tts", lambda s, **kw: tts)
    monkeypatch.setattr(r, "characters_left", lambda s: 189403)
    return tmp_path, tts


def test_render_all_asks_first_shows_cost_and_skips_unwritten(
    project, capsys, monkeypatch
):
    root, _ = project
    monkeypatch.setattr(
        "builtins.input", lambda prompt: (print(prompt, end=""), "y")[1]
    )
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    assert main(["render", "algebra", "--all"]) == 0
    out = capsys.readouterr().out
    assert "characters" in out and "189,403" in out and "Render?" in out
    assert "Episode 3" in out and "not written yet" in out
    assert len(list((root / "Lectures").rglob("*.mp3"))) == 2


def test_render_never_spends_without_a_yes(project, capsys, monkeypatch):
    _, tts = project
    monkeypatch.setattr("builtins.input", lambda prompt: "n")
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    assert main(["render", "algebra", "--all"]) == 1
    assert tts.calls == []
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)  # no terminal and no --yes
    assert main(["render", "algebra", "--all"]) == 1
    assert "--yes" in capsys.readouterr().err and tts.calls == []


def test_render_yes_runs_unattended_and_reports_paths(project, capsys):
    _, tts = project
    assert main(["render", "algebra", "--episode", "2", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "02 - Rings-Ideals.mp3" in out and tts.calls
    assert "pieces reused)" in out  # the balance didn't move: no credits claimed


def test_render_more_than_left_on_plan_is_refused(project, capsys, monkeypatch):
    monkeypatch.setattr(r, "characters_left", lambda s: 100)
    assert main(["render", "algebra", "--all", "--yes"]) == 1
    assert "only 100 characters left" in capsys.readouterr().err


# --- integration: one real (paid) ElevenLabs call ---------------------------------------------


@pytest.mark.integration
@pytest.mark.paid  # ~70 ElevenLabs characters
def test_real_elevenlabs_returns_audio_with_timings_that_cut_into_paragraphs():
    from lecture_forge.config import load_settings

    s = load_settings()
    texts = ["Here is a question that sounds boring.", "It has a good answer."]
    audio, alignment, request_id = r.elevenlabs_tts(s)("\n\n".join(texts), [])
    # or every real request would be refused, and paid for again on each retry
    pcm = r._decode(audio, s.output_format)
    assert pcm and 1.5 < len(pcm) / r.RATE < 15 and request_id
    assert "".join(alignment["characters"]) == "\n\n".join(texts)
    cut = r._split(pcm, alignment, texts, r.PAUSE, r.PAUSE)
    assert len(cut) == 2 and all(len(a) > 0.5 * r.RATE for a, _, _ in cut)


def test_renamed_episode_replaces_its_old_mp3_instead_of_duplicating_it(
    series, tmp_path
):
    first = run(series, tmp_path, FakeTTS())
    plan_path = series / "plan.yaml"
    data = yaml.safe_load(plan_path.read_text(encoding="utf-8"))
    data["episodes"][0]["title"] = "Cosets, Renamed"
    plan_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    second = run(series, tmp_path, FakeTTS())
    assert second.path.name == "01 - Cosets, Renamed.mp3" and second.path.is_file()
    assert not first.path.exists()  # no duplicate episode 1 in the car's playlist
    assert sorted(p.name for p in second.path.parent.iterdir()) == [
        "01 - Cosets, Renamed.mp3"
    ]


def test_old_output_outside_the_lecture_folder_is_never_deleted(series, tmp_path):
    run(series, tmp_path, FakeTTS())
    marker = episode_dir(series, 1) / "render.json"
    keep = tmp_path / "precious.mp3"
    keep.write_bytes(b"not ours")
    state = json.loads(marker.read_text(encoding="utf-8"))
    state["output"] = str(keep)  # a tampered or stale marker pointing elsewhere
    marker.write_text(json.dumps(state), encoding="utf-8")
    run(series, tmp_path, FakeTTS())
    assert keep.read_bytes() == b"not ours"


@pytest.mark.parametrize("torn", [b'{"script_sha', b"[]", b"\xff\xfe{\x00"])
def test_torn_render_marker_is_rebuilt_from_cache(series, tmp_path, torn, caplog):
    """A crash mid-write (or a hand edit) must not block the episode forever."""
    run(series, tmp_path, FakeTTS())
    marker = episode_dir(series, 1) / "render.json"
    marker.write_bytes(torn)  # last case: re-saved as UTF-16 by an editor
    plan = load_plan(series / "plan.yaml")
    r.cost(plan, plan["episodes"][0], series, settings(tmp_path))
    assert not caplog.messages  # the cost preview rebuilds nothing, so it says nothing
    result = run(series, tmp_path, FakeTTS())
    assert not result.skipped and result.billed == 0 and result.path.is_file()
    assert caplog.messages == [f"{marker} is unreadable; rebuilding from cached pieces"]
    assert json.loads(marker.read_text(encoding="utf-8"))["model"] == "eleven_v3"


def test_cost_preview_creates_no_folders(series, tmp_path):
    """A declined render must not leave an empty album folder in Dropbox."""
    plan = load_plan(series / "plan.yaml")
    assert r.cost(plan, plan["episodes"][0], series, settings(tmp_path)) > 0
    assert not (tmp_path / "Lectures").exists()


def _retitle(series, title):
    plan_path = series / "plan.yaml"
    data = yaml.safe_load(plan_path.read_text(encoding="utf-8"))
    data["episodes"][0]["title"] = title
    plan_path.write_text(yaml.safe_dump(data), encoding="utf-8")


def test_old_path_that_is_the_new_file_is_never_deleted(series, tmp_path):
    """On the case-insensitive Dropbox drive, a case-only rename leaves old and new
    names pointing at one file. A symlink is the same situation on Linux."""
    first = run(series, tmp_path, FakeTTS())
    _retitle(series, "COSETS: EQUAL PIECES?")
    new = first.path.with_name("01 - COSETS - EQUAL PIECES.mp3")
    first.path.unlink()
    first.path.symlink_to(new.name)  # the old name now resolves to the new file
    second = run(series, tmp_path, FakeTTS())
    assert second.path == new and new.is_file()
    assert first.path.is_symlink()  # same file as the new MP3: not deleted


def test_case_only_rename_on_a_case_sensitive_drive_leaves_no_duplicate(
    series, tmp_path
):
    first = run(series, tmp_path, FakeTTS())
    _retitle(series, "COSETS: EQUAL PIECES?")
    second = run(series, tmp_path, FakeTTS())
    assert second.path.is_file() and not first.path.exists()


def _stale(series):
    """Episode 1's script was written for line 2; the plan now says line 1."""
    meta = {"source": "x", "unit": "lines", "start": 2, "end": 2}
    (episode_dir(series, 1) / "written.json").write_text(
        json.dumps(meta), encoding="utf-8"
    )


def test_script_written_for_another_range_is_never_rendered(series, tmp_path):
    _stale(series)
    tts = FakeTTS()
    with pytest.raises(RenderError, match="no longer matches") as e:
        run(series, tmp_path, tts)
    assert "written for lines 2-2, the plan now says lines 1-1" in str(e.value)
    assert str(e.value).endswith("the plan now says lines 1-1); rewrite it")
    assert tts.calls == []


def test_render_all_skips_a_stale_script_and_spends_nothing_on_it(project, capsys):
    root, tts = project
    _stale(root / "series" / "algebra")
    assert main(["render", "algebra", "--all", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "Episode 1: Cosets: Equal Pieces?: script no longer matches the plan" in out
    assert [p.name for p in (root / "Lectures").rglob("*.mp3")] == [
        "02 - Rings-Ideals.mp3"
    ]
    assert main(["render", "algebra", "--episode", "1", "--yes"]) == 1
    assert "no longer matches" in capsys.readouterr().err
    assert len(tts.calls) == 2  # episode 2's two pieces; episode 1 would add two more


def test_render_one_unwritten_episode_is_an_error(project, capsys):
    _, tts = project
    assert main(["render", "algebra", "--episode", "3", "--yes"]) == 1
    assert "write episode 3 first" in capsys.readouterr().err and tts.calls == []


# --- measured credits -------------------------------------------------------------------------


def readings(*values):
    """A balance reader returning `values` in order, recording each call."""
    calls, it = [], iter(values)
    return calls, lambda: calls.append(1) or next(it)


def marker(series, n=1):
    return json.loads(
        (episode_dir(series, n) / "render.json").read_text(encoding="utf-8")
    )


def measured(series, n=1, model="eleven_v3"):
    """What episode n's render.json holds for `model`, or None."""
    return marker(series, n).get("measured", {}).get(model)


def test_render_records_the_credits_it_used_and_a_skip_reads_no_balance(
    series, tmp_path
):
    calls, balance = readings(10000, 9560)
    result = run(series, tmp_path, FakeTTS(), balance=balance)
    assert result.credits == 440 and len(calls) == 2  # before and after, not per piece
    assert measured(series) == {"chars_sent": result.billed, "credits_used": 440}
    calls, balance = readings()
    again = run(series, tmp_path, FakeTTS(), balance=balance)
    assert (
        again.skipped and calls == []
    )  # the measurement doesn't spoil the up-to-date check


# lagging, topped up, unreadable after, unreadable before
@pytest.mark.parametrize(
    "before,after", [(10000, 10000), (10000, 10200), (10000, None), (None, 9000)]
)
def test_a_balance_that_did_not_drop_records_no_measurement(
    series, tmp_path, before, after
):
    result = run(series, tmp_path, FakeTTS(), balance=readings(before, after)[1])
    assert result.credits is None and "measured" not in marker(series)


def test_a_fully_cached_render_reads_no_balance(series, tmp_path):
    run(series, tmp_path, FakeTTS())
    calls, balance = readings()
    result = run(series, tmp_path, FakeTTS(), force=True, balance=balance)
    assert not result.skipped and result.billed == 0 and calls == []


def test_a_rebuild_keeps_the_measurement_of_the_same_model(series, tmp_path):
    run(series, tmp_path, FakeTTS(), balance=readings(10000, 9560)[1])
    plan_path = series / "plan.yaml"
    data = yaml.safe_load(plan_path.read_text(encoding="utf-8"))
    data["episodes"][0]["title"] = "Cosets, Renamed"
    plan_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    run(series, tmp_path, FakeTTS())  # from cache, nothing measured
    assert measured(series)["credits_used"] == 440
    run(series, tmp_path, FakeTTS(), model="eleven_multilingual_v2")
    # Kept for its own model, and not counted for the other.
    assert measured(series)["credits_used"] == 440
    assert measured(series, model="eleven_multilingual_v2") is None


def test_an_edit_adds_its_measurement_to_the_episodes_earlier_one(series, tmp_path):
    first = run(series, tmp_path, FakeTTS(), balance=readings(10000, 9560)[1])
    script = episode_dir(series, 1) / "script.txt"
    script.write_text(
        script.read_text(encoding="utf-8") + "\nOne more.\n", encoding="utf-8"
    )
    edit = run(series, tmp_path, FakeTTS(), balance=readings(9560, 9550)[1])
    assert edit.credits == 10  # this run's own cost
    assert measured(series) == {  # the big sample isn't replaced by the small one
        "chars_sent": first.billed + edit.billed, "credits_used": 450,
    }  # fmt: skip


def test_credit_rate_is_measured_per_series_and_model(tmp_path):
    def mark(n, text):
        d = episode_dir(tmp_path, n)
        d.mkdir(parents=True)
        (d / "render.json").write_text(text, encoding="utf-8")

    assert r.credit_rate(tmp_path, "eleven_v3") is None  # nothing rendered yet
    mark(1, json.dumps({"model": "eleven_v3", "chars_sent": 1000, "credits_used": 400}))
    mark(
        2, json.dumps({"model": "eleven_v3", "chars_sent": 3000, "credits_used": 1360})
    )
    mark(3, json.dumps({"model": "eleven_v3"}))  # rendered, never measured
    mark(4, '{"model": "eleven_v3", "chars_')  # torn
    mark(5, json.dumps({"model": "eleven_v4", "chars_sent": 10, "credits_used": 10}))
    mark(6, json.dumps({"model": "eleven_v3", "chars_sent": 9, "credits_used": -99}))
    mark(7, json.dumps({"model": "eleven_v3", "chars_sent": True, "credits_used": 1}))
    # what a render that failed after paying measured, under its own model
    v3, v4 = ({"model": m, "chars_sent": 10, "credits_used": 30} for m in ("eleven_v3", "eleven_v4"))  # fmt: skip
    mark(8, json.dumps({"model": "eleven_v3", "unfinished": v4}))
    mark(9, json.dumps({"model": "eleven_v3", "unfinished": "garbage"}))
    assert r.credit_rate(tmp_path, "eleven_v3") == pytest.approx(0.44)
    assert r.credit_rate(tmp_path, "eleven_v4") == pytest.approx(2.0)
    mark(10, json.dumps({"unfinished": v3}))
    assert r.credit_rate(tmp_path, "eleven_v3") == pytest.approx(1790 / 4010)
    assert r.credit_rate(tmp_path, "eleven_multilingual_v2") is None


@pytest.mark.parametrize("measured", [True, False])
def test_render_preview_and_refusal_use_the_measured_rate(
    project, capsys, monkeypatch, measured
):
    root, tts = project
    sdir = root / "series" / "algebra"
    plan = load_plan(sdir / "plan.yaml")
    c2 = r.cost(plan, plan["episodes"][1], sdir, settings(root))
    if measured:  # episode 1 rendered earlier at 0.44 credits per character
        episode_dir(sdir, 1).joinpath("render.json").write_text(json.dumps(
            {"script_sha256": "x", "model": "eleven_v3", "voice": "voice-1",
             "output": "gone.mp3", "chars_sent": 1000, "credits_used": 440}), encoding="utf-8")  # fmt: skip
    left = round(c2 * 0.6)  # under the character count, over the measured estimate
    vals = iter([left, 50000, 49000])  # preview, then before and after episode 2
    monkeypatch.setattr(r, "characters_left", lambda s: next(vals))
    code = main(["render", "algebra", "--episode", "2", "--yes"])
    out, err = capsys.readouterr()
    if measured:
        assert code == 0 and tts.calls
        assert f"~{round(c2 * 0.44):,} credits" in out and "0.44/char, measured" in out
        assert f"{left:,} credits left" in out
        assert f"({c2:,} characters sent, 0 pieces reused, 1,000 credits)" in out
    else:
        assert code == 1 and tts.calls == []
        assert (
            f"{c2:,} characters" in out
            and "no render measured yet for eleven_v3" in out
        )
        assert (
            f"about {c2:,} credits" in err and f"only {left:,} characters left" in err
        )


def test_render_all_measures_each_episode_between_its_own_balance_reads(
    project, monkeypatch
):
    root, _ = project
    vals = iter([100000, 100000, 99000, 99000, 98500])  # preview, then per episode
    monkeypatch.setattr(r, "characters_left", lambda s: next(vals))
    assert main(["render", "algebra", "--all", "--yes"]) == 0
    sdir = root / "series" / "algebra"
    assert [measured(sdir, n)["credits_used"] for n in (1, 2)] == [1000, 500]


# --- failure paths on the money path (#28) ------------------------------------------------


def test_missing_ffmpeg_fails_before_any_paid_request(series, tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", "")
    tts = FakeTTS()
    with pytest.raises(RenderError, match="ffmpeg"):
        run(series, tmp_path, tts)
    assert tts.calls == []  # nothing paid for
    assert not (tmp_path / "Lectures").exists()  # no empty album folder in Dropbox


class CorruptAfter(FakeTTS):
    """Real audio for the first piece, then bytes that aren't audio (a corrupt piece)."""

    def __call__(self, text, previous_ids):
        audio, rid = super().__call__(text, previous_ids)
        return (audio if len(self.calls) == 1 else b"not audio at all"), rid


@pytest.mark.parametrize("corrupt", ["every piece", "after the first"])
def test_ffmpeg_failure_leaves_no_partial_or_published_file(tmp_path, beep, corrupt):
    """ffmpeg exits 0 after a good piece and a bad one, writing only the good part: that
    truncated episode must never be published. (render_episode no longer hands the join a
    bad piece, so this is the join's own guard.)"""
    good, bad = tmp_path / "good.mp3", tmp_path / "bad.mp3"
    good.write_bytes(beep)
    bad.write_bytes(b"not audio at all")
    first = bad if corrupt == "every piece" else good
    with pytest.raises(RenderError, match="ffmpeg failed"):
        r._join([first, bad], tmp_path / "out.mp3", {})
    assert sorted(p.name for p in tmp_path.iterdir()) == ["bad.mp3", "good.mp3"]


def test_network_error_is_retried_then_succeeds():
    import httpx

    replies = [httpx.ConnectError("boom"), (b"x", "req-1")]

    def convert(**kw):
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    delays = []
    tts = r.elevenlabs_tts(
        settings_obj(), convert=convert, sleep=delays.append, attempts=3
    )
    assert tts("hi", []) == (b"x", "req-1") and delays == [10]


def test_rendering_twice_spends_nothing_the_second_time(project, capsys):
    _, tts = project
    assert main(["render", "algebra", "--all", "--yes"]) == 0
    paid = len(tts.calls)
    capsys.readouterr()
    assert main(["render", "algebra", "--all", "--yes"]) == 0
    out = capsys.readouterr().out
    assert len(tts.calls) == paid and paid > 0
    assert "already rendered" in out and "0 characters to synthesize" in out


def test_a_cache_only_rebuild_without_ffmpeg_fails_without_paying(
    series, tmp_path, monkeypatch
):
    run(series, tmp_path, FakeTTS())  # every piece cached
    monkeypatch.setenv("PATH", "")
    tts = FakeTTS()
    with pytest.raises(RenderError, match="ffmpeg is not installed"):
        run(series, tmp_path, tts, force=True)
    assert tts.calls == []
    plan = load_plan(series / "plan.yaml")
    # The pieces can't be checked without ffmpeg: the preview still prices them as cached.
    assert r.cost(plan, plan["episodes"][0], series, settings(tmp_path), force=True) == 0  # fmt: skip


def test_render_without_ffmpeg_fails_before_asking_to_spend(
    project, capsys, monkeypatch
):
    _, tts = project
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail("asked to spend"))
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    assert main(["render", "algebra", "--all"]) == 1
    out, err = capsys.readouterr()
    assert "ffmpeg is not installed" in err and tts.calls == []
    assert "characters to synthesize" in out  # the free cost preview still shows


# --- the render decision in the engine (#32) -----------------------------------------------


def test_preflight_decides_what_a_render_costs_without_printing(
    series, tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(r, "characters_left", lambda s: 100)
    plan = load_plan(series / "plan.yaml")
    p = r.preflight(plan, series, settings(tmp_path), episode=None, force=False)
    assert [(ep["n"], why) for ep, chars, why in p.episodes] == [
        (1, ""), (2, ""), (3, "not written yet")
    ]  # fmt: skip
    assert [ep["n"] for ep in p.ready] == [1, 2]
    assert (
        p.total == sum(chars for _, chars, _ in p.episodes if chars is not None) > 100
    )
    assert p.rate is None and p.estimate == p.total and p.left == 100 and p.over_balance
    assert capsys.readouterr() == ("", "")  # a GUI shows the numbers its own way


def test_preflight_of_one_episode_raises_as_the_cli_does(series, tmp_path, monkeypatch):
    monkeypatch.setattr(r, "characters_left", lambda s: None)
    plan = load_plan(series / "plan.yaml")
    with pytest.raises(ValueError, match="no episode 9"):
        r.preflight(plan, series, settings(tmp_path), episode=9, force=False)
    with pytest.raises(RenderError, match="write episode 3 first"):
        r.preflight(plan, series, settings(tmp_path), episode=3, force=False)
    one = r.preflight(plan, series, settings(tmp_path), episode=2, force=False)
    assert [ep["n"] for ep in one.ready] == [
        2
    ] and not one.over_balance  # balance unknown


def test_preflight_over_balance_boundary(series, tmp_path, monkeypatch):
    plan = load_plan(series / "plan.yaml")
    s = settings(tmp_path)
    monkeypatch.setattr(r, "characters_left", lambda s: None)
    need = r.preflight(plan, series, s, episode=None, force=False).estimate
    for left, over in ((need, False), (need - 1, True)):
        monkeypatch.setattr(r, "characters_left", lambda s, left=left: left)
        assert (
            r.preflight(plan, series, s, episode=None, force=False).over_balance is over
        )


def test_preflight_check_says_whether_a_render_may_start(series, tmp_path, monkeypatch):
    """The gate a GUI needs before asking for a yes: over the balance, or no ffmpeg."""
    plan = load_plan(series / "plan.yaml")
    s = settings(tmp_path)
    monkeypatch.setattr(r, "characters_left", lambda s: 100)
    with pytest.raises(RenderError, match="only 100 characters left"):
        r.preflight(plan, series, s, episode=None, force=False).check()
    monkeypatch.setattr(r, "characters_left", lambda s: None)
    r.preflight(plan, series, s, episode=None, force=False).check()  # may start
    monkeypatch.setenv("PATH", "")
    with pytest.raises(RenderError, match="ffmpeg is not installed"):
        r.preflight(plan, series, s, episode=None, force=False).check()
    nothing = r.Preflight(
        [], 0, None, 0, None
    )  # nothing to spend: ffmpeg not needed yet
    nothing.check()


def test_render_episode_reports_each_piece_then_join_and_done(series, tmp_path):
    from lecture_forge.progress import Progress

    first, events = [], []
    run(series, tmp_path, FakeTTS(), on_progress=first.append)
    n = len([e for e in first if e.stage == "piece"])
    assert n > 1 and first == [
        *(Progress("piece", k, n, "synthesizing", episode=1) for k in range(1, n + 1)),
        Progress("join", episode=1),
        Progress("done", episode=1),
    ]
    run(series, tmp_path, FakeTTS(), force=True, on_progress=events.append)
    assert [e.note for e in events if e.stage == "piece"] == ["reused"] * n
    skipped = []
    run(series, tmp_path, FakeTTS(), on_progress=skipped.append)
    assert skipped == []  # up to date: Rendered.skipped says so; nothing ran


def test_a_repeated_piece_is_reported_as_reused_not_paid(series, tmp_path):
    """eleven_v3 doesn't stitch, so identical text has one cache key: paid once."""
    script = episode_dir(series, 1) / "script.txt"
    script.write_text("\n\n".join([PARA] * 36), encoding="utf-8")  # 6 per piece
    assert (
        len(set(split_text(script.read_text(encoding="utf-8"), 5000))) == 1
    )  # all equal
    events, tts = [], FakeTTS()
    result = run(series, tmp_path, tts, on_progress=events.append)
    notes = [e.note for e in events if e.stage == "piece"]
    assert notes[0] == "synthesizing" and set(notes[1:]) == {"reused"}
    assert len(tts.calls) == 1 and result.reused == len(notes) - 1


# --- a render that fails after paying keeps its measurement (#45) --------------------------


class Interrupted(FakeTTS):
    """Ctrl-C while the second piece is being synthesized."""

    def __call__(self, text, previous_ids):
        if len(self.calls) == 1:
            raise KeyboardInterrupt
        return super().__call__(text, previous_ids)


def fails(series, tmp_path, tts, before, after, error=RenderError, **kw):
    """A render that pays for one piece, then fails; the characters it paid for."""
    with pytest.raises(error):
        run(series, tmp_path, tts, balance=readings(before, after)[1], **kw)
    return len(tts.calls[0][0])


@pytest.mark.parametrize("stop", ["outage", "ctrl-c"])
def test_a_render_stopped_mid_episode_keeps_what_it_measured(series, tmp_path, stop):
    if stop == "outage":
        paid = fails(series, tmp_path, FakeTTS(fail_at=1), 10000, 9900)
    else:
        paid = fails(series, tmp_path, Interrupted(), 10000, 9900, KeyboardInterrupt)  # fmt: skip
    assert r.credit_rate(series, "eleven_v3") == pytest.approx(100 / paid)
    result = run(series, tmp_path, FakeTTS(), balance=readings(9900, 9000)[1])
    # The run that finishes adds its cost to the failed run's.
    assert result.credits == 900
    assert measured(series) == {
        "chars_sent": paid + result.billed,
        "credits_used": 1000,
    }


def test_a_join_that_fails_after_paying_keeps_the_measurement(series, tmp_path):
    title = load_plan(series / "plan.yaml")["title"]
    album = tmp_path / "Lectures" / safe_filename(title)
    album.mkdir(parents=True)
    album.chmod(0o555)  # every piece arrives, and the episode can't be written
    tts = FakeTTS()
    with pytest.raises(RenderError, match="ffmpeg failed"):
        run(series, tmp_path, tts, balance=readings(10000, 9560)[1])
    sent = sum(len(t) for t, _ in tts.calls)
    assert r.credit_rate(series, "eleven_v3") == pytest.approx(440 / sent)
    assert not list((tmp_path / "Lectures").rglob("*.mp3"))  # still nothing published
    assert set(marker(series)) == {"measured"}  # and nothing marked as rendered
    calls, balance = readings()
    with pytest.raises(RenderError, match="ffmpeg failed"):  # a join-only retry
        run(series, tmp_path, FakeTTS(), balance=balance)
    assert calls == []  # sent nothing, so read no balance
    assert r.credit_rate(series, "eleven_v3") == pytest.approx(440 / sent)


def test_failed_runs_add_up_and_a_balance_that_did_not_drop_adds_nothing(
    series, tmp_path
):
    _three_pieces(series)  # 6 pieces at 5k
    fails(series, tmp_path, FakeTTS(fail_at=1), 10000, 10000)
    assert not (episode_dir(series, 1) / "render.json").exists()
    a = fails(series, tmp_path, FakeTTS(fail_at=1), 10000, 9900)
    fails(series, tmp_path, FakeTTS(fail_at=1), 9900, 9900)
    assert marker(series) == {
        "measured": {"eleven_v3": {"chars_sent": a, "credits_used": 100}}
    }
    b = fails(series, tmp_path, FakeTTS(fail_at=1), 9900, 9700)
    assert measured(series) == {"chars_sent": a + b, "credits_used": 300}


def test_a_failed_rerender_leaves_the_finished_render_as_it_was(series, tmp_path):
    run(series, tmp_path, FakeTTS(), balance=readings(10000, 9560)[1])
    finished = marker(series)
    script = episode_dir(series, 1) / "script.txt"
    original = script.read_text(encoding="utf-8")
    _three_pieces(series)
    paid = fails(series, tmp_path, FakeTTS(fail_at=1), 9560, 9500)
    m, sent = marker(series), finished.pop("measured")["eleven_v3"]["chars_sent"]
    assert m.pop("measured") == {
        "eleven_v3": {"chars_sent": sent + paid, "credits_used": 500}
    }
    assert m == finished  # what marks the episode as rendered is untouched
    assert r.credit_rate(series, "eleven_v3") == pytest.approx(500 / (sent + paid))
    script.write_text(original, encoding="utf-8")
    calls, balance = readings()
    assert run(series, tmp_path, FakeTTS(), balance=balance).skipped
    assert calls == []  # the published MP3 is still this script's render


def test_an_unfinished_measurement_is_never_credited_to_another_model(series, tmp_path):
    _three_pieces(series)  # 3 pieces at 10k
    other = "eleven_multilingual_v2"
    first = fails(series, tmp_path, FakeTTS(fail_at=1), 10000, 9900)
    paid = fails(series, tmp_path, FakeTTS(fail_at=1), 9900, 9850, model=other)
    each = {
        "eleven_v3": {"chars_sent": first, "credits_used": 100},
        other: {"chars_sent": paid, "credits_used": 50},
    }
    assert marker(series) == {"measured": each}  # the other model's try lost nothing
    run(series, tmp_path, FakeTTS())  # finished in eleven_v3, nothing measured
    assert marker(series)["measured"] == each
    assert r.credit_rate(series, "eleven_v3") == pytest.approx(100 / first)
    assert r.credit_rate(series, other) == pytest.approx(50 / paid)


def test_trying_another_model_keeps_each_models_measurement(series, tmp_path):
    other = "eleven_multilingual_v2"
    first = run(series, tmp_path, FakeTTS(), balance=readings(10000, 9560)[1])
    second = run(
        series, tmp_path, FakeTTS(), model=other, balance=readings(9560, 8560)[1]
    )
    each = {
        "eleven_v3": {"chars_sent": first.billed, "credits_used": 440},
        other: {"chars_sent": second.billed, "credits_used": 1000},
    }
    assert marker(series)["measured"] == each and marker(series)["model"] == other
    assert r.credit_rate(series, "eleven_v3") == pytest.approx(440 / first.billed)
    assert r.credit_rate(series, other) == pytest.approx(1000 / second.billed)
    # Back to eleven_v3, from its cached pieces: nothing sent, nothing added or lost.
    again = run(series, tmp_path, FakeTTS())
    assert again.billed == 0 and marker(series)["model"] == "eleven_v3"
    assert marker(series)["measured"] == each


OLD = {  # a render.json from before "measured": the top level, and "unfinished"
    "model": "eleven_v3", "voice": "voice-1", "chars_sent": 1000, "credits_used": 440,
    "unfinished": {"model": "eleven_multilingual_v2", "chars_sent": 10, "credits_used": 10},
}  # fmt: skip


def test_an_older_render_json_is_read_as_it_is_and_rewritten_once(series, tmp_path):
    other = "eleven_multilingual_v2"
    path = episode_dir(series, 1) / "render.json"
    path.write_text(json.dumps(OLD), encoding="utf-8")
    assert r.credit_rate(series, "eleven_v3") == pytest.approx(0.44)
    assert r.credit_rate(series, other) == pytest.approx(1.0)
    result = run(series, tmp_path, FakeTTS(), balance=readings(9000, 8900)[1])
    m, sent = marker(series), 1000 + result.billed
    assert m["measured"] == {
        "eleven_v3": {"chars_sent": sent, "credits_used": 540},
        other: {"chars_sent": 10, "credits_used": 10},
    }
    assert not {"chars_sent", "credits_used", "unfinished"} & set(m)  # or counted twice
    assert r.credit_rate(series, "eleven_v3") == pytest.approx(540 / sent)
    assert r.credit_rate(series, other) == pytest.approx(1.0)


def test_an_older_files_two_places_add_up_for_one_model(series, tmp_path):
    """A finished render and a later failed one, both in eleven_v3, as main wrote them."""
    old = {
        "model": "eleven_v3", "chars_sent": 1000, "credits_used": 440,
        "unfinished": {"model": "eleven_v3", "chars_sent": 500, "credits_used": 260},
    }  # fmt: skip
    path = episode_dir(series, 1) / "render.json"
    path.write_text(json.dumps(old), encoding="utf-8")
    assert r.credit_rate(series, "eleven_v3") == pytest.approx(700 / 1500)
    result = run(series, tmp_path, FakeTTS(), balance=readings(9000, 8900)[1])
    assert marker(series)["measured"] == {
        "eleven_v3": {"chars_sent": 1500 + result.billed, "credits_used": 800}
    }


@pytest.mark.parametrize(
    "previous",
    [
        {"chars_sent": 1000, "credits_used": 440},  # no model: nobody's measurement
        {"unfinished": {"model": 3, "chars_sent": 9, "credits_used": 9}},
        {"model": "eleven_v3", "measured": []},
        {"model": "eleven_v3", "measured": {"eleven_v3": 5, "eleven_v4": None}},
    ],
)
def test_a_render_over_numbers_it_cannot_use_records_only_its_own(
    series, tmp_path, previous
):
    path = episode_dir(series, 1) / "render.json"
    path.write_text(json.dumps(previous), encoding="utf-8")
    assert r.credit_rate(series, "eleven_v3") is None
    result = run(series, tmp_path, FakeTTS(), balance=readings(9000, 8560)[1])
    assert marker(series)["measured"] == {
        "eleven_v3": {"chars_sent": result.billed, "credits_used": 440}
    }


def test_a_failed_render_moves_an_older_files_numbers_too(series, tmp_path):
    _three_pieces(series)
    path = episode_dir(series, 1) / "render.json"
    path.write_text(json.dumps(OLD), encoding="utf-8")
    paid = fails(series, tmp_path, FakeTTS(fail_at=1), 9000, 8900)
    assert marker(series) == {
        "model": "eleven_v3",
        "voice": "voice-1",
        "measured": {
            "eleven_v3": {"chars_sent": 1000 + paid, "credits_used": 540},
            "eleven_multilingual_v2": {"chars_sent": 10, "credits_used": 10},
        },
    }
    assert r.credit_rate(series, "eleven_v3") == pytest.approx(540 / (1000 + paid))


@pytest.mark.parametrize(
    "broken",
    [
        "garbage",
        ["eleven_v3"],
        {"eleven_v3": "x"},
        {"eleven_v3": {"chars_sent": 9}},
        {"eleven_v3": {"chars_sent": True, "credits_used": 1}},
        {"eleven_v3": {"chars_sent": 9, "credits_used": -9}},
        {"eleven_v3": {"chars_sent": 0, "credits_used": 5}},
    ],
)
def test_credit_rate_ignores_a_broken_measured_entry(tmp_path, broken):
    def mark(n, data):
        folder = tmp_path / "episodes" / f"{n:02d}"
        folder.mkdir(parents=True)
        (folder / "render.json").write_text(json.dumps(data), encoding="utf-8")

    mark(1, {"model": "eleven_v3", "measured": broken})
    assert r.credit_rate(tmp_path, "eleven_v3") is None
    good = {"chars_sent": 1000, "credits_used": 440}
    mark(2, {"measured": {"eleven_v3": good, "eleven_v4": "x"}})
    mark(3, ["not", "a", "render.json"])
    assert r.credit_rate(tmp_path, "eleven_v3") == pytest.approx(0.44)
    assert r.credit_rate(tmp_path, "eleven_v4") is None


def _first_piece(series, tmp_path):
    return _pieces(series, tmp_path)[0]


def test_a_piece_paid_for_but_not_cached_is_still_measured(series, tmp_path):
    text, flac = _first_piece(series, tmp_path)
    flac.with_suffix(".part").mkdir(parents=True)  # the audio arrives, can't be written
    with pytest.raises(RenderError, match="ffmpeg failed"):
        run(series, tmp_path, FakeTTS(), balance=readings(10000, 9000)[1])
    assert r.credit_rate(series, "eleven_v3") == pytest.approx(1000 / len(text))


def test_a_measurement_that_cannot_be_saved_never_hides_the_real_error(
    series, tmp_path, caplog
):
    blocked = episode_dir(series, 1) / "render.json.tmp"
    blocked.mkdir()  # render.json can't be written
    with pytest.raises(RenderError, match="outage"):
        run(series, tmp_path, FakeTTS(fail_at=1), balance=readings(10000, 9900)[1])  # fmt: skip
    assert "couldn't save the measured credits" in caplog.text


# --- a bad piece in the cache (#64) -----------------------------------------------------------


def _pieces(series, tmp_path, fmt=r.PIECE_FORMAT):
    """(text, cache file) of each paragraph of episode 1, in order: with the fixture's
    long paragraphs, each its own request, as each was its own piece before."""
    script = (episode_dir(series, 1) / "script.txt").read_text(encoding="utf-8")
    audio = episode_dir(series, 1) / "audio"
    keyed = r._keyed(settings(tmp_path), r.paragraphs(script, 5000), fmt)
    return [(text, audio / f"{key}.flac") for text, key in keyed]


def _damaged(audio, how):
    wav = io.BytesIO()
    with wave.open(wav, "wb") as w:  # real audio, which the MP3 join can't take
        w.setparams((1, 2, 44100, 0, "NONE", "NONE"))
        w.writeframes(bytes(44100))
    return {
        "an error page": b"<html><body><h1>502 Bad Gateway</h1></body></html>",
        "empty": b"",
        "garbage inside": audio[:3000] + bytes(range(256)) * 8 + audio[3000:],
        "cut in half": audio[: len(audio) // 2],
        "a WAV": wav.getvalue(),
    }[how]


DAMAGE = ["an error page", "empty", "garbage inside", "cut in half", "a WAV"]


@pytest.mark.parametrize("how", DAMAGE)
def test_a_bad_cached_piece_is_named_priced_and_replaced(series, tmp_path, how, caplog):
    """One bad file in the cache mustn't block the episode forever, or cost the good ones."""
    run(series, tmp_path, FakeTTS()).path.unlink()  # every piece cached, no episode
    (_, good), (text, bad) = _pieces(series, tmp_path)
    bad.write_bytes(_damaged(bad.read_bytes(), how))
    untouched = good.stat().st_mtime_ns
    plan = load_plan(series / "plan.yaml")
    assert r.cost(plan, plan["episodes"][0], series, settings(tmp_path)) == len(text)
    said = "episode 1: cached audio of paragraph 2 of 2 isn't playable; rendering pays for it"
    # said in the preview, before the yes
    assert caplog.messages == [f"{said} again ({len(text):,} characters)"]
    caplog.clear()
    tts = FakeTTS()
    result = run(series, tmp_path, tts)
    assert [t for t, _ in tts.calls] == [text]  # only the bad piece is paid for again
    assert (result.billed, result.reused) == (len(text), 1)
    assert r._sidecar(bad) and good.stat().st_mtime_ns == untouched
    assert probe(result.path)[0] == pytest.approx(2 * TONE + 4 * r.PAUSE, abs=0.06)
    assert not caplog.messages  # and not said twice


# A response's audio comes whole in its JSON, so none is ever "cut in half".
@pytest.mark.parametrize("how", [d for d in DAMAGE if d != "cut in half"])
def test_a_response_that_is_not_audio_is_kept_apart_and_never_cached(
    series, tmp_path, beep, how
):
    class BadSecond(FakeTTS):
        def __call__(self, text, previous_ids):
            audio, alignment, rid = super().__call__(text, previous_ids)
            bad = audio if len(self.calls) == 1 else _damaged(beep, how)
            return bad, alignment, rid

    (first, good), (second, bad) = _pieces(series, tmp_path)
    with pytest.raises(RenderError, match="episode 1: .* piece 2 of 2 isn't playable"):
        run(series, tmp_path, BadSecond(), balance=readings(10000, 9560)[1])
    response = bad.with_suffix(".response.json")
    assert set(good.parent.iterdir()) == {good, good.with_suffix(".json"), response}
    assert not list((tmp_path / "Lectures").rglob("*.mp3"))
    sent = len(first) + len(second)  # the bad piece was sent too: it counts as paid
    assert r.credit_rate(series, "eleven_v3") == pytest.approx(440 / sent)
    retry = FakeTTS()
    with pytest.raises(RenderError, match="isn't playable"):
        run(series, tmp_path, retry)
    assert retry.calls == []  # not paid for again, until the owner deletes the file
    response.unlink()
    result = run(series, tmp_path, retry)
    assert [t for t, _ in retry.calls] == [second] and result.reused == 1


def test_render_names_a_bad_cached_piece_before_asking_to_spend(
    project, series, capsys, monkeypatch, caplog
):
    root, tts = project
    assert main(["render", "algebra", "--episode", "1", "--yes"]) == 0
    paid = len(tts.calls)
    next((root / "Lectures").rglob("01 - *.mp3")).unlink()
    text, bad = _pieces(series, root)[1]
    bad.write_bytes(b"<html>502</html>")
    monkeypatch.setattr("builtins.input", lambda prompt: "n")
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    capsys.readouterr()
    assert main(["render", "algebra", "--episode", "1"]) == 1
    shown = capsys.readouterr()
    said = "episode 1: cached audio of paragraph 2 of 2 isn't playable; rendering pays for it"
    assert shown.err.startswith(f"{said} again ({len(text):,} characters)\n")
    assert not caplog.messages  # told to the CLI, which printed it: not logged as well
    assert f": {len(text):,} characters to synthesize" in shown.out
    assert len(tts.calls) == paid  # nothing is spent without the yes


def test_a_piece_is_synced_to_disk_before_it_joins_the_cache(
    series, tmp_path, monkeypatch
):
    """A power cut can keep the rename and lose part of the audio, and a piece cut a little
    short still plays, so nothing would notice: the data must be on disk first."""
    order = []
    real_fsync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(
        r.os, "fsync", lambda fd: (order.append(os.fstat(fd).st_ino), real_fsync(fd))
    )

    def replace(src, dst):
        if str(dst).endswith(".flac") and "audio" in str(dst):
            order.append(("cached", os.stat(src).st_ino))
        real_replace(src, dst)

    monkeypatch.setattr(r.os, "replace", replace)
    run(series, tmp_path, FakeTTS())
    cached = [(i, x[1]) for i, x in enumerate(order) if isinstance(x, tuple)]
    assert len(cached) == 2 and all(inode in order[:i] for i, inode in cached)


def test_an_empty_episode_is_not_already_rendered(series, tmp_path, caplog):
    """A power cut just after a render can leave a zero-byte MP3 beside a valid render.json."""
    out = run(series, tmp_path, FakeTTS()).path
    out.write_bytes(b"")
    plan = load_plan(series / "plan.yaml")
    assert r.cost(plan, plan["episodes"][0], series, settings(tmp_path)) == 0
    assert not caplog.messages  # the cost preview rebuilds nothing, so it says nothing
    again = FakeTTS()
    result = run(series, tmp_path, again)
    assert not result.skipped and again.calls == [] and result.reused == 2
    assert probe(out)[0] > 0.5  # rebuilt from the cached pieces
    assert caplog.messages == [f"{out} is empty; rendering it again"]
    assert run(series, tmp_path, FakeTTS()).skipped


def test_an_empty_episode_without_its_pieces_is_priced_before_it_is_paid_for(
    series, tmp_path
):
    first = FakeTTS()
    run(series, tmp_path, first).path.write_bytes(b"")
    for f in (episode_dir(series, 1) / "audio").iterdir():
        f.unlink()
    plan = load_plan(series / "plan.yaml")
    # The preview and the render decide alike, or the render would pay without a yes.
    assert r.cost(plan, plan["episodes"][0], series, settings(tmp_path)) == sum(
        len(text) for text, _ in first.calls
    )


def test_the_episode_is_synced_to_disk_before_it_is_published(
    series, tmp_path, monkeypatch
):
    """A power cut can keep the rename and lose the audio: an empty episode in the
    lecture folder, on a drive without ext4's ordering."""
    order = []
    real_fsync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(
        r.os, "fsync", lambda fd: (order.append(os.fstat(fd).st_ino), real_fsync(fd))
    )

    def replace(src, dst):
        if os.path.dirname(os.path.dirname(dst)) == str(tmp_path / "Lectures"):
            order.append(("published", os.stat(src).st_ino))
        real_replace(src, dst)

    monkeypatch.setattr(r.os, "replace", replace)
    run(series, tmp_path, FakeTTS())
    published = [(i, x[1]) for i, x in enumerate(order) if isinstance(x, tuple)]
    assert len(published) == 1 and published[0][1] in order[: published[0][0]]


def test_an_episode_that_cannot_be_published_leaves_no_temp_file(series, tmp_path):
    """The album folder is in Dropbox: a leftover would be synced to every device."""
    out = run(series, tmp_path, FakeTTS()).path
    out.unlink()
    (out / "in the way").mkdir(parents=True)  # the join succeeds, the rename can't
    with pytest.raises(OSError):
        run(series, tmp_path, FakeTTS(), force=True)
    assert [p.name for p in out.parent.iterdir()] == [out.name]


def test_an_interrupted_join_leaves_no_temp_file(series, tmp_path, monkeypatch):
    real_run = subprocess.run

    def run_then_interrupt(cmd, **kw):
        proc = real_run(cmd, **kw)
        # Ctrl-C as the join ends: ffmpeg has written the .part file
        if any("concat=" in c for c in cmd):
            raise KeyboardInterrupt
        return proc

    monkeypatch.setattr(r.subprocess, "run", run_then_interrupt)
    with pytest.raises(KeyboardInterrupt):
        run(series, tmp_path, FakeTTS())
    assert not [p for p in (tmp_path / "Lectures").rglob("*") if p.is_file()]


def test_render_errors_name_the_cli_command(project, capsys):
    root, _ = project
    assert main(["render", "algebra", "--episode", "3", "--yes"]) == 1
    assert capsys.readouterr().err == (
        "error: write episode 3 first (lecture-forge write)\n"
    )
    _stale(root / "series" / "algebra")
    assert main(["render", "algebra", "--episode", "1", "--yes"]) == 1
    assert capsys.readouterr().err.endswith(
        "); rewrite it: lecture-forge write algebra --episode 1\n"
    )


# --- one decode per cached piece (#87) ---------------------------------------------------


@pytest.fixture
def decodes(monkeypatch):
    """The files ffmpeg is asked to decode (the piece check). Each is still decoded."""
    real, seen = subprocess.run, []

    def counting(cmd, *args, **kw):
        if cmd[0] == "ffmpeg" and cmd[-3:] == ["-f", "null", "-"]:
            seen.append(cmd[cmd.index("-i") + 1])
        return real(cmd, *args, **kw)

    monkeypatch.setattr(r.subprocess, "run", counting)
    return seen


def _cached_episode(series, tmp_path):
    """(plan, episode 1, its piece files): every piece cached, no episode MP3."""
    run(series, tmp_path, FakeTTS()).path.unlink()
    plan = load_plan(series / "plan.yaml")
    pieces = [str(mp3.resolve()) for _, mp3 in _pieces(series, tmp_path)]
    return plan, plan["episodes"][0], pieces


def test_a_cached_piece_is_decoded_once_for_the_preview_and_the_render(
    series, tmp_path, decodes
):
    plan, ep, pieces = _cached_episode(series, tmp_path)
    decodes.clear()  # the first render checked what ElevenLabs sent it
    assert r.cost(plan, ep, series, settings(tmp_path)) == 0
    assert decodes == pieces
    result = run(series, tmp_path, FakeTTS())
    assert (result.billed, result.reused) == (0, 2)
    assert decodes == pieces  # the render reused the preview's answer
    result.path.unlink()
    assert r.cost(plan, ep, series, settings(tmp_path)) == 0
    assert decodes == pieces  # and so does a second preview


@pytest.mark.parametrize(
    "change", ["same size, a later time", "same time, another size"]
)
def test_a_piece_changed_after_the_preview_is_checked_again(
    series, tmp_path, decodes, change
):
    plan, ep, (good, bad) = _cached_episode(series, tmp_path)
    assert r.cost(plan, ep, series, settings(tmp_path)) == 0  # both pass
    before = os.stat(bad)
    page = b"<html><body><h1>502 Bad Gateway</h1></body></html>"
    if change == "same size, a later time":
        Path(bad).write_bytes(page.ljust(before.st_size))
        os.utime(bad, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000))
    else:
        Path(bad).write_bytes(page)
        os.utime(bad, ns=(before.st_atime_ns, before.st_mtime_ns))
    decodes.clear()
    tts = FakeTTS()
    result = run(series, tmp_path, tts)
    # Only the changed piece is decoded (another size isn't: its sidecar says so), before
    # anything is reused or paid for.
    assert good not in decodes
    assert decodes[:1] == ([bad] if change == "same size, a later time" else [])
    assert [t for t, _ in tts.calls] == [_pieces(series, tmp_path)[1][0]]  # paid again
    assert r._sidecar(Path(bad)) and result.reused == 1


def test_a_pass_is_remembered_for_that_file_only(tmp_path, beep):
    """Another file of the same name, size and time, in another folder, is still checked:
    the same text in two episodes gives two pieces with one file name."""
    good, other = tmp_path / "01" / "piece.mp3", tmp_path / "02" / "piece.mp3"
    good.parent.mkdir()
    other.parent.mkdir()
    good.write_bytes(beep)
    other.write_bytes(b"<html>502</html>".ljust(len(beep)))
    os.utime(other, ns=(good.stat().st_atime_ns, good.stat().st_mtime_ns))
    assert r._playable(good) and not r._playable(other)


def test_a_failed_check_is_not_remembered(series, tmp_path, decodes):
    plan, ep, (good, bad) = _cached_episode(series, tmp_path)
    Path(bad).write_bytes(b"<html>502</html>".ljust(os.path.getsize(bad)))
    for _ in range(2):
        assert r.cost(plan, ep, series, settings(tmp_path)) > 0
    assert (decodes.count(good), decodes.count(bad)) == (1, 2)


def test_the_preview_reports_each_decode_and_none_it_can_skip(
    series, tmp_path, monkeypatch
):
    from lecture_forge.progress import Progress

    monkeypatch.setattr(r, "characters_left", lambda s: 100)
    plan, _, _ = _cached_episode(series, tmp_path)
    first, again, fresh = [], [], []
    s = settings(tmp_path)
    r.preflight(plan, series, s, episode=1, force=False, on_progress=first.append)
    assert first == [
        Progress("check", 1, 2, episode=1),
        Progress("check", 2, 2, episode=1),
    ]
    r.preflight(plan, series, s, episode=1, force=False, on_progress=again.append)
    assert again == []  # remembered: nothing is decoded, nothing to wait for
    r.preflight(plan, series, s, episode=2, force=False, on_progress=fresh.append)
    assert fresh == []  # nothing cached yet


def test_a_render_reports_the_decodes_the_preview_did_not_do(series, tmp_path):
    from lecture_forge.progress import Progress

    _cached_episode(series, tmp_path)
    events = []
    run(series, tmp_path, FakeTTS(), on_progress=events.append)  # no preview first
    assert [(e.stage, e.done, e.note) for e in events[:4]] == [
        ("check", 1, ""), ("check", 2, ""), ("piece", 1, "reused"), ("piece", 2, "reused")
    ]  # fmt: skip
    assert events[0] == Progress("check", 1, 2, episode=1)
    again = []
    run(series, tmp_path, FakeTTS(), force=True, on_progress=again.append)
    assert "check" not in [e.stage for e in again]  # remembered


def test_render_says_it_is_checking_cached_pieces_before_the_cost(project, capsys):
    root, _ = project
    script = episode_dir(root / "series" / "algebra", 2) / "script.txt"
    script.write_text(
        "\n\n".join([PARA] * 27), encoding="utf-8"
    )  # more than two pieces
    assert main(["render", "algebra", "--episode", "2", "--yes"]) == 0
    assert "hecking" not in capsys.readouterr().out  # nothing was cached yet
    next((root / "Lectures").rglob("02 - *.mp3")).unlink()
    assert main(["render", "algebra", "--episode", "2", "--yes"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert (
        lines[0] == "Checking episode 2's cached pieces..."
    )  # the episode, not a piece
    assert lines[1].startswith("Episode 2: ") and "0 characters" in lines[1]
    assert lines.count(lines[0]) == 1  # once for the episode, not once for each piece


# --- an episode cut short (#89) ----------------------------------------------------------


def test_an_mp3_says_how_many_bytes_it_should_have(tmp_path, beep):
    def missing(data):
        (tmp_path / "x.mp3").write_bytes(data)
        return r._missing(tmp_path / "x.mp3")

    half = len(beep) // 2
    assert missing(beep) == 0
    assert missing(beep[:-1]) == 1 and missing(beep[:half]) == len(beep) - half
    assert missing(beep + b"TAG" + bytes(125)) == 0  # a tag added at the end is no cut
    # No count to compare, and not even a whole ID3v2 header: they say nothing.
    assert missing(b"") == 0 and missing(b"<html>502</html>") == 0
    assert missing(b"ID3") == 0
    at = beep.index(b"Info")
    tag = at - 21  # the ID3v2 tag, then 21 bytes of the first frame
    # Cut inside the ID3v2 tag, or inside the frame that holds the count: short by at
    # least what is missing up to the end of the count.
    assert missing(beep[:40]) == tag + 64 - 40
    assert missing(beep[: at + 6]) == tag + 64 - (at + 6)
    # A header that claims the largest tag there is: short by all of it.
    assert missing(b"ID3\x04\x00\x00\x7f\x7f\x7f\x7f") == 0x0FFFFFFF + 64
    no_count = bytearray(beep[:-1])
    no_count[at + 7] &= ~2  # the flag that says a byte count follows
    assert missing(bytes(no_count)) == 0
    assert r._missing(tmp_path / "gone.mp3") == 0 and r._missing(tmp_path) == 0


ENCODINGS = {  # where the count sits depends on these: 21, 36 and 13 bytes into the frame
    "mono": [],
    "stereo": ["-ac", "2"],
    "half the sample rate": ["-ar", "22050"],
    "variable bit rate": ["-q:a", "5"],  # an Xing tag in place of Info
    "an ID3v2.3 tag over 127 bytes": ["-id3v2_version", "3", "-metadata", "title=" + "T" * 200],
    "no ID3v2 tag": ["-id3v2_version", "0"],
}  # fmt: skip


@pytest.mark.parametrize("encoding", ENCODINGS)
def test_the_count_is_found_however_ffmpeg_encoded_the_mp3(tmp_path, encoding):
    mp3 = tmp_path / "x.mp3"
    tone = ["-f", "lavfi", "-i", "sine=frequency=440:duration=0.4"]
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", *tone, *ENCODINGS[encoding], str(mp3)],
        check=True,
    )
    assert r._missing(mp3) == 0
    mp3.write_bytes(mp3.read_bytes()[:-7])
    assert r._missing(mp3) == 7


def test_an_episode_cut_short_is_not_already_rendered(series, tmp_path, caplog):
    """Part of the file is missing (damage on disk or in sync) beside a valid render.json:
    200 bytes, far less than a decode would notice."""
    out = run(series, tmp_path, FakeTTS()).path
    size = out.stat().st_size
    out.write_bytes(out.read_bytes()[:-200])
    plan = load_plan(series / "plan.yaml")
    assert r.cost(plan, plan["episodes"][0], series, settings(tmp_path)) == 0
    assert not caplog.messages  # the cost preview rebuilds nothing, so it says nothing
    again = FakeTTS()
    result = run(series, tmp_path, again)
    assert not result.skipped and again.calls == [] and result.reused == 2
    assert out.stat().st_size == size  # rebuilt from the cached pieces
    said = f"{out} is 200 bytes short of what its header says; rendering it again"
    assert caplog.messages == [said]
    assert run(series, tmp_path, FakeTTS()).skipped
    caplog.clear()
    out.write_bytes(
        out.read_bytes()[:-200]
    )  # cut again, and the script edited as well:
    script = episode_dir(series, 1) / "script.txt"
    script.write_text(
        script.read_text(encoding="utf-8") + "\nMore.\n", encoding="utf-8"
    )
    assert not run(series, tmp_path, FakeTTS()).skipped
    assert (
        not caplog.messages
    )  # rendered for the edit; the cut file was never a candidate


def test_an_episode_cut_down_to_its_first_bytes_is_not_already_rendered(
    series, tmp_path, caplog
):
    out = run(series, tmp_path, FakeTTS()).path
    size = out.stat().st_size
    out.write_bytes(out.read_bytes()[:100])  # it ends inside its ID3v2 tag
    again = FakeTTS()
    assert not run(series, tmp_path, again).skipped and again.calls == []
    assert out.stat().st_size == size
    (said,) = caplog.messages
    assert said.startswith(f"{out} is ") and said.endswith(
        " bytes short of what its header says; rendering it again"
    )


def test_an_episode_cut_short_without_its_pieces_is_priced_before_it_is_paid_for(
    series, tmp_path
):
    first = FakeTTS()
    out = run(series, tmp_path, first).path
    out.write_bytes(out.read_bytes()[:-200])
    for f in (episode_dir(series, 1) / "audio").iterdir():
        f.unlink()
    plan = load_plan(series / "plan.yaml")
    # The preview and the render decide alike, or the render would pay without a yes.
    sent = sum(len(text) for text, _ in first.calls)
    assert r.cost(plan, plan["episodes"][0], series, settings(tmp_path)) == sent
    assert run(series, tmp_path, FakeTTS()).billed == sent


@pytest.mark.parametrize("how", ["a tag added at the end", "written to a pipe"])
def test_an_episode_no_shorter_than_it_says_still_counts(series, tmp_path, how):
    out = run(series, tmp_path, FakeTTS()).path
    if how == "a tag added at the end":  # another program's ID3v1 tag
        out.write_bytes(out.read_bytes() + b"TAG" + bytes(125))
    else:  # ffmpeg can't go back to fill in the count: nothing to compare the size with
        copy = [
            "ffmpeg",
            "-loglevel",
            "error",
            "-i",
            str(out),
            "-c",
            "copy",
            "-f",
            "mp3",
            "-",
        ]
        out.write_bytes(subprocess.run(copy, capture_output=True, check=True).stdout)
    calls, balance = readings()
    assert run(series, tmp_path, FakeTTS(), balance=balance).skipped and calls == []


# --- notes reach a front end as events (#99) ---------------------------------------------


def _note(text, episode=1):
    from lecture_forge.progress import Progress

    return Progress("note", note=text, episode=episode)


def test_a_listener_gets_a_note_and_the_log_only_when_nobody_listens(caplog):
    from lecture_forge.progress import ignore, tell

    events = []
    tell(events.append, "x is empty", 3)
    assert events == [_note("x is empty", 3)] and not caplog.messages
    tell(ignore, "x is empty", 3)
    assert caplog.messages == ["x is empty"] and len(events) == 1


@pytest.mark.parametrize(
    "damage", ["an unreadable render.json", "an empty episode", "an episode cut short"]
)
def test_what_makes_an_episode_render_again_is_told_to_the_listener(
    series, tmp_path, caplog, damage
):
    out = run(series, tmp_path, FakeTTS()).path
    marker = episode_dir(series, 1) / "render.json"
    if damage == "an unreadable render.json":
        marker.write_bytes(b"[]")
        said = f"{marker} is unreadable; rebuilding from cached pieces"
    elif damage == "an empty episode":
        out.write_bytes(b"")
        said = f"{out} is empty; rendering it again"
    else:
        out.write_bytes(out.read_bytes()[:-200])
        said = f"{out} is 200 bytes short of what its header says; rendering it again"
    plan = load_plan(series / "plan.yaml")
    preview, events = [], []
    r.cost(plan, plan["episodes"][0], series, settings(tmp_path), on_progress=preview.append)  # fmt: skip
    assert "note" not in [e.stage for e in preview]  # the preview rebuilds nothing
    run(series, tmp_path, FakeTTS(), on_progress=events.append)
    assert events[0] == _note(said)  # before the pieces it is about
    assert [e.stage for e in events].count("note") == 1 and not caplog.messages


def test_a_bad_cached_piece_is_a_note_in_the_preview(series, tmp_path, caplog):
    run(series, tmp_path, FakeTTS()).path.unlink()  # every piece cached, no episode
    (_, _), (text, bad) = _pieces(series, tmp_path)
    bad.write_bytes(b"<html>502</html>".ljust(bad.stat().st_size))  # decoded, and fails
    plan = load_plan(series / "plan.yaml")
    events = []
    s = settings(tmp_path)
    assert r.cost(plan, plan["episodes"][0], series, s, on_progress=events.append) == len(text)  # fmt: skip
    said = "episode 1: cached audio of paragraph 2 of 2 isn't playable; rendering pays for it"
    assert events[-1] == _note(f"{said} again ({len(text):,} characters)")
    assert [e.stage for e in events] == [
        "check",
        "check",
        "note",
    ] and not caplog.messages


def test_an_elevenlabs_retry_is_told_to_the_listener_or_logged(caplog):
    from elevenlabs.core.api_error import ApiError

    def tts(**kw):
        answers = iter([ApiError(status_code=429, body={"detail": "busy"}), (b"audio", "r1")])  # fmt: skip

        def convert(**_):
            answer = next(answers)
            if isinstance(answer, Exception):
                raise answer
            return answer

        return r.elevenlabs_tts(settings_obj(), convert=convert, sleep=lambda _: None, **kw)  # fmt: skip

    told = []
    assert tts(on_retry=told.append)("hello", []) == (b"audio", "r1")
    assert told == ["ElevenLabs 429 {'detail': 'busy'}; retrying in 10s"]
    assert not caplog.messages
    assert tts()("hello", []) == (b"audio", "r1")
    assert caplog.messages == told  # nobody listening: logged, in the same words


def test_render_prints_why_an_episode_is_rendered_again_itself(project, capsys, caplog):
    """The CLI listens to the render: the note is its own line on stderr, not the log's."""
    root, _ = project
    assert main(["render", "algebra", "--episode", "1", "--yes"]) == 0
    out = next((root / "Lectures").rglob("01 - *.mp3"))
    out.write_bytes(out.read_bytes()[:-200])
    capsys.readouterr()
    assert main(["render", "algebra", "--episode", "1", "--yes"]) == 0
    shown = capsys.readouterr()
    said = f"{out} is 200 bytes short of what its header says; rendering it again\n"
    assert shown.err == said and not caplog.messages
    assert shown.out.count("Checking episode 1's cached pieces...") == 1


# --- paragraphs: cut in PCM, cached each, joined and encoded once (#20) --------------------


def quiet_run(pcm, start, step):
    """Samples of silence (below -50 dBFS) from `start`, going by `step` (+1 or -1)."""
    n, i = 0, start
    while 0 <= i < len(pcm) and abs(pcm[i]) < 100:
        n, i = n + 1, i + step
    return n


@pytest.mark.parametrize("gap,shift", [(0.3, 0.1), (0.8, 0.5)])
def test_a_break_is_cut_at_the_middle_of_its_silence_not_at_the_alignment(gap, shift):
    """The paid test saw the alignment start a paragraph up to 0.5 s before its speech:
    the window it gives may hold only part of the pause, and the cut is still central."""
    texts = ["One paragraph.", "Another one.", "A third."]
    pcm, alignment = speak(texts, gap=gap, shift=shift)
    cut = r._split(pcm, alignment, texts, 0.25, 0.25)
    assert len(cut) == 3
    (_, _, t0), (_, l1, t1), (_, l2, _) = cut
    assert t0 == pytest.approx(gap / 2, abs=0.011) and l1 == pytest.approx(gap / 2, abs=0.011)  # fmt: skip
    assert t1 + l2 == pytest.approx(gap, abs=0.011)  # the pause between is kept whole
    assert cut[0][1] == cut[-1][2] == 0.25  # the request's own ends: set, not measured
    for audio, lead, tail in cut:  # each holds its tone, and the pauses it says it has
        assert len(audio) == pytest.approx((lead + TONE + tail) * r.RATE, abs=r.FRAME)


def test_the_end_of_a_request_is_cut_in_the_pause_after_its_last_word():
    """A sound after the last word (the paid test's re-render ended mid-waveform) is left out."""
    pcm, alignment = speak(["Only paragraph."])
    pcm += array("h", bytes(2 * int(0.15 * r.RATE)))  # a pause, then a click to the end
    pcm += array("h", [20000, -20000] * 600)
    ((audio, lead, tail),) = r._split(pcm, alignment, ["Only paragraph."], 0.2, 0.3)
    assert (lead, tail) == (0.2, 0.3)
    assert len(audio) == pytest.approx((0.2 + TONE + 0.3) * r.RATE, abs=r.FRAME)
    assert max(map(abs, audio[-int(0.29 * r.RATE) :])) == 0  # digital silence, no click


def test_each_edge_is_faded_and_pauses_are_trimmed_or_padded_to_what_is_asked():
    rate = r.RATE
    pcm = array("h", bytes(2 * int(0.5 * rate))) + array("h", [10000] * rate)
    levels = r._levels(pcm)
    audio, lead, tail = r._shape(pcm, levels, 0, len(levels), 0.2, 0.3)
    assert (lead, tail) == (0.2, 0.3)
    assert quiet_run(audio, 0, 1) == pytest.approx(0.2 * rate, abs=r.FRAME)  # trimmed
    assert quiet_run(audio, len(audio) - 1, -1) == pytest.approx(
        0.3 * rate, abs=r.FRAME
    )
    assert max(audio[-int(0.3 * rate) :]) == 0  # padded with digital silence
    tone_end = len(audio) - int(0.3 * rate)
    ramp = audio[tone_end - r.FRAME : tone_end]  # the last 10 ms fade out
    assert (
        list(ramp) == sorted(ramp, reverse=True) and ramp[0] > 9000 and ramp[-1] < 500
    )
    audio, lead, tail = r._shape(pcm, levels, 0, len(levels), None, None)
    assert (lead, tail) == (0.5, 0)  # measured, and kept as they are
    assert audio[0] == 0 and audio[-1] == 0 and audio[len(audio) // 2] == 10000


def long_script(series, n=20):
    script = episode_dir(series, 1) / "script.txt"
    paras = [f"Paragraph {i}. {PARA}".strip() for i in range(n)]  # ~805 characters
    script.write_text("\n\n".join(paras), encoding="utf-8")
    return script, paras


def test_paragraphs_share_requests_up_to_the_limit_and_an_edit_pays_for_itself_only(
    series, tmp_path
):
    script, paras = long_script(series)
    tts = FakeTTS()
    first = run(series, tmp_path, tts)
    assert [len(t.split("\n\n")) for t, _ in tts.calls] == [6, 6, 6, 2]  # as few as fit
    assert all(len(t) <= 5000 for t, _ in tts.calls)
    assert "\n\n".join(t for t, _ in tts.calls) == "\n\n".join(paras)
    assert first.billed == sum(len(t) for t, _ in tts.calls)
    plan = load_plan(series / "plan.yaml")
    s, ep = settings(tmp_path), plan["episodes"][0]
    edits = {
        "a word fixed": paras[:8]
        + [paras[8].replace("cosets", "groups", 1)]
        + paras[9:],
        "a paragraph added": paras[:3] + ["A new paragraph, said once."] + paras[3:],
        "two side by side": paras[:5]
        + [p + " Indeed." for p in paras[5:7]]
        + paras[7:],
        "a paragraph deleted": paras[:3] + paras[4:],
    }
    for what, now in edits.items():
        script.write_text("\n\n".join(now), encoding="utf-8")
        new = [p for p in now if p not in paras]
        assert r.cost(plan, ep, series, s) == len("\n\n".join(new)), what
        tts = FakeTTS()
        result = run(series, tmp_path, tts)
        assert [t for t, _ in tts.calls] == (["\n\n".join(new)] if new else []), what
        assert result.billed == len("\n\n".join(new)) and result.reused == len(now) - len(new)  # fmt: skip
        script.write_text("\n\n".join(paras), encoding="utf-8")
        assert run(series, tmp_path, FakeTTS()).billed == 0  # and back, for free
    again = FakeTTS()
    assert run(series, tmp_path, again).skipped and again.calls == []  # unchanged
    assert r.cost(plan, ep, series, s, force=True) == 0
    forced = run(series, tmp_path, again, force=True)
    assert (forced.billed, forced.reused, again.calls) == (0, 20, [])


def test_a_paragraph_rendered_alone_gets_its_neighbours_pauses(series, tmp_path):
    script, paras = long_script(series, 3)  # one request, so every break is measured
    run(series, tmp_path, FakeTTS())
    (_, a), (_, b), (_, c) = _pieces(series, tmp_path)
    before = [r._sidecar(f) for f in (a, b, c)]
    assert before[0]["tail"] == pytest.approx(GAP / 2, abs=0.011)
    script.write_text("\n\n".join([paras[0], paras[1] + " Edited.", paras[2]]))
    tts = FakeTTS()
    result = run(series, tmp_path, tts)
    assert len(tts.calls) == 1 and result.reused == 2
    edited = r._sidecar(_pieces(series, tmp_path)[1][1])
    # FakeTTS gave it a 0.02 s lead and no tail: both set to what it sits between.
    assert (edited["lead"], edited["tail"]) == (before[0]["tail"], before[2]["lead"])
    assert probe(result.path)[0] == pytest.approx(3 * TONE + 2 * GAP + 2 * r.PAUSE, abs=0.06)  # fmt: skip


def test_paragraphs_are_cached_losslessly_and_the_episode_is_encoded_once(
    series, tmp_path, monkeypatch
):
    """pcm_44100 in, FLAC cached, one MP3 encode: the only lossy step of the render."""
    import dataclasses

    long_script(series, 8)
    s = dataclasses.replace(settings(tmp_path), output_format="pcm_44100")
    plan = load_plan(series / "plan.yaml")
    real, encodes = subprocess.run, []

    def recording(cmd, *args, **kw):
        if "libmp3lame" in cmd or "copy" in cmd:
            encodes.append(cmd)
        return real(cmd, *args, **kw)

    monkeypatch.setattr(r.subprocess, "run", recording)
    tts = FakeTTS(fmt="pcm")
    result = render_episode(plan, plan["episodes"][0], series, s, tts)
    assert (
        len(encodes) == 1 and "copy" not in encodes[0]
    )  # one encode, no frame copying
    flacs = [f for _, f in _pieces(series, tmp_path, "pcm_44100")]
    assert all(f.read_bytes()[:4] == b"fLaC" for f in flacs)
    pcm, alignment = speak(tts.calls[0][0].split("\n\n"))
    texts = tts.calls[0][0].split("\n\n")
    first = r._split(pcm, alignment, texts, r.PAUSE, r.PAUSE)[0][0]
    decoded = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", str(flacs[0]), "-f", "s16le", "-"],
                             capture_output=True, check=True).stdout  # fmt: skip
    assert decoded == first.tobytes()  # what was cut, bit for bit
    total = sum(probe(f)[0] for f in flacs)
    assert probe(result.path)[0] == pytest.approx(
        total, abs=0.06
    )  # nothing lost at seams


def test_an_episode_cached_in_pieces_before_paragraphs_rebuilds_for_nothing(
    series, tmp_path, beep
):
    """A rename re-renders a finished episode: its old piece cache is used as it is."""
    script, paras = long_script(series, 12)  # two pieces, of 6 paragraphs each
    audio = episode_dir(series, 1) / "audio"
    audio.mkdir()
    pieces = r._keyed(settings(tmp_path), split_text(script.read_text(), 5000), r.PIECE_FORMAT)  # fmt: skip
    for _, key in pieces:  # what the piece cache held
        (audio / f"{key}.mp3").write_bytes(beep)
        (audio / f"{key}.rid").write_text("req-old")
    plan = load_plan(series / "plan.yaml")
    assert r.cost(plan, plan["episodes"][0], series, settings(tmp_path)) == 0
    tts = FakeTTS()
    result = run(series, tmp_path, tts)
    assert (result.billed, result.reused, tts.calls) == (0, 2, [])
    assert probe(result.path)[0] == pytest.approx(
        0.8, abs=0.06
    )  # the two pieces, whole
    edited = [*paras[:9], paras[9] + " Edited.", *paras[10:]]
    script.write_text("\n\n".join(edited))
    tts = FakeTTS()
    result = run(series, tmp_path, tts)
    # The changed piece's paragraphs are asked for (from then on, one by one); the other stays.
    assert [t for t, _ in tts.calls] == ["\n\n".join(edited[6:])] and result.reused == 1
    script.write_text("\n\n".join([*edited[:10], edited[10] + " Again.", edited[11]]))
    tts = FakeTTS()
    assert run(series, tmp_path, tts).reused == 1 + 5  # old piece 1, 5 paragraphs
    assert [t for t, _ in tts.calls] == [edited[10] + " Again."]


@pytest.mark.parametrize("change", ["spaces", "fewer characters"])
def test_an_alignment_cuts_despite_its_spaces_and_never_by_a_guess(change):
    texts = ["First paragraph here.", "Second one here.", "Third."]
    pcm, alignment = speak(texts)
    chars = alignment["characters"]
    if change == "spaces":  # whitespace normalized: one space for each blank line
        keep = [i for i, c in enumerate(chars) if c != "\n" or chars[i - 1] != "\n"]
    else:  # a few letters dropped from the first paragraph
        keep = [i for i, c in enumerate(chars) if i not in (2, 3, 4)]
    aligned = {k: [v[i] for i in keep] for k, v in alignment.items()}
    cut = r._split(pcm, aligned, texts, 0.2, 0.2)
    if change == "spaces":
        assert [round(t, 2) for _, _, t in cut[:2]] == [GAP / 2, GAP / 2]
    else:  # a cut by proportion could put a neighbour's words in a cached paragraph
        assert cut is None
    times = {**alignment, "character_end_times_seconds": alignment["character_end_times_seconds"][:-3]}  # fmt: skip
    assert r._split(pcm, times, texts, 0.2, 0.2) is None  # times missing: no KeyError
    for t in (None, "1.0", float("nan"), float("inf")):
        times = {**alignment, "character_start_times_seconds": [t, *alignment["character_start_times_seconds"][1:]]}  # fmt: skip
        assert r._split(pcm, times, texts, 0.2, 0.2) is None  # no TypeError either


def test_a_paragraph_without_a_sound_is_never_cached():
    texts = ["One.", "Two.", "Three."]
    pcm, alignment = speak(texts)
    squeezed = {**alignment, "character_start_times_seconds": [0.0] * len(alignment["characters"]),
                "character_end_times_seconds": [0.0] * len(alignment["characters"])}  # fmt: skip
    assert r._split(pcm, squeezed, texts, 0.2, 0.2) is None
    assert r._split(pcm, alignment, texts, 0.2, 0.2)  # as spoken: cut
    at, n = int((0.02 + TONE + GAP) * r.RATE), int(TONE * r.RATE)  # the middle tone
    pcm[at : at + n] = array("h", bytes(2 * n))
    pcm[at + n // 2 : at + n // 2 + r.FRAME] = array(
        "h", [9000] * r.FRAME
    )  # 10 ms left
    assert r._split(pcm, alignment, texts, 0.2, 0.2) is None


@pytest.mark.parametrize("bad", [-0.1, float("nan"), float("inf"), "0.2", None])
def test_a_sidecar_with_impossible_pauses_is_not_a_cached_paragraph(tmp_path, bad):
    flac = tmp_path / "p.flac"
    flac.write_bytes(b"x")
    meta = {"lead": 0.2, "tail": bad, "request_id": "", "bytes": 1}
    flac.with_suffix(".json").write_text(json.dumps(meta))
    assert r._sidecar(flac) is None
    meta["tail"] = 0.15
    flac.with_suffix(".json").write_text(json.dumps(meta))
    assert r._sidecar(flac) == meta


def test_a_response_without_timings_is_kept_apart_and_never_cached(series, tmp_path):
    class NoTimings(FakeTTS):
        def __call__(self, text, previous_ids):
            audio, _, rid = super().__call__(text, previous_ids)
            return audio, {}, rid

    with pytest.raises(RenderError, match="piece 1 of 2 isn't playable audio, or its timings don't match"):  # fmt: skip
        run(series, tmp_path, NoTimings())
    flac = _pieces(series, tmp_path)[0][1]
    assert list(flac.parent.iterdir()) == [flac.with_suffix(".response.json")]


def test_the_adapter_asks_for_the_configured_format_with_timestamps():
    import dataclasses

    asked = []
    s = dataclasses.replace(settings_obj(), output_format="pcm_44100")
    tts = r.elevenlabs_tts(s, convert=lambda **kw: asked.append(kw) or (b"a", {}, "r"))
    assert tts("hello", []) == (b"a", {}, "r")
    assert asked[0]["output_format"] == "pcm_44100" and asked[0]["seed"] == r.SEED


def test_paragraphs_with_no_silence_between_are_still_cut_and_keep_every_sample():
    texts = ["Run on.", "Straight into the next."]
    pcm, alignment = speak(texts, gap=0, shift=0)
    cut = r._split(pcm, alignment, texts, 0, 0)
    assert len(cut) == 2 and all(len(a) > 0.2 * r.RATE for a, _, _ in cut)
    lead = int(0.02 * r.RATE)  # speak's lead, trimmed to the 0 asked for
    assert sum(len(a) for a, _, _ in cut) == pytest.approx(len(pcm) - lead, abs=r.FRAME)


def test_a_resumed_stitched_render_continues_from_the_cached_paragraphs_request(
    series, tmp_path
):
    _three_pieces(series)  # 27 paragraphs: requests of 12, 12 and 3 at 10k
    with pytest.raises(RenderError):  # the first request is paid for, then an outage
        run(series, tmp_path, FakeTTS(fail_at=1), model="eleven_multilingual_v2")
    tts = FakeTTS()
    result = run(series, tmp_path, tts, model="eleven_multilingual_v2")
    # Its 12 paragraphs came from one request: its id once, not twelve times.
    assert tts.calls[0][1] == ["req-1"] and len(tts.calls) == 2
    assert result.reused == 12


# --- a paid response kept until it is stored (#113) -------------------------------------------


def _price(series, tmp_path, model="eleven_v3"):
    plan = load_plan(series / "plan.yaml")
    return r.cost(plan, plan["episodes"][0], series, settings(tmp_path, model))


def _responses(series):
    return list((episode_dir(series, 1) / "audio").glob("*.response.json"))


def test_a_response_that_could_not_be_cut_is_reused_for_free(
    series, tmp_path, monkeypatch
):
    """As when a fixed version of the app can cut what an older one couldn't."""
    _, second = (t for t, _ in _pieces(series, tmp_path))
    with monkeypatch.context() as m:
        m.setattr(r, "_split", lambda *a: None)
        with pytest.raises(RenderError) as e:
            run(series, tmp_path, FakeTTS())
        (response,) = _responses(series)
        assert str(response) in str(e.value)  # named, so it can be found or deleted
        assert _price(series, tmp_path) == len(second)  # the preview counts it as paid
        again = FakeTTS()
        with pytest.raises(RenderError) as e:
            run(series, tmp_path, again)
        assert again.calls == [] and str(response) in str(e.value)
    tts, events = FakeTTS(), []
    result = run(series, tmp_path, tts, on_progress=events.append)
    assert [t for t, _ in tts.calls] == [second]
    assert (result.billed, result.reused) == (len(second), 1)
    assert [e.note for e in events if e.stage == "piece"] == ["reused", "synthesizing"]
    assert _responses(series) == []  # deleted once its paragraphs are stored
    assert probe(result.path)[0] == pytest.approx(2 * TONE + 4 * r.PAUSE, abs=0.08)


def test_a_response_stored_in_part_gives_the_rest_for_free_even_after_an_edit(
    series, tmp_path
):
    script, paras = long_script(series, 6)  # one request
    flacs = [f for _, f in _pieces(series, tmp_path)]
    flacs[2].with_suffix(".part").mkdir(parents=True)  # the third can't be written
    with pytest.raises(RenderError, match="ffmpeg failed"):
        run(series, tmp_path, FakeTTS())
    assert [f.exists() for f in flacs] == [True, True] + [False] * 4
    flacs[2].with_suffix(".part").rmdir()
    assert _price(series, tmp_path) == 0
    edited = paras[3] + " Edited."  # between paragraphs still waiting in the response
    script.write_text("\n\n".join([*paras[:3], edited, *paras[4:]]), encoding="utf-8")
    assert _price(series, tmp_path) == len(edited)
    tts = FakeTTS()
    result = run(series, tmp_path, tts)
    assert [t for t, _ in tts.calls] == [edited] and result.billed == len(edited)
    assert _responses(series) == []
    now = [r._sidecar(f) for _, f in _pieces(series, tmp_path)]
    # the last paragraph gets the episode's end, those inside keep their measured pauses
    assert now[-1]["tail"] == r.PAUSE
    assert now[4]["tail"] == pytest.approx(GAP / 2, abs=0.011)


def test_a_rendered_episode_leaves_no_saved_response(series, tmp_path):
    long_script(series)
    run(series, tmp_path, FakeTTS())
    assert _responses(series) == []


@pytest.mark.parametrize(
    "torn", [b"{", b"[]", b"\xff", b'{"audio": "", "paragraphs": []}']
)
def test_an_unreadable_saved_response_is_priced_and_paid_for_again(series, tmp_path, torn):  # fmt: skip
    (first, flac), (second, _) = _pieces(series, tmp_path)
    flac.parent.mkdir(exist_ok=True)
    flac.with_suffix(".response.json").write_bytes(torn)
    assert _price(series, tmp_path) == len(first) + len(second)
    assert run(series, tmp_path, FakeTTS()).billed == len(first) + len(second)
    assert _responses(series) == []


@pytest.mark.parametrize("age,stitched", [(0, ["req-1"]), (r.ID_TTL_S + 60, [])])
def test_a_saved_response_is_stitched_to_only_while_its_id_is_valid(
    series, tmp_path, monkeypatch, age, stitched
):
    model = "eleven_multilingual_v2"
    _three_pieces(series)
    with monkeypatch.context() as m:
        m.setattr(r, "_split", lambda *a: None)
        with pytest.raises(RenderError):
            run(series, tmp_path, FakeTTS(), model=model)
    (response,) = _responses(series)
    then = response.stat().st_mtime - age
    os.utime(response, (then, then))
    tts = FakeTTS(fail_at=1)
    with pytest.raises(RenderError, match="outage"):
        run(series, tmp_path, tts, model=model)
    assert tts.calls[0][1] == stitched
    # its paragraphs' files are new now, whatever the id's age: no later run may use it
    audio = episode_dir(series, 1) / "audio"
    ids = [json.loads(p.read_text())["request_id"] for p in audio.glob("*.json")]
    assert sorted(set(ids)) == ["", "req-1"] and ids.count("") == 12
