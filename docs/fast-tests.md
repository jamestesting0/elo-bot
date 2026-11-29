# Fast tests

A slow test is usually waiting, not working. Remove the wait and keep the work: the same code paths, the same
assertions, the same real dependencies at the boundary under test. A speedup that skips a code path the test
existed to cover is a deleted test, not an optimization.

Measured on an 8-core laptop when this guide was written (November 2026):

| Suite | Before | After |
| --- | --- | --- |
| Unit, serial (`python -m unittest discover tests`) | 52 s | 30 s |
| Unit, parallel (`python -m tests._parallel`) | — | 10 s |
| Integration (`python -m unittest discover -s tests/integration`) | 313 s | 208 s |

## Find where the time goes

```bash
python -m tests._parallel --durations 15                  # slowest modules
python -m unittest discover tests --durations 20          # slowest tests (Python 3.12+)
python -m cProfile -s tottime -m unittest test_module     # run with tests/ on PYTHONPATH
```

Compare a slow test's wall time with its CPU time. If wall time is much larger, the test is **waiting**: a timer, a
throttle, a subprocess, a database round trip. In a profile, waiting shows up as `select.kqueue.control` /
`select.poll` / `selectors.select`. Waiting is almost always fixable without weakening the test. If CPU time
dominates, the test is **working**; ask whether it repeats work, not whether it can skip it.

## Never wait in real time

The code under test keeps its timing logic; the test controls the clock.

- **Discord edit throttle.** `elo_bot/discord/message_edits.py` allows 4 edits per 1.1 s on one channel. A
  `MagicMock` message without an explicit `_channel_id` reports channel id 1 (`int(MagicMock())` is 1), so any test
  with a fifth edit used to sleep 1.1 s for real. Install `tests._edit_clock.FakeEditClock(self)` in `setUp`: waits advance a virtual clock, so
  the edit order and spacing are unchanged and `clock.waits` records each wait. The Final integration fixture
  installs it for every test. Throttle behavior itself is covered by `test_message_edits.py` and
  `test_stored_message_edit_throttling.py`.
- **Other delays.** Patch the module's `_now` / `_sleep` seams (or `asyncio.timeout` at its import site) with a
  fake clock, as `test_message_edits.py` and `test_exp_grants.py` do. When production code sleeps directly and has
  no seam, add one (a module-level `_sleep`) rather than shortening the real delay.
- **Waiting for something to happen.** Await the event, future or task under `asyncio.timeout(5)`; never sleep a
  fixed amount and hope (see `tests/AGENTS.md`).

## Pay fixed costs once

- **Databases.** Creating a MongoDB database's collections and indexes takes ~0.3 s and dropping it ~0.1 s.
  `FinalMongoCase` keeps one database per test class: the first test registers the indexes, every later test starts
  by emptying all collections, and a test that leaves different indexes or collections behind (a migration,
  profiling) has the database dropped so the next one rebuilds it. Per-test cost fell from ~540 ms to ~65 ms with
  the same isolation guarantee: each test sees empty collections and exactly the registered indexes. Use this
  pattern for new database fixtures; never create and drop a database per test.
- **Subprocesses.** Start one only when a fresh interpreter is the point of the test (import isolation, the
  contract snapshots). Start independent ones together and collect results afterwards: `test_contract_snapshots`
  launches both collectors in `setUpClass`; `test_cog_imports` keeps one fork per CPU running.
- **Immutable inputs.** Load large read-only fixtures (images, templates, fonts, models) once per module or class.
  Anything a test mutates stays per test.

## Do expensive work once per test, then assert a lot

Rendering a Final graphic costs ~0.1–0.2 s, almost all of it PNG/WebP encoding. A renderer test that needs several
properties of one image should render it once and check them all (with `subTest` for clarity) instead of rendering
per property. Don't mock the renderer in the renderer's own tests, and don't replace real rendering in an
end-to-end journey only to save time: the journey exists to run the real path.

## Keep tests order-independent

The parallel runner gives each worker a different, changing sequence of modules, so hidden dependencies between
modules surface as intermittent failures.

- **Capture framework callbacks at call time.** Building an interactions.py `Extension` rewrites the shared
  class-level command object: after any `BaseCommands(...)` exists, `BaseCommands.base_renew.callback` is a
  `functools.partial` bound to *that* instance. Use `cog.command.callback.func(cog, ...)` on a cog you built, or
  `getattr(callback, "func", callback)` with an unbound cog. Capturing `.callback` at import time only works when
  the module happens to be imported before any cog is built.
- **Restore what you change.** Use `enterContext`, `addCleanup` and `patch` so module globals, singletons and
  server-wide settings (failpoints, profiling) are restored even when the test fails.
- **Check a suspicious module alone:** `PYTHONPATH=tests python -m unittest test_module` from the repository root.

## The parallel runner

`python -m tests._parallel [-j N] [--durations N]` runs every `tests/test*.py` module in a pool of spawned
processes, one whole module per task, and reports the same pass/fail outcome as `python -m unittest discover
tests`. Output of passing tests is buffered; failures print with their captured output. A worker that crashes fails
the run instead of hanging it. CI uses it for the unit job.

The integration suite stays serial: its failpoints (`configureFailPoint`) apply to the whole MongoDB server and
would fail commands of tests running in other processes.

## Costs we keep on purpose

- `IsolatedAsyncioTestCase` runs every test in asyncio debug mode, which records a stack for each scheduled
  callback (a few percent of unit CPU). It also reports never-awaited coroutines and cross-thread loop calls, so it stays on.
- Real image encoding in renderer tests and end-to-end journeys (see above).
- One fresh interpreter per contract snapshot, the commands index check and each extension import check.

## Checklist for a new test

1. Under ~50 ms for a unit test. If it takes longer, run it with `--durations` and find out why.
2. No real sleeps, timeouts that are expected to expire, or throttles: fake the clock.
3. Fixed setup (database schema, subprocess, large fixture) happens once per class or module, not per test.
4. Passes alone and in any module order.
5. Still fails when the behavior it protects breaks. Check this after every speedup.
