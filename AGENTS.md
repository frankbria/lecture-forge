# lecture-forge: agent instructions

Turns textbook PDFs/Markdown into single-voice audio lectures: `plan` → `write` → `render` (ElevenLabs) → MP3s in Dropbox; `run` chains them. Spec: `docs/REQUIREMENTS.md`.

## Verify your change

```bash
uv run pytest -m "not integration" --cov --cov-fail-under=85
uv run ruff check .
uv run ruff format --check .
```

## Money and safety (hard rules)

- Never run `lecture-forge render` or `lecture-forge run` (or the same commands as `lforge`, its alias), and never set `LECTURE_FORGE_PAID_TESTS`, without the owner's explicit go-ahead: they spend ElevenLabs credits / API money.
- Never run pytest without `-m "not integration"` unless asked: integration tests call Claude Code on the owner's subscription.
- Never read or print `.env` (real keys). The app reads it with `dotenv_values`; never call `load_dotenv()`.
- Never modify `series/` (the owner's plans, scripts and paid audio cache) or the output folder (`LECTURE_FORGE_OUTPUT_DIR`, default `/mnt/d/Dropbox/Lectures`).
- Make code changes in a separate git worktree (e.g. `git worktree add ../lecture-forge-wt-<n> -b <branch> main`), never in the main checkout: the owner's `lecture-forge` command is an editable install that runs the main checkout's code, and may be rendering (spending credits) while you work.
- Never commit PDFs or other source books: this repo is public.
- New tests that touch a billed API use a fake key or the `paid` marker; `tests/conftest.py` blocks real keys otherwise.

## Layout

- `cli.py`: argparse commands (`outline`, `split`, `plan`, `write`, `render`, `run`). A front end only: it formats, prints and prompts. Decisions belong in the engine modules below, so a GUI can call them too (REQUIREMENTS, Goals).
- `config.py`: settings from `.env`, overridden by the environment
- `errors.py`: `advised`, which adds neutral advice to an error and names the remedy, so a front end can say it its own way (`cli.ADVICE`)
- `source.py`: PDF/text loading, outline, PDF slicing, whether a PDF seems to hold several books (`books`, `check_one_book`), splitting it (`split_parts`, `split_pdf`)
- `contents.py`: finds the chapters of a PDF without bookmarks (`find_chapters`: LLM calls), and saves them beside it (`save_chapters`; `source.py` reads them)
- `style_guide.py`: splits the owner's style guide into its parts
- `providers.py`: LLM providers (claude-code, anthropic, openai), the retry policy, and provider switching (`complete_switching`, with a `choose` callback)
- `plan.py`: episode planning and `plan.yaml` validation, series folders (`series_dir`), whether a plan may be written (`check_new_plan`), whether one series can continue another (`check_continues`), whether an existing plan can be reused (`reusable_plan`)
- `progress.py`: the `Progress` events `make_plan`, `write_episode` and `render_episode` report through `on_progress`, before each slow step, and the notes for the user (`tell`: an event, or the log when nobody listens)
- `write.py`: script and critique passes, episode continuity, which episodes to write (`episodes_to_write`), which later ones a write leaves on an old recap (`on_old_recap`), and which series continuing this one (`series_on_old_recap`)
- `render.py`: ElevenLabs TTS with timestamps, the paragraph cache (and the older piece cache it still reads), cutting requests into paragraphs in PCM (`_split`), the one-encode join and tags, the render cost and balance gate (`preflight`, `Preflight.check`)

## Conventions

- Minimal code; no speculative abstractions.
- Tests use real files and real ffmpeg with small fakes (`FakeTTS` in `tests/test_render.py`), never mocked SDK clients.
- `# fmt: skip` keeps compact multi-argument calls on one line.
- The engine never prints or prompts: it returns data, raises domain exceptions, or takes callbacks.
- Errors are domain exceptions (`PlanError`, `WriteError`, `RenderError`, `ProviderError`, `ConfigError`) that `cli.main` prints as `error: …`.
- Engine messages name no CLI flag or command (`tests/test_errors.py` scans for them). Where the remedy is a flag, raise the error through `errors.advised` and put the CLI's words in `cli.ADVICE`.

## Read before working

- `tasks/lessons.md`: process lessons from earlier work.
- `docs/code-review/`: accepted trade-offs; don't re-raise them.
