# Architecture

EloBot is one Python package, `elo_bot`, started by two byte-identical launchers (`main.py`, `beta.py`). The launcher filename selects the deployment (`main` → `elo_bot`, `beta` → `elo_beta`).

## Layers

```text
elo_bot.app          startup sequence, client, extension registry, root callbacks, error listeners, backups
   |
elo_bot.extensions   one interactions.py Extension per slash command (decorators, checks, thin handlers)
   |
elo_bot.features     domain logic per feature: queue, matches, results, base_store, hosting, bases, finals, ...
   |
elo_bot.db | elo_bot.discord | elo_bot.integrations
   |        Beanie models   Discord helpers   Helper API, HTTP, files
elo_bot.core         pure logic: Elo, parsing, raid weekend, links, finals vocabulary, match results
   |
elo_bot.config       env settings, Discord IDs, emojis, game tables, presentation constants
```

A layer imports only layers below it. `db`, `discord`, and `integrations` are peers and do not import each other. Extensions never import each other. Both rules are enforced by `lint-imports` (`pyproject.toml`). Type-checking-only imports are exempt; module-level imports are enforced by ruff (`PLC0415`), except deferred ML loaders in `elo_bot/features/bases/fingerprints` and `scripts/`.

## Startup

`main.py` → `elo_bot.app.bootstrap.run(__file__)`: derive `VERSION` and build the client (`elo_bot.app.client.create_client`, publishing `elo_bot.discord.runtime.bot`), then in `main()`: log in to CoC API, connect MongoDB, run `init_beanie` and create indexes, start backup tasks (main only), populate shared bot fields (`coc_client`, `file_locks`, `coc_client_lock`, `match_id_choices`, `builder_names`, `base_fingerprints`), load `EXTENSIONS` in order, register root callbacks (`elo_bot.app.root_callbacks`), and start the client. Startup order is behavior; change it deliberately.

## Database copies and restore limits

Main mirrors application collections to `elo_backup1` and `elo_backup2`. These are rolling copies, not immutable backups or atomic point-in-time snapshots: copying runs sequentially across live writes, skips MongoDB system collections and index definitions, and cannot supply a missing `server_state` singleton.

Never restore directly from a possibly interrupted mirror. Use a separately verified snapshot, rehearse recovery in an isolated database, and verify required indexes, `server_state`, and cross-collection integrity before switching over.

## Where new code goes

| Adding | Put it in |
|---|---|
| Slash command, subcommand, button, modal, or Task | Matching module in `elo_bot/extensions` (mixin for `/match`, `/base`, `/final`) |
| New top-level slash command | New module in `elo_bot/extensions` + entry in `elo_bot/app/extensions.py:EXTENSIONS` |
| Feature logic touching DB, Discord, or Helper | Feature package in `elo_bot/features` |
| Embed/component builders and custom IDs | Feature's `presentation.py`/`ui.py` (or the extension if private to it) |
| Named thresholds and tuning constants | Feature's `policy.py`, or `elo_bot/config/game.py` for game-wide tables |
| Beanie document or embedded model | `elo_bot/db`, registered with indexes in `elo_bot/app/bootstrap.py` |
| Pure I/O-free calculation | `elo_bot/core` |
| Discord-wide helper (checks, pagination, edits) | `elo_bot/discord` |
| Deployment ID, emoji, or env setting | `elo_bot/config` |

A feature never imports an extension; code shared across extensions belongs in `elo_bot/features`. Feature-specific domain invariants live in each feature package's `AGENTS.md`.

## Extensions as mixin packages

`MatchCommands`, `BaseCommands`, and `FinalCommands` are composed from mixins (`elo_bot/extensions/{match,base,final}/*.py`). `interactions.py` registers callbacks found via `inspect.getmembers` sorted by attribute name, so splitting into mixins preserves registration. Command groups live in the package's `groups.py` and are bound as class attributes on the composed class and each decorating mixin.

## Changing a handler

Effect order is observable (Discord responses, DB writes, Helper calls). When splitting a long handler:
- Extract contiguous statements only; if an extracted block contains `return`, return a sentinel/result the caller rechecks at the same point.
- Never move an `await` across another `await`, a lock boundary, a `try`/`finally`, or a `ctx` response.
- Preserve exception types and messages; pass locals explicitly.

## Tests and contracts

See [testing.md](testing.md) and [tests/AGENTS.md](../tests/AGENTS.md) for testing rules, patch-site helpers, and CI path filtering.
- `tests/test_contract_snapshots.py` pins the interaction surface and persistence contract in `tests/snapshots/`; update intended changes via `python -m tests._contract_snapshots --update`.
- `docs/commands.md` maps every command, component, modal, listener, and Task to code; regenerate via `python scripts/commands_index.py`.

## Known follow-ups

- Package-level dependency cycles remain between some feature packages (`base_store` ↔ `hosting`, `matches` ↔ `queue`); modules themselves are acyclic. Moving shared modules would enable an `acyclic_siblings` contract.
- The longest handlers (`challenge_send`, `_start_war`, `_publish_match_results_locked`, `_start_live`, `match_autowin`, `match_base_submit`) are candidates for extraction into feature services under [Changing a handler](#changing-a-handler).
