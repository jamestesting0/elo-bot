# Bases (`elo_bot/features/bases`)

Owns public/private base layouts (`layouts/`), base ratings & tier review (`layouts/ratings.py`, `review.py`, `review_supply.py`, `review_ui.py`), base screenshots, and ML fingerprint search (`fingerprints/`).

Companion deep-dive docs: [docs/base-elo.md](../../../docs/base-elo.md) (rating model, display scale, evaluation) and [docs/base-fingerprints.md](../../../docs/base-fingerprints.md) (matching, extraction, worker setup).

## `/base view`

- Builders see only their own public bases; LVL1 managers browse the public catalog. Always hide both sides' layouts from the viewer's unfinished matches (including renewed links). Private layouts stay in `/base private view`.
- Components V2 card layout: `[Base Link](url) · *Expires <relative time>*`, `By: <builder> · <quality emoji> <quality>` below (or `By: <builder>` with an inline quality select `base_quality_edit|{id}|{quality}|{revision}` directly underneath when the viewer has `/base edit` permission — `LVL1_ROLES`, `WHITELISTED_STAFFS`, or owner); **Performance** (``Elo: `1542` · 20 entries``, ``Hitrate: `2.61⭐ 95.14%` ``, star rates with `STAR_EMOJI` outside backticks separated by ` · `); up to 5 **Defenses** newest first with defense pager inside the card when >1 page; image; `v2_footer_text()`.
- Inline quality edits write conditionally via `placement_update` (appending `tier_history` and clearing `declined_*`), recheck ownership, permission, and active-match visibility, stay on the base when it still matches the active quality filter, or advance within the filter with a private confirmation receipt (retaining the filter selects and a disabled `0/0` pager if none remain).
- Below the card: District (`base_list_district_select`), Quality (`base_list_quality_select`), and `"↕️ Sort the bases"` (`base_list_sort_select`) selects above the base pager. Only `"oldest"` (default) has option description `Default`. Picking a filter or sort resets to page 1 and newest defenses; unrated/empty bases sort last with insertion-order tie-breaks.
- Below 6 distinct attackers, append `(provisional)` to Elo. With 0 entries show starting Elo if present + `No defenses so far`; omit Elo if both starting estimate and valid defenses are absent.
- If a defense pager click sees a different base now on that page, reply privately and leave the original message intact.

## `/base leaderboard`

- Defaults: `Excellent`, `Hitrate`, public (`hidden=False`). District, quality, and metric selects sit above the pager and persist across pages/jumps; changing a select resets to page 1. Legacy messages without metric select default to `Hitrate`.
- `Hitrate` requires 6 defenses; `Elo` requires 6 distinct attackers (sorted by descending displayed Base Elo, then more attackers, then internal layout ID).
- Both metrics use [compact ranked rows](../../../docs/bot-ui.md#ranked-rows) without middle dots or repeated column labels: Hitrate `` `41` → `1.37⭐ 71.20%` ``; Elo `` `41` → `2134` ``. Never expose layout link, layout ID, or attacker Elo. Label cached scores with their age.

## Base Elo snapshot invariants

- Fit the entire public catalog together before filtering by district/quality; exclude pending result revisions (restoring prior observations until completion). Rebuild runs serialized off the event loop.
- Use the shared display scale ([docs/base-elo.md](../../../docs/base-elo.md#display-scale)) for both `/base leaderboard` and `/base view`, keeping internal ratings out of Discord. Never default missing scores to `1000`. On failed refresh, serve the last complete snapshot with a cached timestamp.

## `/base review` & tier changes

- Private Components V2 card valid 15 minutes; owner-only controls. Defaults: All Districts, All Tiers, All History (optional past season sets cutoff and excludes later/undated defenses; past-season reports ignore current declines/approvals).
- **Scope** lists district, tier, optional direction, and history window on separate lines. **Suggested Changes** counts only pending promotions/demotions (omit zeroes). Category menu lists nonempty categories (`Recommended`, `Worth Reviewing`, `Blocked`, `Declined`, `Approved`) with counts + Summary. Summary keeps menu inside card with no pager; detail cards put menu below card above pager.
- Tier move line shows live district pool counts (`🎖️ **Good** (31) → 🏅 **Great** (36)`), refreshed after approval. **Stats** shows **Elo** (`1270 · 12 entries` or `Elo: Unavailable`), **Adjusted Hitrate**, and **Hitrate Cutoff** (tier name omitted). **Notes** keeps short stability/history/block bullets; show supply warnings only when blocking. Keep MongoDB IDs internal.
- **Eligibility windows:** District recent window = median span of its bases' 8 latest distinct verified attackers (rounded up to whole days; unaffected by season reset). `Recommended` requires 8 recent attackers and must survive leave-one-out removal. `Worth Reviewing` falls back to 8 distinct attackers across full history (including legacy/unmatched until first tracked tier change). After any tracked tier move, both categories require 8 distinct attackers from the current placement (`tier_history` length = placement revision). Defenses button always shows lifetime log.
- **Supply & transaction invariants:**
  - Review and approval check open slots in selected districts (normal matches preserve each side's last eligible choice and ability to draw 2 distinct layouts; active Final re-ranks Excellent pool before excluding used links). Never assign or reserve bases during checks.
  - Approval, manual `/base edit`, and re-adding a link use the same conditional write to append a `tier_history` entry. Approval runs in a transaction, writes operation receipts, increments `review_revision` on both affected pools (retrying on concurrent conflict), leaves rotation pick counters untouched, clears any decline, and advances within the category or returns to Summary.
  - Decline saves target, manager, and timestamp on the layout and increments the layout's `review_revision`; Undo clears them and rechecks the move (may return as `Blocked`). Changing tiers clears the decline. Declines affect projected review supply only.
  - Only the latest placement change can be undone (requires `approved_by`, or legacy unambiguous single tier-pair + single approval receipt; never manual edits). Undo rechecks tier, revision, visibility, pool supply, and open slots in a transaction, appends a new placement + undo receipt, and starts a fresh review period. If blocked, explain why and leave only **Defenses**.
  - Buttons under image: **Approve**, **Decline**, **Defenses** on pending cards; **Undo**, **Defenses** on Approved/Declined; Blocked and archived reports are read-only. Show `Approved by` / `Declined by` (non-pinging link + relative time) when recorded.

## Base submission outcomes (`elo_bot/features/base_submission`)

- Outcome notices (DM or command-channel fallback) end with a **Review ID** field containing the review message ID in inline code so delivery retries deduplicate instead of double-sending. Background retries stop 24 hours after the decision.
