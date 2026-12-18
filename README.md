# lecture-forge

Turn textbook chapters into Feynman-style, chalkboard-free audio lectures you can listen to while driving.

PDF / Markdown / text → episode plan → script (written, then critiqued) → ElevenLabs MP3 in your Dropbox.

**Status:** Milestones 1–6 done: config, source loading, PDF slicing, style-guide loader, the `outline`, `split`, `plan`, `write`, `render` and `run` commands, and swappable LLM providers (Claude Code on your subscription, Claude API, OpenAI) with retry and provider switching. Verified end to end on a real 54-page chapter (8 episodes planned and written, rendered to Dropbox). See [docs/REQUIREMENTS.md](docs/REQUIREMENTS.md).

## Usage

Available now:

```bash
uv tool install --editable .              # once: puts `lecture-forge` and its short alias `lforge` on your PATH
lecture-forge outline book.pdf                  # length + bookmarks/headings of a PDF/md/txt source
lecture-forge outline scan.pdf --find-chapters  # a PDF without bookmarks: the LLM finds the chapters (2-3 calls)
lecture-forge split merged.pdf                  # one PDF per book, when a file holds several
lecture-forge plan book.pdf --series topology   # proposes series/topology/plan.yaml; review and edit it
lecture-forge plan book.pdf --series ch3 --range 120-185   # plan one chapter of a full book
lecture-forge run book.pdf --series ch3 --chapter 3   # range from the PDF's bookmarks (see outline)
lecture-forge write topology --all              # script pass + critique per episode, in order
lecture-forge write topology --episode 3 --force   # rewrite one episode
lecture-forge render topology --all             # MP3s to D:\Dropbox\Lectures\<series title> (asks first)
lecture-forge run chapter3.pdf --series topo3   # plan, stop for review; run it again to write and render
lecture-forge run chapter3.pdf --series topo3 --auto --yes   # everything, no stops, spending included
lecture-forge run book.pdf --series ch4 --range 186-240 --continues ch3   # opens by recapping ch3
```

`lforge` is the same command under a shorter name: `lforge outline book.pdf`. Help and usage errors show the name you typed. If you installed before the alias existed, run `uv tool install --editable . --force` once to get it.

The planner reads the content itself and breaks at clean concept boundaries, one central idea and at most 30 minutes per episode. Each episode records why it ends where it does.

Scanned books work like typed ones: the LLM reads the page images. A scan usually has no bookmarks, so ask for its chapters once with `outline --find-chapters`. The LLM reads the contents pages, each chapter's start is checked on the page itself, and the result is saved beside the PDF as `<name>.chapters.yaml`, which you can edit. After that `outline` lists the chapters and `--chapter N` works. A start that can't be confirmed is reported for you to fill in.

A PDF that looks like several books merged into one file is reported by `outline`, and `plan` and `run` stop before spending anything. `lecture-forge split book.pdf` writes one PDF per book next to the original, each with its own bookmarks, and leaves the original as it is. If the guessed boundary is wrong or missing, give the pages of each part: `lecture-forge split book.pdf --range 1-520 521-1032`. Or plan pages inside one of the books with `--range`, or pass `--one-book` if it is one book after all.

`write` drafts each episode under your style guide, critiques and revises it against the source, and saves `series/<slug>/episodes/NN/script.txt` (spoken text only) plus the production notes, puzzle answer and summary that the next episode builds on. Read the scripts before rendering.

A book done one chapter per series doesn't have to open each chapter cold. `--continues ch3` on `plan` or `run` writes `continues: ch3` into the new plan, and the first episode then recaps the last episode of series `ch3` and answers its closing puzzle. That episode has to be written first. You can also add the line to a `plan.yaml` by hand.

`render` shows the estimated credits (measured from your earlier renders of that model; characters until the first render) and what's left on your ElevenLabs plan, and asks before spending (`--yes` to skip). It caches every paragraph's audio, so nothing is paid for twice and an edit pays only for the paragraphs it changes (a cached file that is no longer playable audio is named in the preview and replaced). New paragraphs are sent in as few requests as fit, then cut apart in the pauses between them. The paragraphs are joined in PCM and each episode is encoded to MP3 once, then written with tags (album = series, track = episode) into your Dropbox. Requires `ffmpeg`.

`run` chains the three steps. Each step skips finished work, so after a failure or Ctrl-C the same command picks up where it stopped. Without `--auto` it stops after a new plan so you can edit it. With `--auto` there are no review stops, but spending ElevenLabs credits still needs `--yes` (otherwise it writes the scripts and asks, or refuses with no terminal).

## Tests and spending

```bash
uv run pytest                      # unit + free integration tests: never spends ElevenLabs or API credits
LECTURE_FORGE_PAID_TESTS=1 uv run pytest -m paid   # ~70 ElevenLabs characters + a few cents of API usage
```

Run the paid tests only when the ElevenLabs or API client code changes. A guard in `tests/conftest.py` blocks any other test from using your real keys. CI has no keys at all. See "Testing and spending policy" in [docs/REQUIREMENTS.md](docs/REQUIREMENTS.md).

## Setup

Run commands from the project folder (the repo): `.env`, `series/` and the default style guide path are read relative to it, and so are relative paths you put in `.env`. The CLI uses the folder it runs in; the engine takes the project folder explicitly, so a GUI can run from anywhere. (Or skip the install and use `uv run lecture-forge ...`.)

1. `cp .env.example .env` and fill in `ELEVENLABS_API_KEY` and `ELEVENLABS_VOICE_ID`, plus an LLM key if you aren't using Claude Code.
2. Provide your style guide. Either copy it to `prompts/style-guide.md` (git-ignored) or set `STYLE_GUIDE_PATH` in `.env`. It must follow the Part 1 (script) / Part 2 (critique) / Part 3 (input template) structure.

## License

[GNU Affero General Public License v3.0](LICENSE) (`AGPL-3.0-only`). You may use, change and share lecture-forge, but if you run a changed copy for other people, including over a network as a hosted service, you must offer them its source under the same licence.

The licence covers this code only. It gives you no rights to the books you feed it.
