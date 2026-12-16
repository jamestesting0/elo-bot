# Tests

## Overview

- Read [docs/testing.md](../docs/testing.md) before adding or modifying tests.
- Focused command while developing: `python -m pytest tests/test_<domain>.py -q` (offline, fast).
- Full parallel unit command (only when shared core/DB/config changes): `python -m pytest tests --ignore=tests/integration -n auto -q`.
- Integration command: `python -m pytest tests/integration -n 4 -q` against disposable MongoDB replica sets with
  `FINAL_TEST_MONGO_URI` and `INTEGRATION_MONGO_URI` set. CI's `integration` job starts them with Docker only when
  integration-relevant code changes; a missing URI must fail, never skip.
- Async cases subclass `unittest.IsolatedAsyncioTestCase`.
- Unit tests test pure logic or thin boundaries with minimal mocks; `tests/integration/` owns real MongoDB/Beanie behavior.

## Where to look

| File | Coverage focus |
| --- | --- |
| `test_match_{queue,lifecycle,base,base_store,results,hosting}_commands.py`, `test_match_choose_bases.py`, `test_match_dashboard_tasks.py` | `/match` commands, one module per `MatchCommands` mixin over `_match_commands_case.MatchCommandsCase` |
| `test_contract_snapshots.py`, `test_commands_index.py` | Command surface and persistence contract vs `snapshots/`; `docs/commands.md` is current |
| `test_match_*.py`, `test_queued_district_selection.py` | Focused match lifecycle, publication and queue flows |
| `test_base_store_*.py`, `test_live_base_*.py`, `test_raid_*.py` | Stored-base reservation lifecycle and raid auto-store |
| `test_result_*.py`, `test_autowin_*.py`, `test_*_reset_*.py` | Result operations, retries, autowins and resets |
| `test_self_*.py`, `test_helper_*.py` | Self-hosting and Helper API flows |
| `test_base_fingerprint_*.py`, `test_base_comparison*.py`, `*_inference.py` | Base finder and fingerprint inference |
| `_<topic>_fixture.py`, `_result_retry_store.py`, `_match_commands_case.py`, `_patch_sites.py` | Shared fixtures and helpers; the only modules tests may import from |
| `_visual.py`, `_visual_<feature>.py`, `test_visual_catalog.py` | Visual review screens (docs/bot-ui.md, "Visual scenarios"); rendered offline on pull requests |
| `test_base_commands.py` | Base add/info/remove/renew, metadata, quality, builder, leaderboard |
| `test_player_commands.py` | Registration, profiles, match history, stats, hit rates, selectors |
| `test_thread_commands.py` | Thread deletion and match/base-store cleanup |
| `test_embed_commands.py` | Clan availability embed rendering |
| `test_autocomplete_error_handler.py` | Interaction availability and fallback HTTP errors |
| `elo_bot/extensions/` | Several extensions remain untested; add focused coverage when changing them |

## Test conventions

- **5-Mock Rule:** Keep unit tests small and mock-light. If a test needs more than ~5 mocks/patches — or needs to
  fake Beanie internals (`_document_settings`, `get_pymongo_collection`, `ExpressionField`, `_link_fields`) —
  extract the pure logic function and test it with zero mocks, or put the test in `tests/integration/` against real
  MongoDB.
- **No one-file-per-ticket sprawl:** Add new regression cases to the matching existing domain test file; do not
  create a new `tests/test_<issue>.py` unless introducing a new top-level feature package.
- **No unit-vs-integration duplication:** Do not add a heavily mocked unit test for a persistence flow already
  covered in `tests/integration/`.
- Build minimal doubles with `MagicMock` / `AsyncMock`; patch symbols at their import site
  (`elo_bot.<package>.<module>.<symbol>`). When mixins share a binding, use `_patch_sites.patch_sites` or
  `patch_family`.
- Test modules are flat in `tests/`: discovery imports them as top-level modules, so a feature subfolder name could
  shadow a library module (for example `platform`).
- Keep external database and network calls mocked in unit tests; unit tests must run offline.
- Share helpers only through underscore fixture modules. Never import from another `test_*.py` module or construct
  another TestCase as a fixture; fixtures register patches and cleanups on the calling test.
- Invoke registered callbacks through their current binding (`callback.func(cog, ctx, ...)`).
- Bound every wait on an event, future or task (`asyncio.timeout(5)` / `anyio.fail_after(5)`); never use fixed
  sleeps. Fake clocks for throttles and polling delays.
- Pin the raid-weekend clock when behavior depends on it; the suite must pass whether or not a raid weekend is
  in progress.
- Merge input-only variants into one `subTest` table instead of near-duplicate tests.
- Stub full-resolution PIL PNG rendering in database/state-machine integration tests that do not check image bytes.
- Run only the focused `pytest` file(s) affected by your change while working; reserve parallel full-suite runs for
  shared core/DB/config edits.

## Anti-patterns

- Do not write tests for copy/wording/docs/static-asset edits (`assets/embeds/*.md`, `docs/*.md`, labels, emojis).
- Do not pin prose, Discord copy, emoji strings, pixel RGB coordinates, `ImageChops` bounding boxes, source text
  (`inspect.getsource`), package layout, `__all__` order, or Pydantic/library defaults. Use offline visual review
  (`tests/_visual_*.py`) for visual changes. The contract snapshots are the deliberate exception: regenerate them
  with `python -m tests._contract_snapshots --update`.
- Do not write mock-echo tests that only verify configured mock return values passed through or assert internal call
  order (`assert_has_calls`) / private `._attr` state.
- Do not call `assertNoLogs()` on the root logger (unrelated `asyncio` slow-callback warnings flake CI); always scope
  log assertions to a specific module logger.
- Do not contact a real database, Discord API, filesystem download, or network endpoint from unit tests.
- Do not patch the defining module when the code under test imported the symbol elsewhere.
- Do not depend on test order, module-level caches, wall-clock timing, global state, or credentials from `.env`.
- Do not write into the repository from tests; use `tempfile` directories (`tests/_artifacts/` is ignored).
