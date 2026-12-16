# Matches & Queue (`elo_bot/features/matches`, `elo_bot/features/queue`)

Owns match announcements, match thread controls, scheduling, normal Helper base rotation, base assignment/submission rules, and matchmaking queue pause.

## Match announcements & controls

- **Canonical embeds (`announcements.py`):** Always build and edit via `announcement_embed`, `match_embed`, `set_fields`, and `update_announcement` — never edit fields by position.
  - Public announcements (Match Scheduled/Rescheduled/Started): no description; fields **Players**, **Host**, **Time**, **Host Clan** in that order.
  - Thread match embeds: **Time**, **Host**, **Host Clan**.
  - Omit **Host** and **Host Clan** until set — never render `Not assigned`. Host uses `mention_user(member, id, mention_type="Helper")`.
  - Ranked match publications include a random tip/fact from `assets/tips/` as message content (Finals omit them).
- **Retiring controls:** Decided matches (`is_match_decided`: recorded result, official Final result, or completed autowin) retire thread messages via `end_thread_match_messages` (autowin clears live public post buttons too). Ended live matches remove `👀 Spectate` (`mark_match_message_ended`). Ended war sides keep controls (scores remain correctable; Spectate checks TH5-or-lower account, current run, no pending opponent attacks). Link buttons (`Watch`) are never cleared. Live and war aborts share `mark_match_message_aborted`.
- **Opening post (non-Final):** Carries **Submit Result** for non-playing staff (and bot owner); its modal prefills stored scores, stores partial results (completing a finished war side on partial save), and finalizes the match when both players are complete. Every Store Result form accepts partial scores (blank leaves district empty). If marking a completed side ended fails, append an `IMPORTANT_EMOJI` note; storing or submitting again retries the edit.
- **`/match list`:** Up to 12 upcoming ranked/challenge starts, earliest first (live once, war sides separate; Final pairings live in Final views).
- **Scheduling:** Commands require a future time. Apps-menu actions **Match Schedule** and **Match War Schedule** use the message's first future Discord timestamp; war schedule applies to the message author's side and requires the author to be a match player.

## Queue pause (`elo_bot/features/queue`)

- **Disable Match-making** on `/queue view` stops new joins and scheduled ranked pairing while keeping waiting players queued and existing matches untouched. **Enable Match-making** resumes pairing. The view redraws in place on click.

## Normal Helper base rotation (`helper_base_rotation.py`, `base_selection.py`)

- Each `(district, effective tier)` maintains a counter in `helper_base_pools`. A replica-set transaction commits match slots, layout assignment times, and counter increments together (counter starts at 0).
- Layouts without rotation history fall back to latest dated defense, then catalog creation time. Newly admitted public layouts get `Fresh` priority until 10 recorded defenses; pre-existing layouts enter via `Oldest`.
- Attacker encounter history (from defense records and completed Finals) takes precedence over rotation turn; once an attacker has faced every eligible layout, pick least-recent encounters.
- Saved assignments reference layout ID and preserve original link (renewals keep `previous_links`). Normal Helper handoffs save the first attempt time and update attacker history in one transaction before external delivery; retries preserve that timestamp. Removing an assignment before handoff frees the attacker's active reservation.

## Base assignment & player visibility (`base_assignment.py`, `attack_bases.py`)

- **`/match base assign` (LVL2, non-participating staff in match thread):** Attacker = player facing the layouts (`Player 1`, `Player 2`, or `Both` default). Private compact receipt starts each side with `Bases assigned for <profile link>`, followed by districts (`Assigned`, `Already set`, `Unfilled`); omit rows if all already set and flag incomplete sets.
- **Strict spoiler/visibility boundary:**
  - **View Bases** appears only for the authorized host of that attacker or the bot owner (rechecked on click: caller, thread, staff roles).
  - Participants retain the player view even if they are staff or hosts.
  - Never prefill or reveal a Helper-assigned link in a player's submission form or `/match base view` (even if renewed or scout image is ready; show `UNAVAILABLE_IMAGE` and omit the link).
  - Assignment alone never reveals links, starts hosting, or reserves a clan slot.
  - Respect pending submissions in the first 12 hours and Final scouting/start locks. Stale submissions cannot replace newly assigned bases; Final removal follows the same locks.
