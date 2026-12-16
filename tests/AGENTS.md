# Tests (`tests/`)

Read [docs/testing.md](../docs/testing.md) for the testing charter (what earns a test, what not to test, the 5-Mock Rule, and suite selection). This file covers test-directory mechanics.

## Commands

- Focused unit run (default while developing): `python -m pytest tests/test_<domain>.py -q`
- Parallel unit suite (shared core/DB/app/config changes): `python -m pytest tests --ignore=tests/integration -n auto -q`
- Integration suite: `python -m pytest tests/integration -n 4 -q` with `FINAL_TEST_MONGO_URI` and `INTEGRATION_MONGO_URI` pointing at disposable local MongoDB replica sets (one per xdist worker because failpoints are server-wide; missing URI must fail, never skip).

## File map

| Pattern | Focus |
|---|---|
| `test_match_{queue,lifecycle,base,base_store,results,hosting}_commands.py`, `test_match_choose_bases.py`, `test_match_dashboard_tasks.py` | `/match` commands over `_match_commands_case.MatchCommandsCase` |
| `test_contract_snapshots.py`, `test_commands_index.py` | Command surface & persistence contract (`snapshots/`); `docs/commands.md` freshness |
| `test_match_*.py`, `test_queued_district_selection.py` | Match lifecycle, publication, and queue flows |
| `test_base_store_*.py`, `test_live_base_*.py`, `test_raid_*.py` | Stored-base reservation lifecycle and raid auto-store |
| `test_result_*.py`, `test_autowin_*.py`, `test_*_reset_*.py` | Result operations, retries, autowins, and resets |
| `test_self_*.py`, `test_helper_*.py` | Self-hosting and Helper API flows |
| `test_base_fingerprint_*.py`, `test_base_comparison*.py`, `*_inference.py` | Base finder and fingerprint inference |
| `test_base_commands.py`, `test_base_pagination.py`, `test_base_list_select_flow.py` | Base add/edit/view/pagination/selects/leaderboard |
| `test_player_commands.py`, `test_player_settings.py` | Profiles, history, hitrates, settings |
| `test_thread_commands.py`, `test_embed_commands.py`, `test_interaction_acknowledgement.py` | Thread cleanup, static/clan embeds, ack/defer contract |
| `_<topic>_fixture.py`, `_patch_sites.py`, `_contexts.py`, `_match_commands_case.py` | Shared fixtures & helpers (the only modules tests may import from) |
| `_visual.py`, `_visual_<feature>.py`, `test_visual_catalog.py` | Offline visual review screens ([docs/bot-ui.md](../docs/bot-ui.md#visual-scenarios)) |

## Suite mechanics

- Subclass `unittest.IsolatedAsyncioTestCase` for async tests. Keep test modules flat in `tests/` (a subfolder name can shadow stdlib modules like `platform`).
- Patch symbols at their **import site** (`elo_bot.<pkg>.<mod>.<symbol>`), not where defined. When mixins share a binding, use `_patch_sites.patch_sites` or `patch_family`.
- Share helpers only via `_*.py` fixture modules — never import from another `test_*.py` or instantiate another `TestCase` as a fixture.
- Invoke registered `interactions.py` callbacks through their current binding: `callback.func(cog, ctx, ...)`.
- Bound every async wait (`asyncio.timeout(5)` / `anyio.fail_after(5)`); never use fixed sleeps. Use fake clocks for throttles/polling and pin the raid-weekend clock when behavior depends on it.
- Unit tests must stay offline (no real DB, Discord API, downloads, or `.env`). Write temp files only to `tempfile` directories (`tests/_artifacts/` is ignored).
- Contract snapshots are the only deliberate snapshot exception; update intended surface/schema changes with `python -m tests._contract_snapshots --update`.
