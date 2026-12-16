# Elo Bot

Discord bot for Clan Capital Elo matchmaking (`interactions.py`, `coc.py`, MongoDB/Beanie, Python 3.12).
`main.py` and `beta.py` are byte-identical launchers (`cmp` runs in CI); `VERSION` follows the filename (`elo_bot` vs `elo_beta`). Startup changes belong in `elo_bot/app/`.

## Where to read first

Read only the guide(s) relevant to your task:

| Changing | Read |
|---|---|
| Layers, startup, where new code goes, handler extraction | [docs/architecture.md](docs/architecture.md) |
| Anything users see (messages, embeds, V2 cards, controls, DMs, threads) | [docs/bot-ui.md](docs/bot-ui.md) and [docs/copy-style.md](docs/copy-style.md) |
| Writing or running tests | [docs/testing.md](docs/testing.md) and [tests/AGENTS.md](tests/AGENTS.md) |
| Command, callback, modal, listener, or task → file map | [docs/commands.md](docs/commands.md) (generated) |
| Mongo/Beanie models, indexes, migrations | [elo_bot/db/AGENTS.md](elo_bot/db/AGENTS.md) |
| Slash command extensions & mixins | [elo_bot/extensions/AGENTS.md](elo_bot/extensions/AGENTS.md) |
| Stored-base reservations & raid auto-store | [elo_bot/features/base_store/AGENTS.md](elo_bot/features/base_store/AGENTS.md) |
| Base catalog, `/base` views, review, Base Elo, base finder | [elo_bot/features/bases/AGENTS.md](elo_bot/features/bases/AGENTS.md), [docs/base-elo.md](docs/base-elo.md), [docs/base-fingerprints.md](docs/base-fingerprints.md) |
| Elo Final (bracket, scouting, predictions, betting, recovery) | [elo_bot/features/finals/AGENTS.md](elo_bot/features/finals/AGENTS.md) |
| Match announcements, queue, Helper base rotation, base assignment | [elo_bot/features/matches/AGENTS.md](elo_bot/features/matches/AGENTS.md) |
| Live/war/sequential hosting, clan locks, chat reset, thread cleanup | [elo_bot/features/hosting/AGENTS.md](elo_bot/features/hosting/AGENTS.md) |
| Result recording & `/data edit match` | [elo_bot/features/results/AGENTS.md](elo_bot/features/results/AGENTS.md) |
| Wallets, betting panels, shop/inventory, queued items, match stakes | [elo_bot/features/tokens/AGENTS.md](elo_bot/features/tokens/AGENTS.md) |
| Player profiles & `/player settings` | [elo_bot/features/players/AGENTS.md](elo_bot/features/players/AGENTS.md) |
| Static embeds, sticky posts, season calendar & `/season reset` | [elo_bot/features/embeds/AGENTS.md](elo_bot/features/embeds/AGENTS.md) |
| Production DB index / record repair runbooks | [docs/database-maintenance.md](docs/database-maintenance.md) |
| Helper Partner API | [partner-api.md](https://github.com/tanishq-aggarwal/helper-bot/blob/main/docs/partner-api.md) ([source](https://github.com/tanishq-aggarwal/helper-bot)) |

## Global invariants

- **User-visible state must match persisted state:** Await and verify required DB writes and Helper outcomes before announcing success or enabling success controls. Show pending state (`LOADING_EMOJI`) while running. On failure, say what completed and what remains. Never undo committed storage just because a Discord send/edit/pin failed; roll back only state owned by the failed attempt.
- **Layering & imports:** Enforce `app > extensions > features > (db | discord | integrations) > core > config` and zero cross-extension imports (`lint-imports`). Keep imports at module level (`ruff PLC0415`; only `features/bases/fingerprints` ML loaders and `scripts/` defer imports). Do not add re-export facades or shims when moving code — update importers.
- **Runtime inputs & secrets:** `.env` supplies `BOT_MAIN_TOKEN`, `BOT_BETA_TOKEN`, `COC_API_EMAIL`, `COC_API_PASSWORD`, and `MONGO_DB_URL` (`BETA_SYNC_FROM_MAIN = False`). Never commit `.env`, `data/`, `temp/`, or `assets/clan_capital_buildings/`. Coordinate `data/` JSON writes with `bot.file_locks`; clean `temp/` on failure paths too. Centralize Discord IDs in `elo_bot/config/ids.py`.
- **Static assets are runtime inputs:** `assets/embeds/*.md`, `assets/tips/*.json`, and `assets/images/` (served via `ASSETS_URL` in `elo_bot/config/presentation.py`) are rendered directly to users.
- **Errors & tooling:** Never silently swallow new broad exceptions. Basedpyright was explicitly rejected for this repo — do not run, configure, or chase it.
- **Keep docs scoped:** Do not append feature or PR behavior notes to `AGENTS.md`, `docs/bot-ui.md`, `docs/copy-style.md`, or `docs/architecture.md`. Put domain invariants in the owning package's `AGENTS.md`.

## Verification & commands

Follow [docs/testing.md](docs/testing.md) before writing or running tests: scope runs to the changed domain, never test docs/copy/labels/emojis/static text assets, review contract snapshot diffs like a schema migration, and preserve unrelated dirty/untracked files.

```bash
python -m pytest tests/test_<domain>.py -q                  # focused tests while developing
python -m pytest tests --ignore=tests/integration -n auto   # full unit suite (only for shared core/DB/app/config edits)
ruff check .
lint-imports
cmp main.py beta.py
python scripts/commands_index.py --check                    # regenerate without --check when commands/callbacks change
python -m tests._contract_snapshots --update                # only after an intended command-surface or schema change
```
