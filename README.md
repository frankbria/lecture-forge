# lecture-forge

> Turn textbook chapters into Feynman-style, chalkboard-free audio lectures you can listen to while driving.

For people working through dense textbooks who'd rather listen than read. Give it a PDF, Markdown or text
source. An LLM plans a series of episodes at clean concept boundaries and writes each script under your
own style guide, then critiques and revises it against the source. ElevenLabs reads it aloud, and you get
tagged MP3s, one per episode.

PDF / Markdown / text → episode plan → script (written, then critiqued) → ElevenLabs MP3s in your output folder.

**Status:** the `outline`, `split`, `plan`, `write`, `render` and `run` commands all work, with swappable LLM
providers, retries and provider switching. It has been run end to end on a real 54-page chapter (8 episodes
planned, written and rendered). See [docs/REQUIREMENTS.md](docs/REQUIREMENTS.md).

## A free first look

`outline` reads a source locally. It needs no keys and calls no LLM:

```text
$ lecture-forge outline topology-notes.pdf
topology-notes.pdf: 15 pages
1. Sets and Functions  [1]
  Definitions  [2]
2. Metric Spaces  [5]
  Definitions  [6]
3. Topological Spaces  [10]
  Definitions  [11]
```

(A real run on a small bookmarked sample PDF. The numbers in brackets are page numbers.)

## What costs money

| Step | Calls | Cost |
|---|---|---|
| `outline`, `split` | Nothing external | Free |
| `outline --find-chapters` | The LLM, typically 2–3 calls (retries can add more) | As for `plan` |
| `plan`, `write` | The LLM | **claude-code** (the default) runs `claude -p` on your Claude subscription. It removes `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN` from that process's environment, so it isn't billed to an API account. **anthropic** and **openai** are billed per use to your API key. The anthropic provider asks the API to re-run a refused request on a fallback model, which is billed too. |
| `render` | ElevenLabs text-to-speech | **Spends ElevenLabs credits.** It shows an estimate and your remaining balance and asks first. `--yes` skips the question. Without a terminal and without `--yes`, it refuses. |
| `run` | All of the above | `plan` and `write`, then `render`, with the same question before spending. `--auto` skips only the plan-review stop. For unattended spending (no terminal), pass `--yes` too. |

Failed LLM calls are retried with backoff. Once retries run out in an interactive terminal, it offers to switch
to another provider that's ready on this machine. Switching from claude-code to anthropic or openai moves you
onto metered billing, and it happens only if you type the provider's name.

## Requirements

- Python 3.12+ and [uv](https://docs.astral.sh/uv/).
- One LLM provider:
  - **claude-code** (default): the [`claude`](https://docs.claude.com/en/docs/claude-code) CLI on your PATH,
    signed in to a subscription.
  - **anthropic**: `ANTHROPIC_API_KEY`.
  - **openai**: `OPENAI_API_KEY`.
- For `render` and `run`: an ElevenLabs API key and voice id, and `ffmpeg` on your PATH.

## Setup

Run commands from the project folder (the repo). `.env`, `series/` and the default style guide path are read
relative to the folder you run in, and so are relative paths you put in `.env`.

```bash
git clone https://github.com/frankbria/lecture-forge.git
cd lecture-forge
uv tool install --editable .     # puts `lecture-forge` and its short alias `lforge` on your PATH
cp -n .env.example .env          # then fill it in
```

(Or skip the install and use `uv run lecture-forge ...`. If you installed before the `lforge` alias existed,
run `uv tool install --editable . --force` once.)

1. In `.env`, set `ELEVENLABS_API_KEY` and `ELEVENLABS_VOICE_ID`, plus an LLM key if you aren't using
   Claude Code.
2. **Set `LECTURE_FORGE_OUTPUT_DIR` to your own folder.** The default is the author's own folder (see the
   table below). If the folder's parent doesn't exist, `render` stops with an error at the cost preview,
   before spending anything.
3. Provide your style guide: copy it to `prompts/style-guide.md` (git-ignored) or set `STYLE_GUIDE_PATH`.
   It must follow the Part 1 (script) / Part 2 (critique) / Part 3 (input template) structure.

| Variable | Default | |
|---|---|---|
| `ELEVENLABS_API_KEY` | | Required by `render` and `run` |
| `ELEVENLABS_VOICE_ID` | | Required by `render` and `run` |
| `ELEVENLABS_MODEL_ID` | `eleven_v3` | |
| `ELEVENLABS_OUTPUT_FORMAT` | `mp3_44100_128` | An `mp3_*` or `pcm_*` format your plan allows |
| `STYLE_GUIDE_PATH` | `prompts/style-guide.md` | |
| `LECTURE_FORGE_OUTPUT_DIR` | `/mnt/d/Dropbox/Lectures` | Where MP3s go: `<dir>/<series title>/` |
| `LECTURE_FORGE_PROVIDER` | `claude-code` | `claude-code`, `anthropic` or `openai` |
| `LECTURE_FORGE_LLM_MODEL` | provider default | anthropic: `claude-opus-5-5`; openai: `gpt-6.1-sol`; claude-code: the CLI's own default |
| `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` | | For those providers |

Real environment variables override `.env`.

## Usage

```bash
lecture-forge outline book.pdf                  # length + bookmarks/headings of a PDF/md/txt source
lecture-forge outline scan.pdf --find-chapters  # a PDF without bookmarks: the LLM finds the chapters (typically 2-3 calls)
lecture-forge split merged.pdf                  # one PDF per book, when a file holds several
lecture-forge plan book.pdf --series topology   # proposes series/topology/plan.yaml; review and edit it
lecture-forge plan book.pdf --series ch3 --range 120-185   # plan one chapter of a full book
lecture-forge run book.pdf --series ch3 --chapter 3   # range from the PDF's bookmarks (see outline)
lecture-forge write topology --all              # script pass + critique per episode, in order
lecture-forge write topology --episode 3 --force   # rewrite one episode
lecture-forge render topology --all             # MP3s to $LECTURE_FORGE_OUTPUT_DIR/<series title> (asks first)
lecture-forge run chapter3.pdf --series topo3   # plan, stop for review; run it again to write and render
lecture-forge run chapter3.pdf --series topo3 --auto --yes   # everything, no stops, spending included
lecture-forge run book.pdf --series ch4 --range 186-240 --continues ch3   # opens by recapping ch3
```

`lforge` is the same command under a shorter name. Help and usage errors show the name you typed.

**Planning.** The planner reads the content itself and breaks at clean concept boundaries, with one central
idea and at most 30 minutes per episode. Each episode records why it ends where it does.

**Scanned books** work like typed ones: the LLM reads the page images. A scan usually has no bookmarks, so
ask for its chapters once with `outline --find-chapters`. The LLM reads the contents pages, and each
chapter's start is checked on the page itself. The result is saved beside the PDF as `<name>.chapters.yaml`,
which you can edit. After that, `outline` lists the chapters and `--chapter N` works. A start that can't be
confirmed is reported for you to fill in.

**Several books in one file.** A PDF that looks like several books merged together is reported by `outline`,
and `plan` and `run` stop before spending anything. `lecture-forge split book.pdf` writes one PDF per book
next to the original, each with its own bookmarks, and leaves the original as it is. If the guessed boundary
is wrong or missing, give the pages of each part: `lecture-forge split book.pdf --range 1-520 521-1032`. Or
plan pages inside one of the books with `--range`, or pass `--one-book` if it's one book after all.

**Writing.** `write` drafts each episode under your style guide, critiques and revises it against the source,
and saves `series/<slug>/episodes/NN/script.txt` (spoken text only). Alongside it go the production notes, the
puzzle answer and the summary that the next episode builds on. Read the scripts before rendering.

**Continuing a series.** A book done one chapter per series doesn't have to open each chapter cold.
`--continues ch3` on `plan` or `run` writes `continues: ch3` into the new plan. The first episode then recaps
the last episode of series `ch3` and answers its closing puzzle, so that episode has to be written first. You
can also add the line to a `plan.yaml` by hand.

**Rendering.** `render` caches every paragraph's audio and reuses it when nothing that affects that
paragraph has changed. These are re-rendered and paid for again:
- a paragraph you edit;
- with models that speak each paragraph in continuity with the ones before it (all but those in
  `render.NO_STITCHING`, which holds the default `eleven_v3`), every paragraph after an edited one;
- every paragraph, if you change the voice, the model or the output format;
- a cached file that's no longer playable audio, which is named in the preview and replaced.

Each response from ElevenLabs is saved before it is cut, so a render that stops partway doesn't pay for it
twice. If one can't be cut, the error names the file it is kept in; delete that file to pay for it again.

New paragraphs are sent in as few requests as fit, then cut apart in the pauses between them. The
paragraphs are joined in PCM, and each episode is encoded to MP3 once and tagged (album = series,
track = episode). The credit estimate is measured from your earlier renders of that model, and counted in
characters until the first render.

**Resuming.** `run` chains the three steps. Each step skips finished work, so after a failure or Ctrl-C the
same command picks up where it stopped. Without `--auto` it stops after a new plan so you can edit it. With
`--auto` it goes straight on, and still asks before rendering unless you pass `--yes`.

## Contributing

Issues and pull requests are welcome. Tests and lint (CI runs the same):

```bash
uv run pytest -m "not integration"   # never spends ElevenLabs or API credits, and doesn't call Claude Code
uv run ruff check .
uv run ruff format --check .
```

Plain `uv run pytest` also runs the integration tests, which call Claude Code on your subscription. The paid
tests use about 70 ElevenLabs characters and a few cents of API usage. Run them only when the ElevenLabs or
API client code changes: `LECTURE_FORGE_PAID_TESTS=1 uv run pytest -m paid`. A guard in `tests/conftest.py`
blocks any other test from using your real keys, and CI has no keys. See "Testing and spending policy" in
[docs/REQUIREMENTS.md](docs/REQUIREMENTS.md).

## License

[GNU Affero General Public License v3.0](LICENSE) (`AGPL-3.0-only`). You may use, change and share
lecture-forge, but if you run a changed copy for other people, including over a network as a hosted service,
you must offer them its source under the same licence.

The licence covers this code only. It gives you no rights to the books you feed it.
