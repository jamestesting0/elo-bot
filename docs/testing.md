# Testing guide

Tests exist to catch real regressions in business logic, durable state, authorization, and external-service failure handling — not to mirror implementation or lock down Discord copy.

## What earns a test

Write a test only when a change touches one of these boundaries:

1. **Pure domain logic & math:** Elo/rating formulas, date/season calendars, timestamp parsing, bracket seeding and advancement, token/bet math, cooldowns, input validation. Keep these fast (milliseconds) with zero mocks.
2. **Durable state, atomicity, and concurrency:** MongoDB writes, transactions, rollbacks, restart recovery, idempotency, unique indexes, and races. Put these in `tests/integration/` against a real disposable replica set — **never** by mocking Beanie internals.
3. **Authorization and safety boundaries:** Role checks, ownership checks, beta/production isolation, and secret redaction.
4. **External failure handling:** Helper API timeouts/errors or Discord 404/403 failures leaving durable state consistent and recoverable.
5. **High-impact regression fixes:** Only for behavioral, data, or permission bugs — added as a concise test case inside the matching existing domain test file.

## What NOT to test

Do **not** write or keep tests that check:

- **Prose, copy, emojis, markdown, labels, or static text assets** (`assets/embeds/*.md`, `assets/tips/*`, `docs/*`, embed wording, button labels/ordering). Verify text edits by inspecting the diff or offline visual review (`tests/_visual_*.py`).
- **Pixel coordinates or PNG image diffs** (`getpixel`, `ImageChops.difference`, hardcoded bounding boxes). Keep at most one fast smoke test that verifies a renderer produces valid PNG bytes without crashing on normal, long, and CJK inputs; visual review catches layout issues.
- **Trivial library/language behavior:** constants, defaults, enum values, getters, or Pydantic `.model_dump()` serialization with no custom logic.
- **Implementation coupling:** internal call order (`assert_has_calls`), private `._attr` state, or root-logger `assertNoLogs()` (which flakes on unrelated `asyncio` slow-callback warnings — always scope log assertions to a specific module logger).
- **Fake-Beanie ODM mocks:** Do not patch `_document_settings`, `get_pymongo_collection`, `ExpressionField`, or `_link_fields` to simulate MongoDB in a unit test, and never duplicate a flow that `tests/integration/` already tests against real MongoDB.
- **The 5-Mock Rule:** If a unit test needs more than ~5 mocks/patches, stop. Either extract the pure decision function and test it with zero mocks, or write a focused test in `tests/integration/` against real MongoDB.

## File and suite discipline

- **No one-file-per-ticket sprawl:** Add new test cases to the matching existing domain test file. Do not create a new `tests/test_<ticket>.py` file unless you introduced a new top-level feature package.
- **Merge input variants** into a single `subTest` table instead of duplicating test methods.
- **Keep integration tests fast:** Stub full-resolution PIL PNG rendering in database/state-machine integration tests that do not inspect image output.
- **Keep tests order-independent:** Never rely on module-level caches, wall-clock time, or state left behind by earlier tests.

## Running tests efficiently

- **During development:** Run only the affected test file(s):
  ```bash
  python -m pytest tests/test_<domain>.py -q
  ```
- **When editing shared core, DB models, app startup, config, or dependencies:** Run the parallel unit suite:
  ```bash
  python -m pytest tests --ignore=tests/integration -n auto -q
  ```
- **Docs or static embed copy edits (`assets/embeds/*.md`, `docs/*.md`):** No new test is needed; run only the targeted check if applicable (e.g. `python -m pytest tests/test_embed_commands.py -q` or `python scripts/commands_index.py --check`).
- **CI (`.github/workflows/python-tests.yml`):** Automatically skips `fonts-noto-cjk`, the full unit suite, and MongoDB integration shards on docs/assets-only changes, and skips MongoDB integration shards when only unit tests or docs changed.
