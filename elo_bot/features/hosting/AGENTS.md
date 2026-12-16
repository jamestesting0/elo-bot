# Hosting & Thread Cleanup (`elo_bot/features/hosting`)

Owns Helper live/war/sequential hosting, `/self` hosting, autostart clan selection, Clan Availability locks, chat reset, and confirmed thread deletion cleanup. Stored-base reservations live in [../base_store/AGENTS.md](../base_store/AGENTS.md).

## Autostart, scheduled posts & Final hosting

- Leaving `clan` blank on `/match autostart` (with `player` for war-style) selects an available Helper clan with enough slots, preferring an eligible scheduled host clan, a clan holding ready stored bases, or an active district-rerun clan. Manual starts require a clan.
- Scheduled thread posts show **Set the host clan**, **Host**, **Start Match**, and **Abort** (war sides add **Store Result** for non-playing staff). **Start Match** starts Helper immediately using ready stored bases when available, then transitions to **Match Started** + **Store Result**. Non-playing staff may set the host clan on any side.
- **Final hosting:** `/match autostart` runs one sequential Helper job for all 7 districts unless `sequential:False` or `district:` is given (`attacks_first` posts that player's challenge first each cycle; blank posts both). Unsubmitted districts draw Excellent library bases (see [../finals/AGENTS.md](../finals/AGENTS.md)). Finals may start without a schedule (including after manual abort), but open predictions or a conflicting live/war format block starting before bases are drawn or Helper is called. `/self` hosting is refused for Finals.

## Sequential progress & replays (`sequential/`)

- Progress message (`**QF4 · Sequential Hosting**`): no embed fields — status line with current phase + `updated` relative timestamp, followed by 1 row per district. Edit only when content changes (`Helper status unavailable · since …` during check failures). Live district rows show match-order values without P1/P2 labels: `1🗡️ 35%` while attacking, `2⭐ 73%` once verified. Job IDs stay in `/match helper status`.
- **Continue** opens a private district picker preselecting the first unfinished district; starting later leaves earlier unfinished districts available.
- **Replay** (LVL2, latest closed Helper run before Final result submission): reuses original layouts and preserves saved scores until Helper verifies replacements (live replaces both sides per district; war updates selected side). **Submit Result** confirmation waits for active replays; open a fresh preview afterward.

## Clan Availability & `/match helper reset-chat`

- On Clan Availability, Elo Managers toggle Available ↔ **Locked** (no match claims or base storage) or free occupied clans. Helper replay holds clear when the replay ends.
- Played Final matches **lock** their host clan once a side's scores are stored or the result is saved (preserving replays) until a manager manually frees it. Normal matches, aborts, autowins, and deleted threads free clans automatically.
- `/match helper reset-chat` accepts Available clans only, marks the clan `Chat reset by @user`, shows live count + **Cancel**, and runs once (failure/refusal/unreadable status frees the clan). Bot restart cancels unfinished resets and frees their clans. Ended resets remain visible in `/match helper list` and `/match helper status clan:`.
- `/match retry` (`practice_retry.py`): normal and challenge matches only (no Finals, autowins, Raid Weekend, or user-submitted/preset bases), unlocked once the caller's 3-district result is recorded, limited to one retry per `(match, player, district)` and one active retry per player. Prefers the player's original match clan (`match.host_clans[side]`, falling back to any Available clan), confirms privately, then posts a public thread embed (`message_id` persisted) holding the clan with `RETRY_CLAN_SUFFIX` for 10 minutes (or **Finish** / manager free / thread deletion); rejected, failed, or cancelled Helper jobs refund the exact payment (card or tokens) and restore the district retry allowance.

## Confirmed thread deletion

- Release stored slots only on a thread deletion event, successful deletion request, or authoritative Discord `NotFound` (never on cache miss, `Forbidden`, or transient HTTP error).
- Keep unfinished results on `Match` and write a cleanup record before attempting guarded `Match` deletion. Clan and Helper cleanup run only after guarded deletion and retry even if `Match` is gone.
- Run Helper cancellation **outside** the shared reservation lock. If Helper's job ID was never confirmed, close the run without contacting Helper (same as **Discard** in `/match helper recover`) and record that Helper may still be hosting.
