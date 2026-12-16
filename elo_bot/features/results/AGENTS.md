# Results & Match Edits (`elo_bot/features/results`)

Owns match result recording, retries, autowin, manual results, Helper credits, and `/data edit match`.

## Result display invariants

- Show scores, totals, and outcome directly without redundant `Official result` or `Revision` wrapper fields.
- A correction or forfeit reason appears **once**, as `**Reason:** …` in the description of the match's ended embeds (thread and Final channel). Omit it from result posts, profiles, and refund notes.
- Player match history must not show duplicate correction entries.
- Submitting a Final result also marks the thread's match embed **Match Ended** if stored scores had not already done so.

## `/data edit match` (`edits.py`, `edit_ui.py`)

- Opens a private **Edit Ranked Match · 123** (or **Edit Challenge Match**) card backed by a 15-minute TTL `match_edit_drafts` record.
- Player names show win/loss emoji and Elo change, followed by Scores and Total.
- `"✏️ Edit a score"` (one option per player × district) and `"⚙️ Edit the match details"` (each player's Elo Change, Match Time, Match Type) open prefilled single-value modals with zero DB reads on open.
- **Changes** lists `old → new` plus each player's projected post-save Elo. Totals and winner derive from scores; Elo changes are always manual.
- Controls: unedited → `✔ Save` (disabled), `✖ Delete` (`confirm_prompt`), `📄 Export` (saved match JSON); edited → `Save`, `Discard`.
- **Save invariants:** Moves each player's Elo by the delta in their Elo change; rejects saves if the match changed since the card opened or if the winner changed on a match that paid tokens by winner (direct to `/match resubmit`). Edits never mutate base defense records.
