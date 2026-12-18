import argparse
import re
import sys
from collections.abc import Callable
from pathlib import Path

from lecture_forge import render
from lecture_forge.config import ConfigError, Settings, load_settings
from lecture_forge.contents import check_findable, find_chapters, save_chapters
from lecture_forge.plan import (
    CONTINUES_RULE,
    MAX_MINUTES,
    SLUG_RULE,
    PlanError,
    check_continues,
    check_new_plan,
    load_plan,
    make_plan,
    reusable_plan,
    series_dir,
    write_plan,
)
from lecture_forge.progress import Progress
from lecture_forge.providers import ProviderError, complete_switching
from lecture_forge.source import (
    Source,
    books_note,
    chapters,
    chapters_path,
    check_one_book,
    open_source,
    outline,
    scanned_note,
    split_parts,
    split_pdf,
    unplaced_chapters,
)
from lecture_forge.style_guide import StyleGuideError, load_style_guide
from lecture_forge.write import (
    WriteError,
    continued_recap,
    episodes_to_write,
    on_old_recap,
    series_on_old_recap,
    write_episode,
)

# The CLI's project is the folder it runs in; the engine takes the root explicitly.
ROOT = Path(".")

# The engine's advice (errors.advised) in this front end's words: the flag or command that
# does it.
ADVICE = {
    "replace_plan": "; pass --force to replace it",
    "rewrite_episode": "; pass --force to rewrite it",
    "rewrite_recap": "; rewrite it: lecture-forge write {series} --episode {episode} --force",
    "other_series": "; use another --series for {what}",
    "say_continues": "; edit it to say so, or leave out --continues",
    "write_episode": " (lecture-forge write)",
    "rewrite_stale": "; rewrite it: lecture-forge write {series} --episode {episode}",
    "one_book": (
        "; split it into one PDF per book (lecture-forge split), plan pages inside one of "
        "them with --range, or pass --one-book if the file really is one book"
    ),
    "split_ranges": (
        "; to split it anyway, give the pages of each part, e.g. --range 1-520 521-1032"
    ),
    "smaller_part": (
        ". Use a smaller page range: plan one chapter at a time with --range "
        "(lecture-forge outline lists the chapter pages), or split the episode in "
        "plan.yaml. Or use the claude-code provider, which reads the pages as it goes"
    ),
}


# The note on later episodes a write leaves on an old recap, by their state
# (write.on_old_recap): what follows "episode 2", and what follows "episodes 2 and 3".
BUILT = "built on the old summary and puzzle"
OLD_RECAP = {
    "current": (
        f"is {BUILT}; rewrite it with --force if the recap matters",
        f"are {BUILT}; rewrite them with --force if the recap matters",
    ),
    "stale": (
        f"is {BUILT} and no longer matches the plan; write it again (no --force needed)",
        f"are {BUILT} and no longer match the plan; write them again in order (no --force needed)",
    ),
}


def _worded(e: Exception) -> str:
    """An error's message, with the engine's advice said the CLI's way."""
    advice = ADVICE.get(getattr(e, "fix", None))
    return str(e) if advice is None else e.problem + advice.format(**e.details)


def llm(
    settings: Settings,
    system: str,
    user: str,
    pdf: Path | None = None,
    *,
    interactive: bool,
    ask: Callable[[str], str] = input,
) -> tuple[str, Settings]:
    """complete_switching() with the terminal as the chooser: when retries run out, show
    the error and ask which provider to switch to."""

    def choose(e: ProviderError) -> str:
        print(f"error: {_worded(e)}", file=sys.stderr)
        return ask(f"Switch provider? [{'/'.join(e.alternatives)}/n]: ").strip()

    return complete_switching(
        settings,
        system,
        user,
        pdf,
        choose=choose if interactive else None,
        on_note=print,
    )


def _find_chapters(src: Source) -> None:
    """outline --find-chapters: have the LLM read them, and keep them beside the PDF."""
    check_findable(src)  # before an LLM call is spent
    settings = load_settings(root=ROOT)

    def show(event: Progress) -> None:
        if event.stage == "contents":
            print(f"Reading the contents pages with {settings.provider}...", flush=True)
        elif event.stage == "confirm":
            left = event.total - event.done
            print(f"Looking for the first page of {left} chapters...", flush=True)
        elif event.stage == "note":
            print(event.note)

    found = find_chapters(src, _provider_call(settings, False), on_progress=show)
    print(f"Saved {save_chapters(src, found)}")


def cmd_outline(args: argparse.Namespace) -> None:
    src = open_source(args.source)
    if args.find_chapters:
        _find_chapters(src)
    unit = "pages" if src.kind == "pdf" else "lines"
    print(f"{src.path.name}: {src.length} {unit}")
    if problem := books_note(src):
        print(f"problem: {problem}")
    if note := scanned_note(src):
        print(note)
    entries = outline(src)
    if not entries:
        print("(no bookmarks or headings found)")
        if src.kind == "pdf":
            print(
                f"To have the LLM read the chapters from the contents pages: {_finder(src)}"
            )
    # The numbers --chapter takes. A top-level bookmark that starts no chapter is on an
    # earlier page than the next chapter, so the page tells the two apart.
    starts = [start for _, start, _ in chapters(src)]
    n = 0
    for level, title, loc in entries:
        number = ""
        if level == 1 and starts[n : n + 1] == [loc]:
            n += 1
            number = f"{n}. "
        print(f"{'  ' * (level - 1)}{number}{title}  [{loc}]")
    if entries and not starts and src.kind == "pdf" and (problem := _unplaced(src)):
        print(f"problem: {problem}")


def _finder(src: Source) -> str:
    return f'lecture-forge outline "{src.path}" --find-chapters'


def _unplaced(src: Source) -> str | None:
    """What to do about saved chapters without a page, if there are any."""
    if not (titles := unplaced_chapters(src)):
        return None
    return (
        f"the first page of {', '.join(map(repr, titles))} couldn't be confirmed. Put it in "
        f"{chapters_path(src)}, or delete the entry there; --chapter works after that"
    )


def _range(text: str | None, src: Source) -> tuple[int, int]:
    if text is None:
        return 1, src.length
    if not (m := re.fullmatch(r"(\d+)-(\d+)", text)):
        raise ValueError(f"--range must look like 12-30, got {text!r}")
    start, end = int(m[1]), int(m[2])
    if not 1 <= start <= end <= src.length:
        raise ValueError(f"Bad range {start}-{end}: {src.path.name} has 1-{src.length}")
    return start, end


def cmd_split(args: argparse.Namespace) -> None:
    src = open_source(args.source)
    ranges = [_range(text, src) for text in args.range] if args.range else None
    parts = split_parts(src, ranges)
    print(f"Splitting {src.path.name} ({src.length} pages):")
    for start, end, out in parts:
        print(f"  pages {start}-{end} -> {out}", flush=True)
    split_pdf(src, parts)
    print(f"Done. {src.path.name} is unchanged.")


def _chapter(n: int, src: Source) -> tuple[str, int, int]:
    """--chapter N: (title, first page, last page) of the Nth top-level bookmark."""
    found = chapters(src)
    if not found:
        if src.kind == "pdf" and not outline(src):
            raise ValueError(
                f"{src.path.name} has no chapter bookmarks; use --range, or have the LLM "
                f"find the chapters: {_finder(src)}"
            )
        raise ValueError(
            (src.kind == "pdf" and _unplaced(src))
            or f"{src.path.name} has no chapter bookmarks; use --range "
            "(see lecture-forge outline)"
        )
    if not 1 <= n <= len(found):
        raise ValueError(
            f"--chapter {n}: {src.path.name} has chapters 1-{len(found)} "
            "(see lecture-forge outline)"
        )
    return found[n - 1]


def _part(args: argparse.Namespace, src: Source) -> tuple[int, int]:
    """The (start, end) --range or --chapter asks for: the whole source without them."""
    if args.chapter is None:
        return _range(args.range, src)
    title, start, end = _chapter(args.chapter, src)
    print(f"Chapter {args.chapter}: {title}, pages {start}-{end}")
    return start, end


def _check_series(slug: str) -> Path:
    try:
        return series_dir(ROOT, slug)
    except (
        ValueError
    ):  # the name breaks the engine's rule: say it of this front end's flag
        raise ValueError(f"--series {SLUG_RULE}, got {slug!r}") from None


def _continues(args: argparse.Namespace) -> str:
    """--continues, checked before an LLM call is spent: another series, already planned."""
    slug = args.continues
    if slug is None:
        return ""
    try:
        check_continues(ROOT, args.series, slug)
    except PlanError:  # the engine's rule, said of this front end's flag
        raise ValueError(
            f"--continues must name {CONTINUES_RULE}, got {slug!r}"
        ) from None
    return slug


def _provider_call(settings: Settings, auto: bool):
    """A (system, user, pdf) -> text call that keeps a provider switch for later calls."""
    interactive = not auto and sys.stdin.isatty()
    current = {"settings": settings}

    def call(system: str, user: str, pdf: Path | None) -> str:
        text, current["settings"] = llm(
            current["settings"], system, user, pdf, interactive=interactive
        )
        return text

    return call


def cmd_plan(args: argparse.Namespace) -> None:
    out = _check_series(args.series) / "plan.yaml"
    check_new_plan(out, args.force)  # before spending an LLM call
    continues = _continues(args)
    if continues:
        try:  # their plan must load; a last episode not written yet is only worth saying
            continued_recap(continues, out.parent)
        except WriteError as e:
            print(
                f"note: {_worded(e)}. Until then the first episode of {args.series} "
                "can't be written."
            )
    settings = load_settings(root=ROOT)
    guide = load_style_guide(settings.style_guide_path)
    src = open_source(args.source)
    start, end = _part(args, src)
    if not args.one_book and (
        note := check_one_book(src, start, end, chapter=args.chapter is not None)
    ):
        print(f"note: {note}")
    call = _provider_call(settings, args.auto)

    unit = "pages" if src.kind == "pdf" else "lines"
    print(f"Planning {src.path.name} {unit} {start}-{end} with {settings.provider}...")
    if note := scanned_note(src, start, end):
        print(note)
    plan = make_plan(src, guide, start, end, call)
    write_plan(plan, src, out, force=args.force, continues=continues)
    episodes = plan["episodes"]
    for n, e in enumerate(episodes, 1):
        print(
            f"{n}. {e['title']}  {unit} {e['start']}-{e['end']}  ~{e['est_minutes']} min"
        )
    total = sum(e["est_minutes"] for e in episodes)
    n = len(episodes)
    print(f"{n} episode{'s' * (n != 1)}, ~{total} min total -> {out}")
    print("Review and edit the plan before writing scripts.")


def _episodes(ns: list[int]) -> str:
    """In words: "episode 2", "episodes 2 and 3", "episodes 2, 3 and 5"."""
    if len(ns) == 1:
        return f"episode {ns[0]}"
    return f"episodes {', '.join(map(str, ns[:-1]))} and {ns[-1]}"


def cmd_write(args: argparse.Namespace) -> None:
    series_dir = _check_series(args.series)
    plan_path = series_dir / "plan.yaml"
    if not plan_path.is_file():
        raise FileNotFoundError(
            f"{plan_path} not found; run `lecture-forge plan` first"
        )
    plan = load_plan(plan_path, root=ROOT)
    todo = episodes_to_write(plan, series_dir, episode=args.episode, force=args.force)
    settings = load_settings(root=ROOT)
    guide = load_style_guide(settings.style_guide_path)
    call = _provider_call(settings, args.auto)
    unit = plan["unit"]
    for ep, action, why in todo:
        if action == "skip":
            print(f"Episode {ep['n']}: {ep['title']}: {why}, skipping")
            continue
        if why:  # stale: the plan changed since it was written
            print(f"Episode {ep['n']}: {ep['title']}: plan changed ({why}), rewriting")
        where = f"{unit} {ep['start']}-{ep['end']}"
        print(
            f"Episode {ep['n']}: {ep['title']} ({where}): drafting, then critiquing...",
            flush=True,
        )
        if note := scanned_note(plan["source"], ep["start"], ep["end"]):
            print(f"  {note}")
        w = write_episode(plan, ep, guide, call, series_dir)
        print(f"  -> {w.dir / 'script.txt'}  {w.words} words, ~{w.minutes:.0f} min")
        if w.minutes > MAX_MINUTES:
            print(
                f"  note: over {MAX_MINUTES} minutes; consider splitting it in plan.yaml"
            )
        if w.split:
            print(
                f"  note: the writer suggests a split: {w.split} (plan.yaml is unchanged)"
            )
        later = on_old_recap(plan, series_dir, todo, ep)
        for state, (one, several) in OLD_RECAP.items():
            if ns := [n for n, s in later if s == state]:
                print(f"  note: {_episodes(ns)} {one if len(ns) == 1 else several}")
        for series, n, state in series_on_old_recap(plan, series_dir, todo, ep):
            print(f"  note: episode {n} of series {series} {OLD_RECAP[state][0]}")
    print("Review the script.txt files before rendering audio.")


def cmd_render(args: argparse.Namespace) -> None:
    series_dir = _check_series(args.series)
    plan_path = series_dir / "plan.yaml"
    if not plan_path.is_file():
        raise FileNotFoundError(
            f"{plan_path} not found; run `lecture-forge plan` first"
        )
    plan = load_plan(plan_path, root=ROOT)
    settings = load_settings(root=ROOT)
    settings.require("elevenlabs_api_key")
    settings.require("voice_id")
    checking = set()

    # A note (why an episode is rendered again, a cached piece gone bad and what replacing
    # it costs) is printed as it is.
    def note(event: Progress) -> None:
        if event.stage == "note":
            print(event.note, file=sys.stderr)

    # In the preview a decode per cached piece takes about a second: say so, once per episode.
    def show(event: Progress) -> None:
        note(event)
        if event.stage == "check" and event.episode not in checking:
            checking.add(event.episode)
            print(f"Checking episode {event.episode}'s cached pieces...", flush=True)

    p = render.preflight(
        plan, series_dir, settings, episode=args.episode, force=args.force, on_progress=show
    )  # fmt: skip
    for ep, chars, why in p.episodes:
        if chars is None:
            print(f"Episode {ep['n']}: {ep['title']}: {why}, skipping")
            continue
        cost = (
            f"~{round(chars * p.rate):,} credits ({chars:,} characters)"
            if p.rate
            else f"{chars:,} characters"
        )
        print(f"Episode {ep['n']}: {ep['title']}: {cost} to synthesize")
    balance = (
        f"; {p.left:,} credits left on your ElevenLabs plan"
        if p.left is not None
        else ""
    )
    if p.rate:
        cost = f"~{p.estimate:,} credits ({p.total:,} characters at {p.rate:.2f}/char, measured)"
    else:
        cost = f"{p.total:,} characters (about as many credits; no render measured yet for {settings.model_id})"
    print(f"Total: {cost}{balance}")
    p.check()  # over the balance, or no ffmpeg to finish with
    if p.total and not args.yes:  # spending money always needs a yes
        if not sys.stdin.isatty():
            raise render.RenderError(
                "rendering spends ElevenLabs credits; pass --yes to confirm"
            )
        if input("Render? [y/N] ").strip().lower() not in ("y", "yes"):
            raise render.RenderError("cancelled; nothing was spent")
    tts = render.elevenlabs_tts(settings)
    for ep in p.ready:
        print(f"Episode {ep['n']}: {ep['title']}: rendering...", flush=True)
        res = render.render_episode(
            plan, ep, series_dir, settings, tts, force=args.force,
            balance=lambda: render.characters_left(settings), on_progress=note,
        )  # fmt: skip
        if res.skipped:
            print(f"  already rendered: {res.path}")
        else:
            credits = f", {res.credits:,} credits" if res.credits else ""
            print(
                f"  -> {res.path}  ({res.billed:,} characters sent, {res.reused} pieces reused{credits})"
            )


def cmd_run(args: argparse.Namespace) -> None:
    """plan, write --all, render --all. Every step skips finished work, so a failed or
    interrupted run picks up where it stopped when run again."""
    plan_path = _check_series(args.series) / "plan.yaml"
    settings = load_settings(root=ROOT)
    settings.require("elevenlabs_api_key")  # fail now, not after an hour of writing
    settings.require("voice_id")
    continues = _continues(args)
    part = None
    if plan_path.exists() and (args.range, args.chapter) != (None, None):
        # or a mistyped --chapter would write and render the chapter planned before
        part = _part(args, open_source(args.source))
    plan = reusable_plan(plan_path, args.source, root=ROOT, part=part, continues=continues)  # fmt: skip
    if plan is not None:
        print(f"Using the existing {plan_path} (delete it to plan again)")
    else:
        cmd_plan(argparse.Namespace(
            source=args.source, series=args.series, range=args.range, force=False,
            auto=args.auto, continues=args.continues, chapter=args.chapter,
            one_book=args.one_book,
        ))  # fmt: skip
        if not args.auto:  # the approval gate: review the plan, then run again
            print("Run the same command again to write and render, or pass --auto.")
            return
    cmd_write(argparse.Namespace(
        series=args.series, episode=None, all=True, force=False, auto=args.auto
    ))  # fmt: skip
    cmd_render(argparse.Namespace(
        series=args.series, episode=None, all=True, force=False, yes=args.yes
    ))  # fmt: skip


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()  # prog defaults to the name typed
    sub = parser.add_subparsers(required=True)
    p = sub.add_parser("outline", help="show a source's length and bookmarks/headings")
    p.add_argument("source")
    p.add_argument(
        "--find-chapters",
        action="store_true",
        help="for a PDF without bookmarks: have the LLM read its contents pages and find "
        "where each chapter starts (2-3 LLM calls), and save that beside the PDF",
    )
    p.set_defaults(func=cmd_outline)
    p = sub.add_parser(
        "split", help="split a PDF that holds several books into one PDF per book"
    )
    p.add_argument("source")
    p.add_argument(
        "--range",
        nargs="+",
        metavar="A-B",
        help="the pages of each part, e.g. 1-520 521-1032 (default: the books found)",
    )
    p.set_defaults(func=cmd_split)
    p = sub.add_parser("plan", help="propose an episode plan (series/<slug>/plan.yaml)")
    p.add_argument("source")
    p.add_argument(
        "--series", required=True, help="name for this series, e.g. topology"
    )
    part = p.add_mutually_exclusive_group()
    part.add_argument("--range", help="only plan these pages/lines, e.g. 120-185")
    part.add_argument(
        "--chapter",
        type=int,
        metavar="N",
        help="only plan the Nth top-level bookmark of a PDF (outline numbers them)",
    )
    p.add_argument(
        "--continues",
        metavar="SERIES",
        help="open by recapping the last episode of this series, e.g. ch3",
    )
    p.add_argument(
        "--one-book",
        action="store_true",
        help="plan a PDF that looks like several books in one file as one book",
    )
    p.add_argument("--force", action="store_true", help="replace an existing plan.yaml")
    p.add_argument(
        "--auto", action="store_true", help="never prompt (no provider switching)"
    )
    p.set_defaults(func=cmd_plan)
    p = sub.add_parser(
        "write", help="write episode scripts (script pass, then critique)"
    )
    p.add_argument("series")
    which = p.add_mutually_exclusive_group(required=True)
    which.add_argument("--episode", type=int, help="write one episode")
    which.add_argument(
        "--all", action="store_true", help="write every unwritten episode, in order"
    )
    p.add_argument(
        "--force", action="store_true", help="rewrite episodes that already exist"
    )
    p.add_argument(
        "--auto", action="store_true", help="never prompt (no provider switching)"
    )
    p.set_defaults(func=cmd_write)
    p = sub.add_parser("render", help="render written scripts to MP3 with ElevenLabs")
    p.add_argument("series")
    which = p.add_mutually_exclusive_group(required=True)
    which.add_argument("--episode", type=int, help="render one episode")
    which.add_argument(
        "--all", action="store_true", help="render every written episode"
    )
    p.add_argument(
        "--force", action="store_true", help="re-join and re-tag even if unchanged"
    )
    p.add_argument(
        "--yes", action="store_true", help="don't ask before spending credits"
    )
    p.set_defaults(func=cmd_render)
    p = sub.add_parser(
        "run", help="plan, write and render in one go; resumes where it stopped"
    )
    p.add_argument("source")
    p.add_argument(
        "--series", required=True, help="name for this series, e.g. topology"
    )
    part = p.add_mutually_exclusive_group()
    part.add_argument("--range", help="only plan these pages/lines, e.g. 120-185")
    part.add_argument(
        "--chapter",
        type=int,
        metavar="N",
        help="only plan the Nth top-level bookmark of a PDF (outline numbers them)",
    )
    p.add_argument(
        "--continues",
        metavar="SERIES",
        help="open by recapping the last episode of this series, e.g. ch3",
    )
    p.add_argument(
        "--one-book",
        action="store_true",
        help="plan a PDF that looks like several books in one file as one book",
    )
    p.add_argument(
        "--auto",
        action="store_true",
        help="no review stops and no prompts (spending still needs --yes)",
    )
    p.add_argument(
        "--yes", action="store_true", help="don't ask before spending credits"
    )
    p.set_defaults(func=cmd_run)
    args = parser.parse_args(argv)
    try:
        args.func(args)
    except (
        OSError, ValueError,  # OSError: also a Dropbox-locked file, a full disk
        ConfigError, StyleGuideError, ProviderError, PlanError, WriteError, render.RenderError,
    ) as e:  # fmt: skip
        print(f"error: {_worded(e)}", file=sys.stderr)
        return 1
    return 0
