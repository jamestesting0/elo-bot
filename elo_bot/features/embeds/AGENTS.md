# Static Embeds, Sticky Posts & Season Calendar (`elo_bot/features/embeds`, `elo_bot/features/seasons`)

Owns `/embed` static posts, sticky reposts, Elo Information date refresh, and `/season reset`.

## `/embed Elo Information` & season calendar

- Uses `send_static_embed` for both initial posts and sticky reposts, and one shared date formatter on publication and refresh.
- `📖 README` opens a private guide from `assets/embeds/readme/` (navigating edits the same private message); Rewards and Base Building keep separate buttons.
- **Elo Final** and **Season End** sit directly above the Hall of Fame (date + relative time). Refreshes run on startup, after a committed `/season reset`, and hourly (UTC), replacing **only** the two schedule lines while preserving custom notes, headings, artwork, buttons, and message ID (edit only when dates actually change).
- **Calendar rule:** Regular season ends on the first Monday of Feb, Apr, Jun, Aug, Oct, or Dec at 07:00 UTC; Final date is 2 weeks earlier. If no non-cancelled `/final start` exists after the 7-day grace period, shift end to the first Monday of the following month and recompute Final date, repeating monthly until a Final starts. The calendar never resets ratings or starts a Final; queue stays open and unfinished matches retain match-time Elo.
- **Post tracking:** Ordinary copies register `(channel_id, message_id)` in `server_state.elo_information_posts` (on main, if untracked in the info channel, adopt the latest matching post among the last 100 messages). Sticky copies read `sticky_messages` under the channel's sticky lock so concurrent reposts cannot redirect edits to retired copies. Failed edits retry on the next hourly check independently of reset transactions.

## `/embed Elo Final` & `/embed sticky:True`

- `/embed Elo Final` shows a short description with `📅 Details` (opens Elo Final README page) and `🔔 Get Notified` (privately toggles the Elo Final notification role).
- `/embed sticky:True` works for Elo Information and Elo Final only (never live dashboards). The bot reposts itself so buttons remain live, saves the replacement before deleting the previous copy, and unsticks if the current copy is deleted.

## `/season reset` (`elo_bot/features/seasons`)

- Requires a MongoDB replica set or sharded cluster; standalone servers are refused before any write.
- One transaction updates live ratings and archives originals. If verification fails, inspect the latest season archive before issuing another command — a fresh command is treated as a new reset request even with identical dates.
