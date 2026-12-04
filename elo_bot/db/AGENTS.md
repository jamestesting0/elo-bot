# `elo_bot.db`

Beanie documents, embedded Pydantic models and index lists. Field names, `Settings.name` and index definitions are
persisted API: `tests/snapshots/persistence_contract.json` pins them, and changing one needs a migration plan.

- Register every document and its index list in `elo_bot/app/bootstrap.py` (`init_beanie`); there is one bootstrap for
  main and beta.
- Documents generally use `use_state_management = True`; keep it when adding mutable state models.
- Use `Field(default_factory=...)` for mutable defaults. Keep constrained three-slot fields
  (`conlist(..., min_length=3, max_length=3)`) shape-compatible.
- `ServerState` is a singleton at `_id == "server"`; use its class helpers for atomic updates and fail loudly if
  migration state is absent.
- `OverrideCode` expiry and uniqueness come from `OVERRIDE_CODE_INDEXES`.
- `FinalResultDraft` expires through `final_result_draft_expiry`; application callbacks also check expiry.
  It is registered in bootstrap and `FINAL_DOCUMENT_MODELS`, whose indexes `register_final_indexes` creates.
- `MatchEditDraft` (`/data edit match`) expires through `match_edit_draft_expiry`; callbacks also check expiry.
- This package imports only `elo_bot.core` and `elo_bot.config`. Types embedded in documents live here
  (`fingerprint_types.py`), not in a feature package.
- No import-time network or database calls; never bypass a model with an ad-hoc collection name or unindexed query.

Base-submission review delivery uses optional `resolution_delivery` milestones on the pending row.
New decisions record them before Discord writes. Older terminal rows without milestones are not
automatically resent; old unresolved acceptance claims start tracking on completion. The change is
additive and requires no backfill. Keep the original outcome separate from the notice and edit receipts.
`retry_until` ends background delivery retries 24 hours after the decision; the decision itself is kept.
