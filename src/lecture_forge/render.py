"""Render scripts to MP3: synthesize with ElevenLabs, cut the audio into paragraphs (each
cached), join them in PCM and encode the episode once, tagged."""

import base64
import hashlib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import time
from array import array
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from itertools import pairwise
from operator import mul
from pathlib import Path

import httpx
from elevenlabs.client import ElevenLabs
from elevenlabs.core.api_error import ApiError

from lecture_forge.config import Settings
from lecture_forge.errors import advised
from lecture_forge.plan import save
from lecture_forge.progress import OnProgress, Progress, ignore, tell
from lecture_forge.providers import retryable_status
from lecture_forge.write import episode_dir, script_state, stale_reason

log = logging.getLogger(__name__)

CHAR_LIMITS = {  # characters per request (ElevenLabs model docs)
    "eleven_v3": 5000,
    "eleven_v4": 10000,
    "eleven_multilingual_v2": 10000,
    "eleven_flash_v2_5": 40000,
    "eleven_flash_v2": 30000,
}
NO_STITCHING = {"eleven_v3"}  # rejects previous_request_ids
MAX_PREVIOUS = 3  # ElevenLabs accepts at most 3 previous_request_ids
ID_TTL_S = 2 * 3600  # request ids can be stitched to for 2 hours
SEED = 1729  # one fixed seed for every request: steadier delivery across joins
PIECE_FORMAT = "mp3_44100_128"  # the per-piece cache before paragraphs; still read
RATE = 44100  # paragraphs are cut, cached and joined as 16-bit mono PCM at this rate
FRAME = RATE // 100  # 10 ms: the step silence is measured in, and each fade's length
SILENT = (32768 * 10 ** (-50 / 20)) ** 2  # a frame's mean square below -50 dBFS
PAUSE = 0.2  # s each side of a break with no measured neighbour (eleven_v3: 0.15-0.4)
MEASURED = ("chars_sent", "credits_used")  # render.json: what a model's renders cost
RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
            *(f"LPT{i}" for i in range(1, 10))}  # fmt: skip

# (text, previous ids) -> (audio, ElevenLabs' character alignment, request id)
TTS = Callable[[str, list[str]], tuple[bytes, dict, str]]


class RenderError(Exception):
    pass


@dataclass(frozen=True)
class Rendered:
    path: Path
    billed: int  # characters sent to ElevenLabs this run
    reused: int  # cached files (paragraphs, older pieces) used instead of paid for
    skipped: bool  # already rendered from this exact script, voice and model
    credits: int | None = None  # the plan balance's drop over this render, if any


def char_limit(model: str) -> int:
    return CHAR_LIMITS.get(model, 5000)  # unknown model: the strictest known limit


# --- splitting ------------------------------------------------------------------------


def _pack(parts: list[str], limit: int, sep: str) -> list[str]:
    out, cur = [], ""
    for part in parts:
        if cur and len(cur) + len(sep) + len(part) > limit:
            out.append(cur)
            cur = part
        else:
            cur = f"{cur}{sep}{part}" if cur else part
    return out + [cur] if cur else out


def _split_long(paragraph: str, limit: int) -> list[str]:
    """A paragraph over the limit: by sentences, then words, then (absurdly long words) chars."""
    units = []
    for sentence in re.split(r"(?<=[.!?])\s+", paragraph):
        if len(sentence) <= limit:
            units.append(sentence)
            continue
        for word in sentence.split():
            units += [word[i : i + limit] for i in range(0, len(word), limit)]
    return _pack(units, limit, " ")


def _paragraphs(text: str) -> list[str]:
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    if not paragraphs:
        raise RenderError("the script is empty")
    return paragraphs


def paragraphs(text: str, limit: int) -> list[str]:
    """The script's paragraphs, each cut as `split_text` cuts it if over the limit: what
    is cached on its own, and what an edit pays for again."""
    return [u for p in _paragraphs(text) for u in ([p] if len(p) <= limit else _split_long(p, limit))]  # fmt: skip


def split_text(text: str, limit: int) -> list[str]:
    """Pieces of at most `limit` characters, cut at paragraph breaks wherever possible: how
    episodes were cached before paragraphs were, so those caches are still found."""
    pieces, run = [], []
    for p in _paragraphs(text):
        if len(p) <= limit:
            run.append(p)
            continue
        pieces += _pack(run, limit, "\n\n") + _split_long(p, limit)
        run = []
    return pieces + _pack(run, limit, "\n\n")


# --- names and places ---------------------------------------------------------------------


def safe_filename(name: str) -> str:
    """A file or folder name valid on Windows (the Dropbox side) as well as Linux."""
    s = name.replace(":", " -").replace("/", "-").replace("\\", "-")
    s = re.sub(r'[<>"|?*\x00-\x1f]', "", s)
    s = re.sub(r"\s+", " ", s).strip().rstrip(". ")
    s = s[:120].rstrip(". ")
    if not s:
        return "untitled"
    return "_" + s if s.split(".")[0].upper() in RESERVED else s


def _album_path(settings: Settings, plan: dict) -> Path:
    """The series' folder in the output dir. Creates nothing: the cost preview uses it too."""
    base = settings.output_dir
    # e.g. D: not mounted: don't invent a Linux-only folder
    if not base.parent.exists():
        raise RenderError(
            f"{base.parent} does not exist (is the drive mounted?); "
            "set LECTURE_FORGE_OUTPUT_DIR to a folder that does"
        )
    return base / safe_filename(plan["title"])


def _keyed(settings: Settings, pieces: list[str], fmt: str) -> list[tuple[str, str]]:
    """(text, cache key) per piece or paragraph: anything that changes its audio changes
    its key.

    A stitched one is spoken in continuity with those before it, so their keys are part of
    its own: an edit re-renders every stitched one after it."""
    out: list[tuple[str, str]] = []
    stitch = settings.model_id not in NO_STITCHING
    for text in pieces:
        ident = [settings.model_id, settings.voice_id, SEED, fmt, text]
        if stitch:  # (unstitched keys stay as they were, so existing caches still hit)
            ident.append([k for _, k in out[-MAX_PREVIOUS:]])
        out.append((text, hashlib.sha256(json.dumps(ident).encode()).hexdigest()[:20]))
    return out


# --- ElevenLabs ------------------------------------------------------------------------------


def elevenlabs_tts(
    settings: Settings,
    *,
    convert: Callable[..., tuple[bytes, str]] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    attempts: int = 4,
    on_retry: Callable[[str], None] | None = None,
) -> TTS:
    """ElevenLabs text-to-speech with the same retry policy as the LLM providers. A retry
    about to wait is told to `on_retry`, or logged when nobody listens."""
    voice = settings.require("voice_id")
    if convert is None:
        client = ElevenLabs(api_key=settings.require("elevenlabs_api_key"), timeout=300)

        def convert(**kw):
            resp = client.text_to_speech.with_raw_response.convert_with_timestamps(**kw)
            data, rid = resp.data, resp._response.headers.get("request-id", "")
            alignment = data.alignment.model_dump() if data.alignment else {}
            return base64.b64decode(data.audio_base_64), alignment, rid

    def tts(text: str, previous_ids: list[str]) -> tuple[bytes, dict, str]:
        kw = {"voice_id": voice, "model_id": settings.model_id, "text": text,
              "output_format": settings.output_format, "seed": SEED}  # fmt: skip
        if previous_ids:
            kw["previous_request_ids"] = previous_ids
        for attempt in range(attempts):
            try:
                return convert(**kw)
            except ApiError as e:
                status, err, detail = e.status_code, e, f"{e.status_code} {e.body}"
            except httpx.HTTPError as e:
                status, err, detail = None, e, f"network error: {e}"
            if not retryable_status(status) or attempt == attempts - 1:
                raise RenderError(f"ElevenLabs: {detail}") from err
            delay = 10 * 2**attempt
            (on_retry or log.warning)(f"ElevenLabs {detail}; retrying in {delay}s")
            sleep(delay)

    return tts


def characters_left(settings: Settings) -> int | None:
    """Characters left on the ElevenLabs plan this cycle, or None if it can't be read."""
    try:
        sub = ElevenLabs(
            api_key=settings.require("elevenlabs_api_key")
        ).user.subscription.get()
        return sub.character_limit - sub.character_count
    except (
        ApiError,
        httpx.HTTPError,
        AttributeError,
        TypeError,
    ) as e:  # informational only
        log.warning("couldn't read the ElevenLabs balance: %s", e)
        return None


# --- rendering ------------------------------------------------------------------------------


def _script(series_dir: Path, plan: dict, ep: dict) -> str:
    n, state = ep["n"], script_state(series_dir, plan, ep)
    if state == "missing":
        raise advised(RenderError(f"write episode {n} first"), "", "write_episode")
    if state == "stale":
        raise advised(
            RenderError(
                f"episode {n}'s script no longer matches the plan "
                f"({stale_reason(series_dir, plan, ep)})"
            ),
            "; rewrite it",
            "rewrite_stale",
            series=Path(series_dir).name,
            episode=n,
        )
    return (episode_dir(series_dir, n) / "script.txt").read_text(encoding="utf-8")


def _target(
    plan: dict, ep: dict, series_dir: Path, settings: Settings,
    *, on_progress: OnProgress | None,
):  # fmt: skip
    """(script, output MP3, render state, previous state, up to date) for one episode. What
    makes it render again is a note through on_progress; None says it to nobody."""

    def say(text: str) -> None:
        if on_progress is not None:
            tell(on_progress, text, ep["n"])

    script = _script(series_dir, plan, ep)
    out = (
        _album_path(settings, plan)
        / f"{ep['n']:02d} - {safe_filename(ep['title'])}.mp3"
    )
    state = {
        "script_sha256": hashlib.sha256(script.encode()).hexdigest(),
        "model": settings.model_id,
        "voice": settings.voice_id,
        "output": str(out),
    }
    marker = episode_dir(series_dir, ep["n"]) / "render.json"
    previous = {}
    if marker.exists():
        try:
            previous = json.loads(marker.read_text(encoding="utf-8"))
        except (
            ValueError
        ):  # bad JSON or not UTF-8 (JSONDecodeError, UnicodeDecodeError)
            previous = None
        if not isinstance(previous, dict):  # torn by a crash, or hand-edited
            say(f"{marker} is unreadable; rebuilding from cached pieces")
            previous = {}
    size = out.stat().st_size if out.exists() else None
    if size == 0:  # what a power cut can leave of a finished render
        say(f"{out} is empty; rendering it again")
    up_to_date = bool(size) and {k: previous.get(k) for k in state} == state
    if up_to_date and (short := _missing(out)):  # read only when it would be skipped
        up_to_date = False
        say(
            f"{out} is {short:,} bytes short of what its header says; rendering it again"
        )
    return script, out, state, previous, up_to_date


def _missing(mp3: Path) -> int:
    """How many bytes short the file is of what its own header says: 0 when it is whole,
    longer (a tag added at the end), or says nothing. For a file that ends before its first
    audio frame, the least it can be short by.

    ffmpeg writing to a file, and ElevenLabs, record the audio's byte count in the first
    frame (the Info or Xing tag), after any ID3v2 tag: size = tag + count, exactly, for
    the 4 joined episodes and the 20 cached pieces checked on 2026-10-11. One small read
    (about 25 ms on the Dropbox drive the first time), no decode."""
    try:
        with open(mp3, "rb") as f:
            head = f.read(10)
            tag = 0
            if head[:3] == b"ID3" and len(head) == 10:
                # ID3v2: ten bytes, the last four the size of what follows, 7 bits each
                tag = 10 + (head[6] << 21 | head[7] << 14 | head[8] << 7 | head[9])
            f.seek(tag)
            frame = f.read(64)
            size = os.fstat(f.fileno()).st_size
    except OSError:  # missing, or locked by Dropbox: nothing to compare
        return 0
    if len(frame) < 64:  # it ends inside its ID3v2 tag, or before a first frame's count
        return max(0, tag + 64 - size) if tag else 0  # 0: it grew while being read
    # The tag follows the frame's header and side info: MPEG 2 or 1, mono or stereo.
    for at in (13, 21, 36):
        if frame[at : at + 4] in (b"Info", b"Xing"):
            flags = frame[at + 7]
            if flags & 2:  # a byte count is there, after the frame count if that is too
                start = at + 8 + 4 * (flags & 1)
                count = int.from_bytes(frame[start : start + 4], "big")
                return max(0, tag + count - size)
    return 0


def _measurements(marker) -> dict[str, tuple[int, int]]:
    """(characters sent, credits used) per model, from what a render.json holds: its
    "measured" part and the two places older files use, the top level (the finished
    render's model) and "unfinished". Anything that isn't two counts above zero is left out."""
    if not isinstance(marker, dict):
        return {}
    measured = marker.get("measured")
    parts = list(measured.items()) if isinstance(measured, dict) else []
    for old in (marker, marker.get("unfinished")):
        if isinstance(old, dict):
            parts.append((old.get("model"), old))
    found: dict[str, tuple[int, int]] = {}
    for model, part in parts:
        vals = [part.get(k) for k in MEASURED] if isinstance(part, dict) else [None]
        if isinstance(model, str) and all(type(v) is int and v > 0 for v in vals):
            chars, credits = found.get(model, (0, 0))
            found[model] = (chars + vals[0], credits + vals[1])
    return found


def _with_measurements(state: dict, measured: dict[str, tuple[int, int]]) -> dict:
    """`state` holding these measurements, in "measured" only: left in an older file's
    place as well, a sample would be counted twice."""
    kept = {k: v for k, v in state.items() if k not in (*MEASURED, "unfinished")}
    if measured:
        kept["measured"] = {
            m: dict(zip(MEASURED, pair)) for m, pair in measured.items()
        }
    return kept


def credit_rate(series_dir: Path, model: str) -> float | None:
    """Credits per character sent, measured over this series' earlier renders of `model`,
    those that failed after paying included."""
    chars = credits = 0
    for marker in Path(series_dir).glob("episodes/*/render.json"):
        try:
            m = json.loads(marker.read_text(encoding="utf-8"))
        except ValueError:  # torn: _target warns when that episode renders
            continue
        c, k = _measurements(m).get(model, (0, 0))
        chars, credits = chars + c, credits + k
    return credits / chars if chars > 0 else None


@dataclass(frozen=True)
class _Part:
    """Consecutive paragraphs of an episode, in order: one cached file (a paragraph's
    FLAC, or an older piece's MP3) or, with no file yet, audio still to be cut: a saved
    response (`_keep`), or with none of those either, one request to ElevenLabs."""

    units: range  # the paragraphs' numbers, from 0
    file: Path | None
    saved: Path | None = None

    @property
    def paid(self) -> bool:
        """Whether rendering it sends nothing to ElevenLabs."""
        return self.file is not None or self.saved is not None


def _layout(settings: Settings, script: str, audio: Path, n: int, on_progress: OnProgress):  # fmt: skip
    """(paragraphs as (text, key), parts, ranges whose cached file is there but bad).

    An older piece still cached and playable is used as it is, so an episode rendered
    before paragraphs were cached pays nothing to rebuild. Else each paragraph is its
    FLAC, or is in a response paid for earlier and not cut yet, or waits for a request:
    consecutive waiting ones share requests of up to the model's limit, and a repeat of
    one waiting earlier waits for that one's audio."""
    limit = char_limit(settings.model_id)
    units = _keyed(settings, paragraphs(script, limit), settings.output_format)
    texts = [t for t, _ in units]
    parts: list[_Part] = []
    bad: list[range] = []
    asked: set[str] = set()
    saved = _saved(audio)

    def ok(path: Path, span: range) -> bool:
        check = Progress("check", span.start + 1, len(units), episode=n)
        cached = path.suffix == ".mp3" or _sidecar(path) is not None
        good = cached and _playable(path, partial(on_progress, check))
        if path.exists() and not good:
            bad.append(span)
        return good

    i = 0
    for piece, key in _keyed(settings, split_text(script, limit), PIECE_FORMAT):
        j = i + 1  # a piece is consecutive paragraphs (or one cut out of a long one)
        while j < len(texts) and "\n\n".join(texts[i:j]) != piece:
            j += 1
        if ok(audio / f"{key}.mp3", range(i, j)):
            parts.append(_Part(range(i, j), audio / f"{key}.mp3"))
            i = j
            continue
        for k in range(i, j):
            flac, one = audio / f"{units[k][1]}.flac", range(k, k + 1)
            if units[k][1] in asked or ok(flac, one):
                parts.append(_Part(one, flac))
                continue
            asked.add(units[k][1])
            last, kept = parts[-1] if parts else None, saved.get(units[k][1])
            joins = last and last.file is None and last.saved == kept
            if joins and (kept or len("\n\n".join(texts[last.units.start : k + 1])) <= limit):  # fmt: skip
                parts[-1] = _Part(range(last.units.start, k + 1), None, kept)
            else:
                parts.append(_Part(one, None, kept))
        i = j
    return units, parts, bad


def _request(texts: list[str], part: _Part) -> str:
    return "\n\n".join(texts[k] for k in part.units)


def cost(
    plan: dict, ep: dict, series_dir: Path, settings: Settings,
    *, force: bool = False, on_progress: OnProgress = ignore,
) -> int:  # fmt: skip
    """Characters this episode would send to ElevenLabs now: 0 if it is already rendered
    (and not forced), else only the paragraphs not yet paid for. Each cached file it has to
    decode is reported first, as a "check" event."""
    # None: a preview rebuilds nothing, and render_episode says so when it does.
    script, _, _, _, up_to_date = _target(plan, ep, series_dir, settings, on_progress=None)  # fmt: skip
    if up_to_date and not force:
        return 0
    audio, n = episode_dir(series_dir, ep["n"]) / "audio", ep["n"]
    units, parts, bad = _layout(settings, script, audio, n, on_progress)
    texts = [t for t, _ in units]
    asked = {k for p in parts if not p.paid for k in p.units}
    for span in bad:  # said here, before the yes: render_episode replaces them
        chars = sum(len(texts[k]) for k in span if k in asked)
        which = f"paragraph {span.start + 1}" if len(span) == 1 else f"paragraphs {span.start + 1}-{span.stop}"  # fmt: skip
        if chars:
            tell(on_progress, f"episode {n}: cached audio of {which} of {len(units)} isn't playable; rendering pays for it again ({chars:,} characters)", n)  # fmt: skip
    return sum(len(_request(texts, p)) for p in parts if not p.paid)


def require_ffmpeg() -> None:
    """A machine without ffmpeg can't finish an episode, so nothing may be spent on one."""
    if shutil.which("ffmpeg") is None:
        raise RenderError("ffmpeg is not installed; it joins the pieces into one MP3")


# Files that passed _playable: (path, size, modification time in ns). In memory, for as
# long as the program runs: one command of the CLI, a GUI until it is closed.
# shortcut: damage that changes neither a file's size nor its time isn't seen until the
# program is started again; check the content (a hash kept beside each piece) if that
# ever happens.
_passed: set[tuple[str, int, int]] = set()


def _playable(mp3: Path, before_decode: Callable[[], None] = lambda: None) -> bool:
    """Whether the file is there and ffmpeg decodes all of it as audio of its kind (by its
    suffix: .flac a cached paragraph, else an MP3). A pass is remembered while the file
    keeps its size and modification time, so a render decodes a cached file once, not in
    the preview and again when it reuses it. `before_decode` is called when a decode
    (about a second for five minutes of audio) is about to run.

    An error page saved as audio, or a file damaged on disk, fails to decode: ffmpeg logs
    an error, and exits 0 all the same when the damage is past the start of the file (seen
    on 6.1.1 and 8.0.1). A file cut to under about 15/16 of the size its own header records
    decodes without one: ffmpeg only warns that the size is off. A smaller cut is a valid
    MP3 and passes."""
    if not mp3.exists():
        return False
    if shutil.which("ffmpeg") is None:  # can't tell, and nothing renders without ffmpeg
        return True
    stat = mp3.stat()
    key = (str(mp3.resolve()), stat.st_size, stat.st_mtime_ns)
    if key in _passed:
        return True
    before_decode()
    # -nostdin: or ffmpeg takes the keys typed ahead of a front end's question.
    # -f: or other audio, an error page saved as it, decodes too. FLAC frames carry a CRC.
    kind = "flac" if mp3.suffix == ".flac" else "mp3"
    proc = subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "level+warning", "-f", kind,
         "-i", str(mp3.resolve()), "-f", "null", "-"], capture_output=True, check=False,
    )  # fmt: skip
    bad = (b"[error]", b"do not match")  # "filesize and duration do not match"
    if proc.returncode != 0 or any(sign in proc.stderr for sign in bad):
        return False  # not remembered: checked again each time, never taken for cached
    _passed.add(key)
    return True


@dataclass(frozen=True)
class Preflight:
    """What rendering would spend, decided before anything is. A front end shows it and
    gets an explicit yes before calling render_episode."""

    episodes: list[
        tuple[dict, int | None, str]
    ]  # (episode, characters to send, or None and why it's skipped)
    total: int  # characters to send
    rate: (
        float | None
    )  # measured credits per character; None until a render of the model
    estimate: int  # credits: total at the measured rate, or one per character
    left: int | None  # credits left on the plan; None if it can't be read

    @property
    def ready(self) -> list[dict]:
        return [ep for ep, chars, _ in self.episodes if chars is not None]

    @property
    def over_balance(self) -> bool:
        return self.left is not None and self.estimate > self.left

    def check(self) -> None:
        """Raise if this render mustn't start: it needs more credits than the plan has, or
        there is something to spend on and no ffmpeg to finish it with."""
        if self.over_balance:
            raise RenderError(
                f"this needs about {self.estimate:,} credits but your plan has only "
                f"{self.left:,} characters left (ElevenLabs counts credits as characters)"
            )
        if self.total:
            require_ffmpeg()


def preflight(
    plan: dict,
    series_dir: Path,
    settings: Settings,
    *,
    episode: int | None,
    force: bool,
    on_progress: OnProgress = ignore,
) -> Preflight:
    """The cost of rendering one episode or every written one. Asked for all, unwritten and
    stale episodes are skipped; one requested episode raises why it can't render instead."""
    if episode is not None:
        todo = [e for e in plan["episodes"] if e["n"] == episode]
        if not todo:
            raise ValueError(f"the plan has no episode {episode}")
    else:
        todo = plan["episodes"]
    rows, total = [], 0
    rate = credit_rate(series_dir, settings.model_id)
    for ep in todo:
        state = script_state(series_dir, plan, ep)
        if state != "current" and episode is None:  # one episode: cost() says why
            why = (
                "not written yet"
                if state == "missing"
                else f"script no longer matches the plan ({stale_reason(series_dir, plan, ep)})"
            )
            rows.append((ep, None, why))
            continue
        chars = cost(plan, ep, series_dir, settings, force=force, on_progress=on_progress)  # fmt: skip
        rows.append((ep, chars, ""))
        total += chars
    left = characters_left(settings)
    # Nothing measured yet: assume the worst, one credit per character.
    return Preflight(rows, total, rate, round(total * (rate or 1.0)), left)


# --- paragraphs in PCM ------------------------------------------------------------------------
# Cut in decoded PCM at the middle of the silence around each paragraph break, never in
# MP3 frames: a frame-copied cut lost 12-93 ms at each seam in the paid test of #20.


def _sidecar(flac: Path) -> dict | None:
    """What is kept beside a cached paragraph: its lead and tail pauses (s), the id of the
    request it came from, and the FLAC's size. None if missing, unreadable, or the FLAC
    isn't that size (cut short, or replaced): the paragraph isn't cached."""
    try:
        meta = json.loads(flac.with_suffix(".json").read_text(encoding="utf-8"))
        pauses = all(type(v) in (int, float) and 0 <= v <= 60 for v in (meta["lead"], meta["tail"]))  # fmt: skip
        return meta if pauses and meta["bytes"] == flac.stat().st_size else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _pause(flac: Path, edge: str) -> float:
    meta = _sidecar(flac)
    return meta[edge] if meta else PAUSE


def _request_id(file: Path) -> str:
    """The id of the request a cached file came from, "" once ElevenLabs no longer stitches to it."""
    meta = file.with_suffix(".rid" if file.suffix == ".mp3" else ".json")
    try:
        if time.time() - meta.stat().st_mtime >= ID_TTL_S:
            return ""
        text = meta.read_text(encoding="utf-8")
        return text.strip() if file.suffix == ".mp3" else json.loads(text)["request_id"]
    except (OSError, ValueError, KeyError, TypeError):
        return ""


def _keep(
    audio: Path, paragraphs: dict[str, str], sound: bytes, alignment: dict, request_id: str
) -> Path:  # fmt: skip
    """Save what ElevenLabs sent for these paragraphs (text by cache key, in order) before
    anything can go wrong with it: it is paid for, and a retry takes it from here."""
    path = audio / f"{next(iter(paragraphs))}.response.json"
    save(path, json.dumps({"request_id": request_id, "paragraphs": paragraphs, "alignment": alignment,
                           "audio": base64.b64encode(sound).decode()}))  # fmt: skip
    return path


def _response(path: Path) -> dict | None:
    """A saved response, its audio as bytes; None if the file is unreadable."""
    try:
        r = json.loads(path.read_text(encoding="utf-8"))
        r["audio"] = base64.b64decode(r["audio"], validate=True)
        kinds = {"paragraphs": dict, "alignment": dict, "request_id": str}
        return r if all(isinstance(r[k], t) for k, t in kinds.items()) else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _saved(audio: Path) -> dict[str, Path]:
    """The saved response each paragraph (by cache key) can still be cut from: none, but
    after a render that stopped between paying for one and storing all of it."""
    found = {path: _response(path) for path in sorted(audio.glob("*.response.json"))}
    return {key: path for path, r in found.items() if r for key in r["paragraphs"]}


def _decode(audio: bytes, fmt: str) -> array | None:
    """ElevenLabs' audio as PCM samples, or None if it doesn't decode."""
    kind, rate = fmt.split("_")[:2]
    src = ["-f", "s16le", "-ar", rate, "-ac", "1"] if kind == "pcm" else ["-f", "mp3"]
    proc = subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "level+warning", *src, "-i", "pipe:0",
         "-f", "s16le", "-ar", str(RATE), "-ac", "1", "pipe:1"],
        input=audio, capture_output=True, check=False,
    )  # fmt: skip
    if proc.returncode != 0 or b"[error]" in proc.stderr or not proc.stdout:
        return None
    pcm = array("h")
    pcm.frombytes(proc.stdout)
    return pcm


def _levels(pcm: array) -> list[float]:
    """Mean square of each 10 ms frame."""
    frames = (pcm[i : i + FRAME] for i in range(0, len(pcm), FRAME))
    return [sum(map(mul, f, f)) / len(f) for f in frames]


def _cut(levels: list[float], a: int, b: int) -> int | None:
    """The frame at the middle of the longest silence that overlaps frames a..b, or None."""
    best, i = None, a
    while i <= b:
        if levels[i] >= SILENT:
            i += 1
            continue
        s, e = i, i + 1
        while s > 0 and levels[s - 1] < SILENT:
            s -= 1
        while e < len(levels) and levels[e] < SILENT:
            e += 1
        if best is None or e - s > best[1] - best[0]:
            best = (s, e)
        i = e
    return None if best is None else (best[0] + best[1]) // 2


def _fade(pcm: array) -> None:
    n = min(FRAME, len(pcm) // 2)
    for i in range(n):
        pcm[i] = pcm[i] * i // n
        pcm[-1 - i] = pcm[-1 - i] * i // n


def _silence(samples: int) -> array:
    return array("h", bytes(2 * max(0, samples)))


def _shape(pcm, levels, fa, fb, lead_to, tail_to) -> tuple[array, float, float]:  # fmt: skip
    """One paragraph's audio, frames fa to fb: the silence it starts and ends with is
    measured, and set to lead_to/tail_to seconds where given (trimmed, or padded with
    digital silence); each edge is faded. Returns (audio, lead, tail), pauses in seconds."""
    start, end = fa * FRAME, min(fb * FRAME, len(pcm))
    a, b = fa, fb
    while a < fb and levels[a] < SILENT:
        a += 1
    while b > a and levels[b - 1] < SILENT:
        b -= 1
    voice, after = min(a * FRAME, end), min(b * FRAME, end)  # where speech starts, ends
    after = max(voice, after)
    lead = voice - start if lead_to is None else round(lead_to * RATE)
    tail = end - after if tail_to is None else round(tail_to * RATE)
    body = pcm[max(start, voice - lead) : min(end, after + tail)]
    _fade(body)
    out = _silence(lead - (voice - start)) + body + _silence(tail - (end - after))
    return out, lead / RATE, tail / RATE


def _split(pcm: array, alignment: dict, texts: list[str], lead: float, tail: float):
    """One request's audio cut into its paragraphs, as (audio, lead, tail) each.

    ElevenLabs' character times find each break's window (from the end of one paragraph to
    the start of the next), and the cut is at the middle of the silence measured there:
    the times alone were up to 0.5 s off the real pause. The request's own ends can't be
    trusted (a 0.02 s lead, a sound cut off at the end), so the end is cut in the silence
    after the last word, and the first paragraph's lead and the last's tail are set to
    `lead` and `tail`: the pauses of their neighbours in the episode.

    None, and nothing to cache, when the alignment doesn't spell the text as sent (spaces
    aside), or a paragraph would come out without a sound: cut by a guess, a paragraph
    could hold its neighbour's words, and be reused as it is on every render after."""
    chars = alignment.get("characters") or []
    starts = alignment.get("character_start_times_seconds") or []
    ends = alignment.get("character_end_times_seconds") or []
    marks = [k for k, c in enumerate(chars) if not c.isspace()]  # spaces may differ
    sizes = [sum(not c.isspace() for c in t) for t in texts]
    spelled = "".join(c for t in texts for c in t if not c.isspace())
    if not marks or len(starts) != len(chars) or len(ends) != len(chars) or "".join(chars[k] for k in marks) != spelled:  # fmt: skip
        return None
    if not all(type(t) in (int, float) and math.isfinite(t) for t in (*starts, *ends)):
        return None
    levels = _levels(pcm)
    last = len(levels) - 1

    def frame(t: float) -> int:
        return min(max(0, int(t * RATE) // FRAME), last)

    cuts, done = [0], 0
    for size in sizes[:-1]:
        done += size
        a, b = frame(ends[marks[done - 1]]), frame(starts[marks[done]])
        a, b = min(a, b), max(a, b)
        at = _cut(levels, a, b)
        if at is None:  # no silence there: the quietest frame
            at = min(range(a, b + 1), key=levels.__getitem__)
        cuts.append(max(at, cuts[-1] + 1))
    at = _cut(levels, frame(ends[marks[-1]]), last)
    cuts.append(max(len(levels) if at is None else at, cuts[-1] + 1))
    # under 30 ms of sound: no word, or one the 10 ms fades would all but erase
    if any(sum(v >= SILENT for v in levels[fa:fb]) < 3 for fa, fb in pairwise(cuts)):
        return None
    return [
        _shape(pcm, levels, fa, fb, lead if k == 0 else None, tail if k == len(texts) - 1 else None)
        for k, (fa, fb) in enumerate(pairwise(cuts))
    ]  # fmt: skip


def _store(flac: Path, pcm: array, lead: float, tail: float, request_id: str) -> None:
    """Cache one paragraph losslessly, with its pauses beside it; a FLAC is only there
    once it and its pauses are fully on disk."""
    part = flac.with_suffix(".part")
    proc = subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "s16le", "-ar", str(RATE),
         "-ac", "1", "-i", "pipe:0", "-f", "flac", str(part)],
        input=pcm.tobytes(), capture_output=True, check=False,
    )  # fmt: skip
    if (
        proc.returncode != 0
    ):  # a .part left behind is never read, and overwritten next time
        raise RenderError(f"ffmpeg failed: {proc.stderr.decode(errors='replace').strip()[-500:]}")  # fmt: skip
    with open(part, "rb+") as f:  # or a power cut can cache a paragraph cut short
        os.fsync(f.fileno())
    meta = {"lead": round(lead, 3), "tail": round(tail, 3), "request_id": request_id,
            "bytes": part.stat().st_size}  # fmt: skip
    save(flac.with_suffix(".json"), json.dumps(meta))
    os.replace(part, flac)


def _join(files: list[Path], out: Path, tags: dict[str, str]) -> None:
    """Decode the files, join them in PCM, encode the episode once and tag it; publish
    atomically so Dropbox never syncs a half file."""
    tmp = out.with_name(f".{out.name}.part")
    try:
        cmd = ["ffmpeg", "-nostdin", "-loglevel", "error", "-xerror", "-y"]
        for f in files:
            cmd += ["-i", str(f.resolve())]
        graph = "".join(f"[{i}:a]" for i in range(len(files)))
        # -xerror: without it a corrupt file after a good one exits 0 with a truncated file.
        cmd += ["-filter_complex", f"{graph}concat=n={len(files)}:v=0:a=1[a]", "-map", "[a]",
                "-ar", str(RATE), "-ac", "1", "-c:a", "libmp3lame", "-b:a", "128k",
                "-map_metadata", "-1", "-id3v2_version", "3"]  # fmt: skip
        for k, v in tags.items():
            cmd += ["-metadata", f"{k}={v}"]
        proc = subprocess.run(
            [*cmd, "-f", "mp3", str(tmp)], capture_output=True, text=True, check=False
        )
        if proc.returncode != 0:
            raise RenderError(f"ffmpeg failed: {proc.stderr.strip()[-500:]}")
        # Or a power cut can keep the rename and lose the audio. rb+: Windows flushes
        # only a handle that can write.
        with open(tmp, "rb+") as f:
            os.fsync(f.fileno())
        os.replace(tmp, out)
    finally:
        tmp.unlink(missing_ok=True)  # gone after the rename; else never left in Dropbox


def render_episode(
    plan: dict,
    ep: dict,
    series_dir: Path,
    settings: Settings,
    tts: TTS,
    *,
    force: bool = False,
    balance: Callable[[], int | None] | None = None,
    on_progress: OnProgress = ignore,
) -> Rendered:
    """`balance` reads the plan's credit balance; read before and after synthesis, the drop
    is recorded in render.json as what this episode cost, also when the render then fails."""
    script, out, state, previous, up_to_date = _target(plan, ep, series_dir, settings, on_progress=on_progress)  # fmt: skip
    if up_to_date and not force:
        return Rendered(out, 0, 0, True)
    require_ffmpeg()  # before any folder or paid request
    # Folders only now, after the skip check: a cost preview or a skip creates nothing.
    out.parent.parent.mkdir(exist_ok=True)  # the output dir; its parent was checked
    out.parent.mkdir(exist_ok=True)
    n = ep["n"]
    d = episode_dir(series_dir, n)
    marker = d / "render.json"
    audio_dir = d / "audio"
    audio_dir.mkdir(exist_ok=True)
    stitch = settings.model_id not in NO_STITCHING
    files, ids, billed, reused, before = [], [], 0, 0, None
    units, parts, _ = _layout(settings, script, audio_dir, n, on_progress)
    texts = [t for t, _ in units]
    flac = [audio_dir / f"{key}.flac" for _, key in units]
    try:
        for k, part in enumerate(parts, 1):
            note = "reused" if part.paid else "synthesizing"
            on_progress(Progress("piece", k, len(parts), note, episode=n))
            reused += part.paid
            if part.file:
                files.append(part.file)
                ids.append(_request_id(part.file) if stitch else "")
                continue
            first, stop, path = part.units.start, part.units.stop, part.saved
            if path is None:
                if balance and not billed:  # just before the first request paid for
                    before = balance()
                # the 3 most recent requests before this one; "" (expired) is skipped
                context = list(dict.fromkeys(i for i in reversed(ids) if i))[:MAX_PREVIOUS][::-1]  # fmt: skip
                text = _request(texts, part)
                sent = tts(text, context if stitch else [])
                billed += len(text)  # paid for, even if saving it fails below
                path = _keep(audio_dir, {units[i][1]: texts[i] for i in part.units}, *sent)  # fmt: skip
            response = _response(path)
            lead = _pause(flac[first - 1], "tail") if first else PAUSE
            tail = _pause(flac[stop], "lead") if stop < len(units) else PAUSE
            pcm = response and _decode(response["audio"], settings.output_format)
            cut = pcm and _split(pcm, response["alignment"], list(response["paragraphs"].values()), lead, tail)  # fmt: skip
            if not cut:  # e.g. an error page, or no timings: never cached
                raise RenderError(
                    f"episode {n}: what ElevenLabs sent for piece {k} of {len(parts)} "
                    "isn't playable audio, or its timings don't match its text. It is "
                    f"kept in {path}: rendering again tries that file again and pays "
                    "nothing for it. To pay for the piece again instead, delete the file"
                )
            # A later resume stitches to this request only if it was made in this run: the
            # cache dates a request by its paragraph's file, which is new either way.
            request_id = "" if part.saved else response["request_id"]
            by_key = dict(zip(response["paragraphs"], cut))
            for i in part.units:
                _store(flac[i], *by_key[units[i][1]], request_id)
                files.append(flac[i])
            ids.append(_request_id(path) if stitch else "")
            # An edit can leave it in two parts, with new text between them.
            if all(p.saved != path for p in parts[k:]):
                path.unlink()
    finally:  # also after a failed request or Ctrl-C: the requests before it were paid for
        after = balance() if balance and billed else None
        # Counts can lag, or be topped up mid-render: only a drop is a cost.
        credits = before - after if before is not None and after is not None else 0
        # Added to the episode's earlier measurement of this model: a small edit's sample
        # mustn't replace a whole episode's. The other models' are kept as they are.
        measured = _measurements(previous)
        if credits > 0:
            sent, used = measured.get(state["model"], (0, 0))
            measured[state["model"]] = (sent + billed, used + credits)
            # Saved before the join, beside what the up-to-date check reads: a render
            # that fails from here on has still measured the rate.
            kept = json.dumps(_with_measurements(previous, measured), indent=2)
            try:
                save(marker, kept)
            except OSError as e:  # never in place of the error that stopped the render
                log.warning("couldn't save the measured credits: %s", e)
    # A rebuild that sends nothing keeps them, and so does a render in another model.
    state = _with_measurements(state, measured)
    artist = plan["author"] or "lecture-forge"
    on_progress(Progress("join", episode=ep["n"]))
    _join(files, out, {
        "title": ep["title"], "album": plan["title"], "artist": artist, "album_artist": artist,
        "track": f"{ep['n']}/{max(e['n'] for e in plan['episodes'])}", "genre": "Speech",
    })  # fmt: skip
    save(marker, json.dumps(state, indent=2))
    _remove_replaced(previous.get("output"), out, settings, ep["n"])
    on_progress(Progress("done", episode=ep["n"]))
    return Rendered(out, billed, reused, False, credits if credits > 0 else None)


def _remove_replaced(old: str | None, new: Path, settings: Settings, n: int) -> None:
    """After a rename, delete this episode's previous MP3 so the playlist has no duplicate.

    Only a file this app wrote: an .mp3 for this episode number inside the output folder."""
    if not old:
        return
    old_path = Path(old)
    # On a case-insensitive drive (Dropbox on D:) a case-only rename is the same file.
    if old_path.exists() and new.exists() and os.path.samefile(old_path, new):
        return
    base = settings.output_dir.resolve()
    if (
        old_path != new
        and old_path.suffix == ".mp3"
        and old_path.name.startswith(f"{n:02d} - ")
        and old_path.resolve().is_relative_to(base)
        and old_path.is_file()
    ):
        old_path.unlink()
