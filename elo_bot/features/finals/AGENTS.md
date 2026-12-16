# Elo Final (`elo_bot/features/finals`)

Owns tournament setup, roster/invitations, bracket editor, rounds, live/final scoreboards, predictions, betting integration, scouting, results, and recovery.

## Permissions & roles

- **LVL2 (helpers & managers):** match management — hosting, results/corrections, forfeits, Helper runs/replays, **Stream Link**.
- **LVL1 (managers):** administration — start, roster/invitations, bracket, rounds, scouting either side, predictions, betting, recover, end, cancel, manager dashboard.

## Lifecycle & setup

- `/final start` opens the ongoing season's Final (one per season; cancelling frees the season to restart before `/season reset`). `final_season` autocomplete lists seasons with a Final (newest first), separate from ranked `season`.
- Players may have an active Final match alongside a ranked/challenge match (`/self re-invite` in a thread chooses which clan to rejoin).
- **Dashboard (`/final dashboard`):** private, ends with 🔄 refresh button. Managers see thread links, attention items, next step, actions, and Elo-seeded entrants during setup; players see rounds, Predictions, and Betting only. Action feedback goes above the refreshed embed. **Announcements** links to Lineup, Bracket, and round betting posts as available.
- **Setup:** **Add** / **Invite** open modals with a user select capped at open seats (per-user validation; summary above dashboard). **Invitation** DMs expire in 24h, recheck everything on Accept, close with outcome and `components=[]`, and log 1 ping-free line in staff channel. Creating bracket, cancelling, or ending withdraws pending invitations.
- **Lineup & opponent picks:** **Confirm Lineup** appears at 5–8 entrants, posts/reuses `#elo-final` lineup (bold seeds + linked names). Roster edits require re-confirmation. `<8` entrants uses byes (`BYE`) and skips opponent picks. With 8 entrants, seeds #1–#3 pick from #5–#8 in turn (16h DM timeout → random assignment; #4 gets remaining). Upper half: 1v8, 4v5; lower half: 2v7, 3v6.
- **Bracket draft:** **Create Bracket** opens one manager-owned seeded draft (prefills confirmed picks). Select swaps 2 slots; **Reset** restores seeding; **Confirm** saves, publishes, pins, and closes open picks; **Cancel** discards.
- **Replace Player:** Allowed for a QF entrant whose first match has not started (SF for a bye). Keeps slot, inherits predictions, reseeds by current Elo, reuses started round thread (renames, mentions/joins replacement, removes leaving player), refunds old bets, opens new market. Stored bases must be undone first; started matches use `/final match forfeit`.
- **Cancel / End Final:** Require `confirm_prompt`. Archive and lock match threads (pending retry if Discord fails; threads due for deletion 7 days after closing; `/thread delete` allowed sooner once closed). Cancellation offers optional thread deletion and **retains stored-base reservations** until confirmed thread deletion releases them.

## Nicknames, bracket & public match posts

- `/final nick` is scoped to that Final, survives bracket resets, and refreshes existing posts. Without a nickname, views use Discord display names and match threads use usernames (`🟡 QF1 · user1 vs. user8`).
- Season-level embeds use `final_embed()` (`Season N Final` above bold title). Public match posts use `**QF4 · Match Started**` / `**QF4 · Match Ended**` as replies to the bracket post, ping the Final notification role, and omit tips/Elo facts.
- **Bracket statuses:** scheduled time, `Not scheduled`, `Not started`, `{LIVE_EMOJI} Live`, `War-style` (sticky once either side schedules war-style, even if replaced), `Ended` (with `WIN_EMOJI`/`LOSS_EMOJI`), or `Forfeit` (aborted live restores schedule; cancelled Final hides unplayed statuses). Scheduling, starting, and aborting refresh the bracket immediately.
- **`🔍 View a match` select** sits above `🔮 Predict`: lists pairings whose round started or have a result (newest round first, no option emojis; cancelled Finals show results only). Selecting opens a private card (decided → scoreboard image; live → green started card + Spectate/Watch; scheduled → Players + Time; others → status; pre-start uses `final_matchup_attachment`). War-style matches are never announced or spectated.
- **Round starts & bracket repost:** A pairing starts as soon as its players are known (`require_pairing_ready`). Dashboard start button names whole round (`Start Quarterfinals`) or ready pairings (`Start SF1`). Once every match of SF or Final starts, repost & pin the bracket (deleting the old post) and repost the round betting board below it once per round. If the new bracket fails, keep the old one and still post the betting board; if post succeeded but pin/check failed, delete the old post so `/final recover` finishes it.
- **Live & final scoreboards (`attachment://scoreboard.png`):** Live announcement shows live scoreboard (stored scores + Helper unverified values; checked on Helper polls and every 15s; edited only on change). Saving result turns it into `Match Ended` with standalone final scoreboard (text district lines only if render fails; forfeits remove live board). War-style, pre-start forfeits, and failed renders get a separate Final-channel result post. Corrections edit every post showing the result.
- **Stream Link** (LVL2 message command on Final channel post): one-field prefilled modal; adds/removes Watch `URL` button (`WATCH_EMOJI`). Persists on match and result (survives match end, restarts, repairs, and thread cleanup); clearing match buttons never removes link buttons.

## Predictions & round betting

- Predictions live on the pinned bracket (`Open · 42 submitted` + `🔮 Predict`, removed on close). Private wizard never exceeds 5 rows/page; review shows bracket image + picks (`QF1` Name, 🏆 champion); submitted screen offers **Edit Picks** until close.
- `/final predictions view`: public after close, LVL1 private before close; `🔍 View a player's picks` usable by anyone (opens private card without changing list); >25 predictors page with standard pager.
- Round betting V2 board: `## S15 · Quarterfinal Betting`, match list + pools + H2H Media Gallery, `⚔️ Choose a match` below card. First successful board turns legacy per-match cards into links. Private betting flow stays in one message (`defer(edit_origin=True)` on modal).
- `/final betting view match:`: public unless `hidden:True`; `**QF3 · Bets on Name**`, players (▲/▼ once paid) + pool total, 15 rows/page largest stake first (paid adds `→ +profit 🎟`), `🔍` match select + `👥` player select + owner-only pager.

## Results, drafts & canonical replies

- `/final match result` (LVL2) opens 7-score modal prefilled with saved scores (`0.00` for missing) → private 15-min TTL `final_result_drafts` preview with **Edit a score** select + **Cancel** / **Confirm** (rechecks role, owner, and match). Ties are refused (replay a district). `/final match forfeit` (LVL2) requires reason + confirmation and refunds bets.
- Final match threads have only **Submit Result** (opening embed links `/match base submit` and `/match base scout`; mentioning staff role adds to hosting queue).
- **Phase & state vocabulary:** Phases `Setup`, `Bracket ready`, `Quarterfinals`, `Semifinals`, `Final`, `Champion decided`, `Ended`, `Cancelling`, `Cancelled`. Predictions `Not opened`, `Open`, `Closed`. Markets `Open`, `Closed`, `Paying out`, `Paid`, `Refunded`.
- **Canonical replies:**
  - Bracket confirmed: `Bracket confirmed and published: <link>` (only after save + publish); failure: `Bracket confirmed. Publishing failed and will retry: <reason>`.
  - Predictions: `Prediction submitted. You can change it until predictions close.`
  - Bets: `Bet updated: 1,000 <token emoji> on <player>.` / `Bet cancelled. 500 <token emoji> returned.`
  - Results: `Result saved. <player> advances to SF1.` (add next-round readiness only when that result completes the round). Ties: `Result saved as a tie. A manager must choose the winner with` + command in backticks. Pending follow-up: `Result saved.` + `Bracket and payout updates are pending and retry automatically.` Expired preview: `Confirmation expired. Submit the result again.` Never tell non-managers to run a manager command unless explicitly asking a manager to act.

## Scouting & automatic Helper base selection

- Helper captures scout images on Final submission/assignment (pending captures retry). Scouting opens 30 min before attacker's scheduled time; opponent bases lock at scouting open or accepted start (whichever first). Manual abort pauses scouting; rescheduling reopens 30 min before new time; Helper rollbacks keep the window.
- `/match base scout`: countdown before window; during window shows private district dropdown + read-only pager + `📨 Forward` (DMs all 7 images as plain attachments once all ready; never posts images/links in thread). Participants (even managers) see only opponent bases; non-playing LVL1 managers can switch sides.
- Auto Helper selection: unexpired `Excellent` bases with ≥6 defenses per district → best half rounded up by lowest 2-decimal avg stars, then avg destruction, tie-break by link. Max 1 automatic use per link across the Final (used links still count toward the cutoff; player submissions excluded). If none left in best half, leave slot open.

## Recovery (`/final recover`)

- Refreshes existing lineup, bracket, result, and match posts in place (removes old tips without re-pinging; updates legacy betting cards).
- For an **ongoing** (active, non-cancelled) Final, `/final recover` reposts deleted lineup, bracket (pinned), or round betting boards using a fresh send nonce (never reuses nonce because Discord may return deleted message). Deleted result posts and match announcements stay deleted.
- The 2-minute background recovery task **never** reposts deleted lineup/bracket posts on its own; only `/final recover` does.
- Bracket edits fire only when `bracket_signature` changes — **bump its `presentation` number** whenever bracket layout or controls change.
