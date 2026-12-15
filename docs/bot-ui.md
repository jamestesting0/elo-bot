# Bot UI conventions

Read this before changing anything a user sees: message text, embeds, buttons, selects, modals, DMs or
thread names. Compare the new screen with the closest existing one (profiles for statistics and recent
matches, leaderboards for ranked rows, base and history views for pagination) and reuse its helpers.
[copy-style.md](copy-style.md) covers the wording.

## Where things live

| Location | Contents |
|---|---|
| [elo_bot/config/presentation.py](../elo_bot/config/presentation.py) | `EMBED_COLORS`, `RED_COLOR`, `GREEN_COLOR`, `FOOTER_TEXT`, logo and other image URLs under `ASSETS_URL`, in-game link prefixes, `ORDINAL_REPRESENTATIONS`, `LB_ENTRIES_PER_PAGE`, leaderboard type options |
| [elo_bot/config/emojis.py](../elo_bot/config/emojis.py) | Every custom emoji and the rank, quality, town hall and league emoji tables |
| [elo_bot/discord/pagination.py](../elo_bot/discord/pagination.py) | `build_page_button`, `build_page_jump_modal`, `parse_page_number` |
| [elo_bot/discord/mentions.py](../elo_bot/discord/mentions.py) | `mention_user` |
| [elo_bot/discord/message_edits.py](../elo_bot/discord/message_edits.py), [embeds.py](../elo_bot/discord/embeds.py), [channel_edits.py](../elo_bot/discord/channel_edits.py) | Rate-limited message edits, embed edit payloads, thread-name status edits |
| `elo_bot/features/<feature>/presentation.py`, `ui.py` | Embed and component builders owned by one feature |
| `assets/embeds/*.md`, `assets/tips/*.json` | User-facing text read at runtime by `/embed` and the match tips |

Never hard-code a color, footer, emoji ID or image URL that already has a constant.

EloBot's custom icons use its Discord application emoji bank. The catalog in
`assets/emojis/application_sources.json` names each emoji's source image, kept beside it in `assets/emojis/`
(`elo_footer` keeps one avatar per app). The sync uploads only these files. Startup selects the main or beta IDs from
`assets/emojis/application_ids.json`. After an approved asset addition, run
`venv/bin/python scripts/sync_application_emojis.py beta` first, then run it for `main` after verification.
The sync uploads missing names and records their IDs. It preserves existing app and server emojis.

## Feedback messages and embeds

The response to an action is plain message content that starts with a status emoji, not an embed:
`await ctx.send(f"{ERROR_EMOJI} You are not the host of this match.", ephemeral=True)`.
Embeds are for displays: profiles, leaderboards, match announcements, bases, statistics and betting markets.

| Emoji | Meaning |
|---|---|
| `SUCCESS_EMOJI` | The action finished and its required state is committed |
| `ERROR_EMOJI` | Rejection, failure or an expired control; nothing changed unless the text says otherwise |
| `IMPORTANT_EMOJI` | Needs attention: cancellations, reminders, partly finished work and what remains |
| `LOADING_EMOJI` | Queued or running work, usually a Helper or extraction job with its ID in backticks |
| `TICK_EMOJI`, `CROSS_EMOJI` | Icons on Confirm/Accept and Cancel/Reject/Delete Thread buttons |
| `TOKEN_EMOJI` | After every token amount and on the betting button |
| `STAR_EMOJI`, `WIN_EMOJI`, `LOSS_EMOJI` | Scores and Elo gains and losses |
| `LIVE_EMOJI` | Animated; a Final match being played now on the bracket and dashboard (`Live`) |
| `RANK_EMOJIS`, `RANK_REVERSED_EMOJIS` | Top three rows of a leaderboard (reversed set for Elo Reversed) |
| `DISTRICT_EMOJI`, `CLAN_EMOJI`, `STAFF_EMOJI`, `GIVEAWAY_EMOJI`, `CLASHING_SWORD_EMOJI` | District lists, clan links, staff actions, giveaways, play actions |
| `BASE_QUALITY_EMOJIS`, `TOWNHALL_EMOJIS`, `LEAGUE_EMOJIS` | Beside the quality, town hall or league they name |

Choose the star by how the score is formatted. This applies to classic embeds and Components V2.

- **Stats in backticks** use the default Unicode ⭐ inside the same code span as the number.
  Keep the entire hitrate together, as in `` `2.61⭐ 95.14%` `` or `` `2.56⭐` ``. Never split the
  score into separate spans to insert a custom emoji. Discord does not render custom emoji in code spans.
- **Plain text** uses the custom Clash of Clans star from `STAR_EMOJI`. This includes the stars in
  rate labels and unwrapped scores in defense logs, even when the adjacent percentage is in backticks.

Interpolate the shared `PartialEmoji` constants for custom emoji. Neutral views and confirmation prompts
carry no success icon.

### Embed anatomy

- **Title:** bold, `title="**Tokens**"`. Name the view and add scope after ` · ` when needed.
  Examples include `**Player Profile**`, `**Bracket**` and `**{district} Base**`.
  For season-level Final views, put the season above the title as described in [Final screens](#final-screens).
- **Components V2 card title:** start the first Text Display with a level-two Markdown heading, for example
  `## Player Settings` or `## Barbarian Camp Base`. Use bold body text for section labels such as
  **District Presets** and **Defenses**. A status message without a title can use body text alone.
- **Author:** player and helper views show the selected person's Discord display name and avatar in the author row.
  The display name links to their Discord profile.
- **Color:** `embed_color()` selects the default accent for the running bot, including scheduled and rescheduled matches. `GREEN_COLOR` marks a hosted or live match announcement and an accepted
  submission; `RED_COLOR` marks an aborted live match, a rejected submission and a removed base.
- **Footer:** Use `FOOTER_TEXT` for **Clan Capital Elo System** and `footer_image()` for the signed-in bot's Discord
  avatar. Before login, the helper uses the version's logo from `ASSETS_URL`.
  Components V2 cards use `v2_footer_text()` in a final text display. The emoji sync sources the inline
  footer icon from the corresponding app's Discord avatar.
- **Field layout:** fields are full width. Leave `inline` at its default `False`; use `inline=True` only
  when side-by-side fields were specifically asked for.
- **Field names:** bold, `name="**Available Tokens**"`. Section headings inside profiles and the match
  instructions use `__**...**__` (`__**Statistics (All Seasons)**__`, `__**Recent Matches**__`, `__**Instruction**__`).
- **Label lines:** profile descriptions and stat blocks use `**Label:** value` per line. Statistic lists that
  show counts (season stats, base performance) use `Label: \`value\``. Follow the comparable screen.
- **Images:** `set_image(base.image_url)` for bases, `UNAVAILABLE_IMAGE` when the image is missing, and a
  clan badge for clan views. Generated images are attached as files
  and referenced with `url="attachment://bracket.png"`. Static art is served from `ASSETS_URL`.
  Leave image descriptions unset on Discord attachments and Media Gallery items. Put any needed context
  in the surrounding text or embed fields so the images display without an ALT badge.
- **Empty states:** a short sentence or placeholder value: "No recent matches.", "No defenses so far",
  "Not assigned". Omit optional statistics with no recorded samples and avoid repeating
  empty-state text; keep meaningful zeroes, coverage context and failure or recovery information.
- **Limits:** field values 1,024 characters, descriptions 4,096, titles 256, select labels and autocomplete
  names 100, 25 autocomplete choices. Check before rendering; `stats_embed` raises an error instead of
  silently truncating data the user needs. A line list longer than one field continues in further fields with
  a blank name (`add_line_fields` in `elo_bot/discord/embeds.py`), so the heading appears once.
- **Editing:** every edit of a channel message goes through `edit_channel_message`, which queues all edits in
  a channel with room under Discord's per-channel rate. Use `require_confirmation=True` when a Final edit
  must be confirmed before marking it complete. Never call `message.edit(...)` directly (only `context=` edits and
  `ctx.edit_origin`, which use the interaction route, bypass it). A component or modal callback that has not
  answered yet edits the clicked message with `ctx.edit_origin(...)`, or answers first and then edits, so a busy
  channel queue cannot outlast Discord's 3-second response window. Callbacks that wait on a lock acknowledge
  first: `@acknowledge_silently` (a deferred update with no visible reply) when the result shows on the clicked
  message, `@acknowledge_privately` when the answer is a new private message. Ephemeral messages are only
  edited through the interaction. Send
  `embed_edit_payload(embed)` when a description must be cleared, because `Embed.to_dict` drops empty fields.

```python
embed = ipy.Embed(title="**Tokens**", color=embed_color())
embed.add_field(name="**Available Tokens**", value=f"{available:,} {TOKEN_EMOJI}")
embed.set_footer(text=FOOTER_TEXT, icon_url=footer_image())
```

## Text formatting

- **Users:** Reuse `mention_user(member, user_id, mention_type)` for bold, non-pinging profile links. For a
  saved display name, use `mention_user(None, user_id, display_name=name)`. This escapes Markdown in the
  supplied name and keeps `|` literal. Without a member or saved name, the helper uses "❌Invalid Player",
  "❓Unknown Builder" or "❌Invalid Helper". Links in embeds omit the profile tab. A link sent in message
  content passes `include_wishlist_tab=True` (also accepted by `member_names`, `final_player_link` and
  `final_member_names`) so it opens the profile's wishlist tab. Use
  `member.mention` or `<@id>` only when the person must be notified: DM fallbacks, the players pinged on
  their match messages, auto-win and penalty notices. Send bulk announcements with
  `allowed_mentions=ipy.AllowedMentions.none()`, or `AllowedMentions(users=[user_id])` to ping one person.
- **Base builders:** Use `mention_user(member, builder_id, mention_type="Builder")` in embeds and
  Components V2 cards. Show the builder’s bold, non-pinging profile link when known. If the member
  cannot be resolved, keep the saved ID and link **❓Unknown Builder** to that profile. With no ID,
  use `mention_user(None, mention_type="Builder")` to render `**[❓Unknown Builder](<https://google.com>)**`.
  The placeholder belongs only in the display. Never store it as a builder ID or link to a fake Discord profile.
- **Channels:** `<#channel_id>`, for example `a thread will be made in <#{MATCH_CHANNEL}>`.
- **Commands:** wrap command text in backticks, `` `/player register` ``. A few registration and preset
  prompts use `self.bot.mention_command("player register", scope)` for a clickable mention; either is
  acceptable, never a bare slash command.
- **Numbers:** inline code for values in rows and stat lists, comma thousands separators for counts
  and tokens, plain integers without separators for player and Base Elo (e.g. `` `2134` ``),
  two decimals for averages and percentages (`f"{rate:.2f}%"`;
  a betting pool's share is the exception: a whole percent in brackets from `pool_shares`, so both players add up
  to 100%, e.g. `2,500 🎟 (15%)`), an arrow from a count to
  its derived rate (`` `12` → `66.67%` ``), the token icon after amounts (`1,250 {TOKEN_EMOJI}`), and
  `ORDINAL_REPRESENTATIONS` for "1st base" style positions.
- **Times:** Discord timestamps, never formatted dates. `RelativeTime` for ages, countdowns, expiry and
  cooldowns; `LongDateTime` for scheduled times and season bounds (a match's **Time** field shows the long
  time with the relative time on the next line); `LongDate` for whole days. Durations read `1h 2m 3s`.
- **Links:** clans `[Name (#TAG)](share_link)`, in-game players `[name (tag)](share_link)`. Display base URLs
  as `[Base Link](url)` via `format_base_link` in `elo_bot/core/links.py`, including base cards, presets,
  search results, submission reviews and outcomes, match base views, renewal warnings and logs.
  District lists keep their descriptive `[District](url)` links. Store and submit raw URLs; message readers
  use `extract_base_link` to accept both hyperlinks and older raw-link messages. Editable URL inputs stay raw.
  Wrap profile URLs in `<...>` to suppress previews and send raw link lists with `suppress_embeds=True`.
- **Emphasis:** bold for the state or quantity that matters (`**cancelled**`, `**disabled**`, `**all**`),
  italics for reminders and notes (`{IMPORTANT_EMOJI} *Please kick the players out of the clan!*`).
  In guides, put supplementary notes and exceptions in separate italic paragraphs, including confirmation
  timeouts, base-submission reminders and the Final's district/replay note. Keep main instructions,
  section introductions and numbered rules in regular text. Escape literal asterisk markers (`\*`)
  so they do not accidentally italicize rule text.
  Classic embeds do not use markdown headings or small text. Components V2 text displays support those styles.

## Ranked rows

Leaderboards show `LB_ENTRIES_PER_PAGE` (10) rows. Each row is rank, name, value:
`🥇 **[Dominik](<https://discordapp.com/users/...>)** \`1543\``. The first three ranks use `RANK_EMOJIS`
(`RANK_REVERSED_EMOJIS` for Elo Reversed); later ranks use `**#4**`. Derived metrics follow the count with an
arrow (`` `30` → `2.10⭐ 81.50%` ``), predictions show `` `correct/eligible` → `pct%` ``, and tokens show
`` `1,250` `` with the token icon plus `· Debt: …` when there is debt. Do not repeat column names on every row.
Every Hitrate ranking (including `/base leaderboard metric:Hitrate` and `/base view` performance sorts) compares average
stars as shown, to two decimals, first; average destruction only breaks a tie (`core/performance.py`).

## Components

### Buttons

Use the shortest label that makes the action clear on the card. Prefer one verb when the selected
category or prompt already identifies the action's target. In **Declined**, use **Undo**. On a
suggestion, use **Approve** and **Decline**. Keep the target when omitting it could mislead someone,
as in **Delete Thread** on a match card. See [button labels](copy-style.md#button-labels).

Hide unavailable buttons when they offer no useful information. Keep disabled buttons when they clarify
what is required or provide a useful layout, such as the left and right arrows on a pager.

| Purpose | Label | Style | Emoji |
|---|---|---|---|
| Page back / forward | `◀️️` / `▶️` (keep these exact strings) | `PRIMARY` | none |
| Page number and jump | `2/7` via `build_page_button` | `SECONDARY` | none |
| Refresh the current view | None | `SECONDARY` | 🔄 via `REFRESH_EMOJI` |
| Confirm a prompt; accept a request | Confirm, Accept | `SUCCESS` | `TICK_EMOJI` |
| Cancel a prompt; reject a request | Cancel, Reject | `DANGER` | `CROSS_EMOJI` |
| Form steps | Back / Next / Submit | `SECONDARY` / `PRIMARY` / `SUCCESS` | none |
| Match workflow on thread and public messages | Submit Bases, Start Match, Host, Store Result, Submit Result, Renew, Play Again | `GRAY` | the existing one (📥, ⚔️, `CLASHING_SWORD_EMOJI`) |
| Destructive or reversing | Undo, Delete, Delete Thread, Abort, Cancel Bet, Report Bug | `DANGER` | `CROSS_EMOJI` on Delete Thread |
| Tools on a result | Find Similar, Compare, Show Labels, Reveal Opponent, Spectate | `SECONDARY` | 🔍, ↔️, 🏷️, 👀 |
| External links | Clan Link, Open In-game | `URL` | `CLAN_EMOJI` |

`GRAY`, `GREY` and `SECONDARY` are the same style, and `RED` is `DANGER`; match the surrounding code.
Back/Next belongs to form steps such as predictions; it never replaces history arrows. Add a
control only when it gives the user an action they need: Matches opens useful detail, while a Refresh button
on profiles was removed because it added nothing (leaderboards keep theirs). Retire controls with
`components=[]` after completion, cancellation or expiry, and disable betting controls once betting closes.
An ended live match message never keeps 👀 Spectate (`mark_match_message_ended` removes it). An ended war side keeps
all its controls, Spectate included: its scores can still be corrected, and the Spectate click itself checks who may
be invited (registered TH5-or-lower account, current match run, no pending opponent attacks in that clan). A decided match (`is_match_decided`: a recorded result, an
official Final result or a completed auto-win) ends its thread messages through `end_thread_match_messages`, and the
message repair applies the same rule, so an auto-win also clears a live match's buttons and its public post's.
Link buttons such as Watch are never cleared. Live and war aborts share `mark_match_message_aborted`.

**Queue pause.** Disable Match-making on `/queue view` stops new joins and scheduled ranked pairing. Players
already waiting stay in the queue. Enable Match-making lets matchmaking resume; matches already created are not
cancelled. The view shows the current state and redraws after each click.

### Selects and modals

- `StringSelectMenu` placeholders start with an emoji and say what to choose: "🔍 Select a season",
  "📊 Select the leaderboard type", "🛡️ Set the host clan". Mark the current choice with `default=True`;
  a preset district shows `✅ {district} (Preset)`. Trim option labels to 100 characters. A select that shows
  the current choice needs no confirmation message after a pick.
- Select menus go above button rows, never below them: the Final bracket's "🔍 View a match" select sits
  above 🔮 Predict, and leaderboard selects sit above the 🔄 refresh row. Keep the selected option when
  the leaderboard refreshes.
- Modal titles are short noun phrases ("Confirm Match", "Bug Response Form"). Use `ShortText` for single
  values and `ParagraphText` for multi-line input, with a placeholder that shows the format
  ("Format: [stars].[destruction]").
- Every message, the Final prediction wizard included, is an embed with the standard footer and icon.
  interactions.py parses modal submissions. Use `ModalSelectLabel` for string and user selects in a modal.
  Convert selected users or members to string IDs before passing them to persistence or domain logic.

### Custom IDs, state and ownership

- Custom IDs are `name|arg|arg` and their callbacks match a regex such as `^stats_select\|\d+$`. Read state
  back from the custom ID and the message (embed title and fields) so controls keep working after a restart.
- A control bound to the user who ran the command checks `ctx.message.interaction.user` against
  `ctx.author` and answers other users ephemerally with "You cannot interact with another user's components."
- A missing or stale target says so: "The paginated message is no longer available.", "This page no longer
  exists.", "This search expired. Run a new search."

### Pagination

Paged results use primary `◀️️` and `▶️` buttons around an enabled secondary page-number button.
Disable the back arrow on the first page and the forward arrow on the last. Clicking the count opens
**Jump to page**. Use `build_page_button`, `build_page_jump_modal` and `parse_page_number`. With one populated
page, both arrows are disabled and `1/1` stays clickable. With no results, remove the pager or disable all
three controls. A screen can use a read-only count when a separate control already jumps directly to every
page, as in Final scouting. Category and filter buttons do not provide that shortcut.

Arrows and refresh controls that keep the current page use the latest result count. If the results shrink,
move to the nearest available page and use that page for both the content and the controls. Run typed page
jumps against the results being rendered and report an out-of-range value privately. After deferring a
message update, send that error as a private follow-up so the original page stays visible. If the original
target is gone or the user has lost access, show the existing stale-view or permission message.

Open the modal immediately after checking access. On submission recheck ownership, permissions and expiry.
Keep the same result set, category, filters and sort. For a database read, call `defer(edit_origin=True)`
first. A button or select updates the message with `ctx.edit_origin(...)`. A modal submission uses
`ctx.edit("@original", ...)` because `ModalContext.edit_origin` is a flag. Keep the original visible on errors.
Test the first, middle and last pages, an empty result set, an old arrow after records are removed, an invalid
modal jump after the results shrink, and another user's click.

## Visual scenarios

Pull requests that change a screen show it rendered before and after, offline, in Discord's dark theme. The
screens are the catalog in `tests/_visual_<feature>.py`: each module's `SCREENS` maps a key to a function that
builds one screen with `tests._visual.screen(...)`.

- Build the payload with the real builders (`stats_embed`, `prediction_view`, ...) or drive the handler with the
  mocks its tests use and pass `call=ctx.send.await_args`. Never hand-write the JSON the bot would send.
- Use fixture data only: synthetic names, IDs and images, since the renders are published on GitHub. Uploaded
  files go in `files=` (or the captured `file=` argument); images from `ASSETS_URL` are read from this tree.
- A screen must build the same payload every time (fixed clock, no randomness): `test_visual_catalog.py`
  checks it, because a nondeterministic screen would show as changed on every pull request.
- `where` names the command and situation (`/player profile during API maintenance`); `title` names the state
  that screen shows (`Name never fetched`) and differs between screens sharing a `where`. The pull request
  comment groups screens under their `where`, one row per `title`. For a command's reply, pass
  `invoked={"user": ..., "command": "/..."}` so the render shows who ran which command, as Discord does.
- Keys are lowercase with underscores and unique across modules. Add a screen when a change alters something
  users see that no screen covers yet.

## Visibility and delivery

- Errors, confirmations, previews and personal tool output are ephemeral; slow commands start with
  `await ctx.defer(ephemeral=True)`.
- A control whose result shows on its message sends no receipt: the edited message is the confirmation.
  Refusals and failures still answer privately through `reply_privately`, which posts a private follow-up
  after a deferred update; there `ctx.send` would overwrite the clicked message. When a change is saved but its
  message cannot be updated, say what was saved instead of a generic error.
- Ask before a destructive action with `confirm_prompt` (Abort, Delete thread, Cancel match, freeing an
  occupied clan). Cancel and expiry close the prompt with "Nothing changed."; the outcome replaces the prompt.
- Single-step buttons that change state take `ignore_repeated_clicks` outside the acknowledgement decorator.
  Prompt-based buttons do not: while a prompt waits, a dismissed prompt must not swallow the next click.
- Display commands take a `hidden` option. Profiles and match history default to public
  (`hidden: bool = False`); queue and base listings default to private (`hidden: bool = True`). Follow the
  default of the command family you extend.
- Announcements, match thread messages and published results are public. Match publications add a random
  tip or fact from `assets/tips/` as message content.
- DMs try `user.send` first. On `Forbidden`, post in `COMMAND_CHANNEL` with the user's mention and
  `*This message is sent here, because you have disabled direct messages.*` A DM requested from a private
  panel (scout Forward) falls back to a private reply with the same note, so the content stays private.
- Match thread names start with a status emoji, changed only through `schedule_channel_name_edit`:
  🟡 created or waiting (and after a war abort), 🔵 both sides scheduled without both hosts,
  🟢 hosts set or the match is live, 🔴 result submitted. The name is a display: a rename can lag or fail, so
  actions decide from the saved match (`is_match_decided`) and treat a 🔴 name only as an extra block.
- A private `LOADING_EMOJI` reply such as `Storing both players' bases…` is the command's status line. When
  the work ends, edit that same message with the success or failure (`ctx.edit(message, content=...)`)
  instead of sending another reply, so no loading message is left looking unfinished. Send a new reply only
  for separate information, such as instructions that follow the result.
- Owner notifications and image uploads to the owner DM use `silent=True`.

Cached leaderboard results are labelled when a player-history refresh fails. The bot retries on its own.
The refresh button does not report that cached results are up to date.

## Errors and recovery

`elo_bot/app/errors.py` answers permission check failures, cooldowns (with a relative time), Clash of Clans
outages and Discord's "Unknown interaction"; every other exception gets the generic message with a
**Report Bug** button that forwards the traceback to the owner. Do not catch exceptions just to hide them.
Expected domain failures raise a specific error (for example `FinalError`) that the command catches and
shows as `f"{ERROR_EMOJI} {error}"`.

Success feedback describes committed state. If a result is saved but publication fails, keep the saved
outcome and show the specific pending or error instruction. A queued Helper request is not completed
hosting: show it with `LOADING_EMOJI` and its job ID until the job reports back.

## Screen-specific choices

- Public match announcements (Match Scheduled, Rescheduled and Started; ranked in the match channel and Final in the
  Final channel) have no description and the fields **Players**, **Host**, **Time** and **Host Clan**, in that order;
  match thread messages use **Time**, **Host** and **Host Clan**. Host and Host Clan appear only once they are set;
  never show a `Not assigned` placeholder. Host uses `mention_user(member, id, mention_type="Helper")`. Build and edit
  these embeds with `features/matches/announcements.py` (`announcement_embed`, `match_embed`, `set_fields`,
  `update_announcement`), which set fields by name in the canonical order and bring older posts (host in a description
  sentence, no Host field, `Not assigned` values) to the current layout. Never edit these fields by position.
- `/match list` shows up to 12 upcoming starts for ranked matches and challenges, earliest first.
  A live match appears once; war sides appear separately. Use the Final views for tournament pairings.
- `/player profile`, `/player hitrates`, and `/player matches` default to the caller.
  Select `user` to view another player. Match ID suggestions follow the selected player.
- The `/player profile` description lists `**Elo:**`, `**Highest Elo:**`, `**League:**`, `**Rank:**` and
  `**Tokens:**`; its statistics show the player's and opponents' averages side by side
  (`f"**Stars:** {avg:.2f}{STAR_EMOJI} - {opp_avg:.2f}{STAR_EMOJI}"`). Final profiles use Avg. Stars and Avg. Destruction. Recent Matches lists
  `vs. {opponent} ({elo change}) {relative time}` then both scores, and Final player history shows the
  current official result once per match.
- `/player settings` is a private Components V2 card. It uses a Markdown heading for the title, then
  setting summaries, **District Presets** with one menu per slot, **Blocked Challengers** with its pager, and the footer.
  Wizard Valley and Capital Peak show their fallback menus directly below the corresponding slot. The autoqueue
  select, blocked-users select and toggles sit below the card.
  The blocked-users select changes only the shown page. A panel drawn before another change is redrawn instead
  of applied.
- Prediction leaderboards rank by accuracy, then by correct picks. Rows use rank or medal, name,
  `correct/eligible` and an arrow to the percentage,
  for example `` 🥇 **@Dominik** `0/1` → `0.00%` ``. Do not repeat Correct Predictions and Accuracy on every row.
- A bet chooser lists each player's pool with its share, `SenFGr · 26,501 🎟 (57%)` (no share before the first
  bet), then the current bet and Available Tokens; Debt appears only when present and explains the
  restriction. Review shows player, stake and Estimated Profit, plus Debt when present. Omit gross return and
  repeated wallet statistics. Cancellation review shows the proposed refund, not a completed refund.
- Current match results show the necessary scores, totals and outcome without Official result or Revision
  wrapper fields. A correction's or forfeit's reason is the description (`**Reason:** …`) of the match's ended
  embeds in its thread and the Final channel; result posts, profiles and refund notes leave it out, and a
  player's match page shows no duplicate correction entries. Submitting a Final result also marks the thread's
  match embed Match Ended when no stored scores had already done so.
- In the match thread, non-participating staff (LVL2) use `/match base assign` to fill missing Helper bases.
  The attacker is the player who will face the layouts. Choose Player 1, Player 2 or Both (default).
  Keep the private receipt compact. Start each side with “Bases assigned for” and the player's profile link.
  Put district names directly below, with Assigned, Already set or Unfilled. Flag incomplete sets and
  omit the rows when everything was already set. Show **View Bases** only to the authorized host for
  that attacker or the bot owner. Recheck the caller, thread and staff roles on click. Participants
  retain the player view even when they are hosts or staff. Never prefill a Helper link in a player's
  submission form, including links renewed since assignment.
  Assignment alone never reveals links, starts hosting or reserves a clan slot.
  Respect pending submissions in the first 12 hours and each Final attacker's scouting window.
  A stale submission cannot replace a newly assigned base. Final removal follows the same scouting
  and start locks as submission.
- Players use `/match base submit` and `/match base view` in their match thread. Final submissions take a link.
  In both normal and Final matches, players see their own submissions. For their own Helper assignments,
  show the unavailable image and omit the link, even when a scout image is ready or the link was renewed.
  Helpers and managers (LVL2) can open the seven-score modal with `/final match result` in the Final match thread. The private
  preview has Cancel and Confirm. Confirm rechecks role,
  ownership and the current match before saving. A played preview also has an Edit a score select (one option
  per player and district) that opens a one-score modal and redraws the preview; only its owner can edit.
  The result form prefills saved scores and shows editable `0.00` values for missing scores.
- The base submission outcome sent to the submitter (DM, or the command channel when DMs are closed) ends with a
  **Review ID** field holding the review message ID in inline code. Delivery retries use it to find a notice whose
  send was unconfirmed instead of sending a second one. Retries stop 24 hours after the decision.
- `/base leaderboard` ranks layouts in one district and quality. Keep Excellent, Hitrate and public
  visibility as defaults. Show district, quality and metric selects above the pager. Preserve the selected
  options on every page and jump. A selection starts at page one. Old messages default to Hitrate.
  Hitrate requires six defenses. Elo requires six distinct attackers and sorts by descending displayed
  Base Elo, then more attackers, then internal layout ID. Both metrics use the same compact row format.
  Hitrate shows defenses and performance (🥇 **Ember** `41` → `1.37⭐ 71.20%`).
  Elo shows distinct attackers and the plain rating (🥇 **Ember** `41` → `2134`).
  Use the [shared display scale](base-elo.md#display-scale) for both the board and `/base view`,
  including provisional ratings before the first defense. Keep the internal estimate out of Discord.
  Keep the count and value in separate code spans. Omit the middle dot and repeated labels such as
  “attackers” and “Elo”. The title and metric select identify the ranking.
  Never show a layout link, layout ID or attacker Elo on this board. Label cached scores with their age.
- `/base view` opens a selected public base by ID or link at its position in the filtered list. Builders see
  their own bases. Managers can browse the public catalog. Both sides' layouts in the viewer's unfinished
  matches are hidden, including renewed links. Private layouts stay in `/base private view`.
  The district and "↕️ Sort the bases" selects sit above the pager, each showing the current
  choice; the `sort` option sets the first order. Sorts: best or worst performance, most or fewest entries,
  recently attacked, newest, and oldest (the default, the only option with a description: `Default`). Picking a
  sort returns to page 1, and the pager keeps it.
  Bases without the sorted value (no entries, or no attack time) come last; ties keep the order bases were added.
  Show `Base Link · *Expires <relative time>*` on one line, then `By: <builder> · <quality emoji> <quality>` below.
  Performance shows `Elo:` and the entry count on one line (`` Elo: `1542` · 20 entries ``),
  then `Hitrate:` with average stars and destruction in one code span (`` `2.61⭐ 95.14%` ``), then
  the three star rates on one line separated by middle dots. Use the same `STAR_EMOJI` as Defenses
  after each rate label (1, 2, 3), outside backticks. Below six distinct attackers add
  "(provisional)" after the rating. With no entries show the starting Elo if available,
  followed by "No defenses so far".
  Omit Elo when both the starting estimate and valid defenses are missing. Show up to five defenses
  below Performance, newest first. Put the defense pager inside the card directly below the records when more entries
  exist. If the page now holds a different base, respond privately and leave the original message
  in place. The pager below the two selects navigates bases and resets the log to its newest entries.
- `/base review` gives managers a private Components V2 card for 15 minutes. It uses all available history
  by default. An optional past season sets the cutoff and excludes undated records. The catalog, tiers
  and availability are current. Filters narrow the report after scoring. Under **Scope**, put the district,
  tier, optional direction and history window on separate lines. Defaults are All Districts, All Tiers and
  All History. Under **Suggested Changes**, count only pending promotions and demotions, omitting zero counts.
  The menu lists nonempty categories (Recommended, Worth Reviewing, Blocked, Declined, Approved)
  with counts and returns to Summary. Filter decisions by the original tier and direction of the move.
  Show the district's current base counts beside the tier names, for example
  🎖️ **Good** (31) → 🏅 **Great** (36). Refresh the counts after approval. Under **Stats**, show
  **Elo** followed by the defense count as in /base view (`1270` · 12 entries),
  then **Adjusted Hitrate** and **Hitrate Cutoff** with ⭐ inside
  the backticks. Use the same Elo scale as `/base view`. Past-season reviews exclude later and undated
  defenses. Show “Elo: Unavailable” when no fresh score is available. Leave the tier name off
  the cutoff. Keep **Notes** to short bullets for stability or history and any block reason.
  Show supply warnings only when they block the move.
  Each district's recent window is the median span of its bases' eight latest distinct verified attackers,
  rounded up to whole days. A reset does not clear that window. Recommended moves need eight recent attackers
  and must survive removing each one. With fewer recent attackers, eight distinct attackers across the full
  history can still qualify a base for Worth Reviewing. This includes legacy and unmatched defenses
  until the first tracked tier change. After each move, both categories require eight distinct attackers
  assigned during the current placement. Historical notes count attackers since the tier change.
  The Defenses button still opens the lifetime log.
  Historical suggestions are checked independently. Blocked moves show the supply constraint,
  including any loss of available bases for open slots in ongoing matches.
  Put **Approve**, **Decline** and **Defenses** under the image. Declined and Approved cards have **Undo**
  and **Defenses**. Put the category menu below the card, directly above the page controls.
  Summary keeps the menu inside the card and omits the page controls. Only the manager
  who opened the review can act on its controls. Blocked entries and archived reports are read-only.
  Declining a Recommended or Worth Reviewing move saves the decision for all managers. The move appears
  in Declined while it is still suggested, without counting against projected supply. A different target
  is reviewed separately. Changing tiers clears the decline. Undo rechecks the move, which can return
  as Blocked. Neither action moves the base. Past-season reports ignore current decisions.
  Show `Approved by` or `Declined by` with the manager's non-pinging profile link and relative time
  under the builder. Omit attribution when an older decision has no recorded reviewer.
  Approved shows the latest approval still in effect per base, newest first. Show the original move
  with current pool sizes and Elo. Omit the prior placement's hitrate and cutoff. **Undo** restores
  the previous tier and starts a fresh review period. If supply or an ongoing match prevents the
  reversal, explain why and leave only **Defenses**.
  Approval checks the displayed base and current recommendation again, updates its catalog tier immediately,
  then shows a receipt and advances within the category or returns to Summary. Page jumps stay in the
  selected category. Opening details or Defenses checks access again. Keep MongoDB document IDs internal.
- `/data edit match` opens a private **Edit Ranked Match · 123** (or **Edit Challenge Match**) card. Each player's
  name carries their win or loss emoji and Elo change; Scores and Total follow. "✏️ Edit a score" has one option
  per player and district; "⚙️ Edit the match details" has each player's Elo Change, Match Time and Match Type. Each
  opens a one-value modal prefilled from its option, so opening it reads nothing. Edits stay in a 15-minute draft
  (`match_edit_drafts`) and are listed under **Changes** as old → new, with each player's current Elo after the
  save. Totals and the winner follow the scores; Elo changes are only set by hand. Unedited, the buttons are
  ✔ Save (disabled), ✖ Delete (Cancel/Confirm prompt) and 📄 Export (the saved match as JSON); with changes, Save and
  Discard. Save moves each player's Elo by the change in their Elo change and refuses a match that changed since
  the card opened, or a winner change on a match that paid tokens by its winner (`/match resubmit` handles those).
  Edits do not change base defense records.

Check layouts at desktop and narrow widths: wrapping, readable numbers, action labels and disabled states.
Preserve the bot's existing styling rather than adding decorative headings, icons or controls to fill space.

## Final screens

- Season-level Final cards show `Season N Final` on a smaller line above the bold view title, such as
  **Lineup**, **Bracket**, **Dashboard**, **Predictions** or **QF1 · Result**. Use `final_embed()` for embeds.
  The Components V2 betting board includes the season in its title. Public match announcements put the match
  code before the current status, such as **QF4 · Match Scheduled** or **QF4 · Match Started**.
  Player cards use the linked player name and avatar in the author row.
- `/final recover` refreshes the ongoing Final's existing lineup, bracket, result and public match announcements
  in place. It removes old announcement tips without pinging the role again and finds legacy betting cards
  by their original buttons so they can point to the round board. While the Final is ongoing (active and not
  cancelled), `/final recover` posts a deleted lineup, bracket or round betting board again, even when its saved
  message ID was already cleared. The new bracket is pinned, and posts that still exist are not resent. Each
  replacement uses a new send nonce, because Discord may answer a repeated nonce with the deleted message. The
  2-minute background recovery never reposts a deleted lineup or bracket by itself; only a manager's
  `/final recover` does. Deleted result posts and match announcements stay deleted. An unfinished publication
  for an active bracket can still retry. Recovery edits a cancelled bracket only if it can find the original post.
  Recovery edits the existing bracket post only when its fingerprint (`bracket_signature`) changes, so a change
  to the bracket post's layout or controls must bump that fingerprint's `presentation` number.
- A nickname set with `/final nick` belongs to that Final. It survives bracket
  resets and appears in the lineup, bracket, dashboard, match, prediction, betting and result views. The
  bot refreshes the existing Final posts as names change. With no override, Final views use Discord
  display names and match thread titles use usernames (`🟡 QF1 · user1 vs. user8`).
  Seeds 1 and 4 are in the upper half, and seeds 2 and 3 are in the lower half. The default pairings from top to
  bottom are 1v8, 4v5, 2v7 and 3v6. Opponent picks keep the top four seeds in those slots.
  Bracket images leave unresolved slots blank and label actual byes **BYE**.
- Bracket rows end with the match status: the scheduled time, `Not scheduled`, `Not started`,
  `LIVE_EMOJI` `Live` while a live match is played, `War-style` for war-style matches (no time), `Ended` with the
  win and loss emojis, or `Forfeit`. An aborted live match shows its schedule again. A pairing scheduled war-style for
  either side reads `War-style` from then on, even after its match is replaced. A cancelled Final keeps `Ended` and
  `Forfeit` but shows no status for unplayed pairings. Scheduling, starting and aborting refresh the bracket at once.
  The bracket post's **🔍 View a match** select lists each pairing once its round has started (it has a match thread)
  or it has a result, newest round first (bracket order within a round) and without option emojis; a cancelled
  Final lists only its results. Option
  labels are `QF1 · A vs. B`, with ` (Winner)` after the winner once decided; descriptions read `Not scheduled`,
  `Scheduled`, `Live now`, `War-style`, `Awaiting a manager decision`, `Ended · 21⭐ 700% — 14⭐ 560%` or `Forfeit`.
  Choosing one opens a private card: a decided match shows the **QF1 · Result** scoreboard image (a forfeit reads
  `A ⬇ vs. B ⬆ · Forfeit` with the win and loss emojis); a live match shows **QF1 · Match Started** in green with the
  announcement fields and the 👀 Spectate button; a scheduled match shows **QF1 · Match Scheduled** with Players and
  Time; others show **QF1 · Match** with a one-line status. Until either side starts, the card shows the betting
  board's matchup artwork (`final_matchup_attachment`) as its image, and is sent without one if rendering fails.
  War-style matches are never announced and cannot be spectated.
- `/embed Elo Information` has a 📖 README button opening a private guide with a section select.
  Sections live in `assets/embeds/readme/`; navigation edits the same private message.
  Rewards and Base Building keep their own buttons.
  Show **Elo Final** and **Season End** directly above the Hall of Fame, each with a date and
  relative time. Refresh the dates in place on startup and after a committed `/season reset`.
  An hourly check catches extensions, cancelled Finals and failed updates. Keep the existing artwork,
  buttons and message ID. Only edit a post when its dates change.
  The regular season ends on the first Monday of Feb, Apr, Jun, Aug, Oct or Dec at 07:00 UTC.
  The listed Final date is two weeks earlier. If no non-cancelled `/final start` exists when the
  seven-day grace period expires, move the end to the first Monday of the following month and
  recompute the Final date. Repeat one month at a time until the Final starts.
  The queue stays open and unfinished matches keep the Elo both players had when matched.
- `/embed Elo Final` posts a short description with a 📅 Details button opening the guide's Elo Final page.
  The 🔔 Get Notified button adds or removes the Elo Final notification role for the member who clicks it.
  The bot confirms the setting privately. A Final match is announced in `#elo-final` only when a live match
  starts: a **QF1 · Match Started** reply to the bracket post that mentions the role and has the 👀 Spectate
  button. Scheduling and hosting post nothing; later updates (abort, restart, end) reuse that post, and ending
  or aborting it removes the button. While the match is live, the post's image is the scoreboard
  (`attachment://scoreboard.png`): stored scores, plus Helper's unverified values (destruction, and stars once
  known) for districts it is still hosting; unplayed districts stay blank. It is checked after each Helper
  check and every 15 seconds, so manually stored results appear too, and edited only when the board changes or
  another edit removed it. When the result is saved, the post becomes
  **QF1 · Match Ended** with the final scoreboard as a standalone attachment and no score text. For forfeits
  and failed renders that fall back to a text result post, ending the match removes the live board.
  The public Final match announcement leaves out tips and Elo facts.
  The Elo Final page mentions the Final channel. Keep the season dates on Elo Information.
- On the Clan Availability dashboard, Elo Managers select a clan to lock or free it: an available clan becomes
  **Locked**: no match can claim it and no bases are stored there. A locked or occupied clan becomes available;
  a clan held by a Helper replay is freed when the replay ends. A played Elo Final match does not free its host
  clan: once a side's scores are stored or the result is saved, the clan becomes **Locked**, reserved for recording
  replays, until a manager frees it here. Normal matches, aborts, auto-wins and deleted threads free it as before.
- `/match helper reset-chat` takes an Available clan only and shows it as `Chat reset by @user` while Helper sends
  1 to 100 in its chat, so no match starts there and buries the challenges scoring reads. Its public progress
  message shows Helper's latest count and a Cancel button, then the outcome; the clan becomes Available when the
  job ends. A reset gets one try: if Helper refuses it, the job fails or its status cannot be read, the clan is
  freed and the message says the reset failed. A bot restart cancels an unfinished reset and frees its clan.
  Ended resets are kept: `/match helper list` shows them with sequential runs (newest first, same state and clan
  filters), and `/match helper status clan:` shows a clan's latest reset, its saved and live Helper state, the
  clan hold and the outcome.
- `/embed sticky:True` keeps Elo Information or Elo Final at the bottom of the channel like `/sticky`. The bot
  reposts it itself so its buttons keep working; the live dashboards cannot be sticky.
  A repost saves the replacement before removing the previous copy. Deleting the current sticky unsticks it.
- `/final start` always opens the Final of the ongoing season (the season after the last `/season reset`).
  A season has one Final; cancelling it frees the season, so it can be started again before the reset.
  Entrants are seeded by their Elo when they are added.
- Players can have a Final match open alongside a ranked match or challenge. Each can start while the other is open.
  If they have two active host clans, run `/self re-invite` in the match thread they want to rejoin.
- Final commands take `final_season`, an autocomplete of seasons that have a Final (newest first). A season
  restarted after a cancellation shows its latest Final. The ranked `season` autocomplete is separate.
- `/final dashboard` is private. Its controls end with an emoji-only 🔄 refresh button. Managers see thread links, attention items, the next step and the available
  actions. Matches are listed under one field per round (Quarterfinals, Semifinals, Final), as on the bracket post.
  Players see the rounds, Predictions and Betting without thread links or manager controls.
  During setup, managers see entrants in Elo seeding order, one linked name per line. Dashboard action
  feedback goes above the updated embed.
  **Announcements** links to **Lineup**, **Bracket**, **QF Betting**, **SF Betting** and **Final Betting**
  as each post becomes available.
  Betting rows show the match, market status and pool total. A paid market marks the winner ▲ and the loser ▼
  (`WIN_EMOJI`, `LOSS_EMOJI`), like the bracket.
- `/final betting view match:` (anyone; public unless `hidden:True`, like the other view commands) shows who bet
  on a match, also while its betting is still open (betting is casual). The card, titled **QF3 · Bets on Name**,
  shows the players (▲/▼ once paid) and the total pool, `Spyke ▲ vs. Sushi ▼ · 17,000 🎟`, then
  `Paid · 12 bets · 10,000 🎟 (59%)` and ranked rows `1. **Alice** · 3,000 🎟`, largest stake first, 15 per page. A paid
  market adds each winner's profit (`→ +4,059 🎟`). A 🔍 select switches to another match of the Final
  (`QF2 · A vs. B`, described by its status, newest round first), a 👥 select switches player, and the
  standard pager (`◀️️`, `1/2` jump, `▶️`) follows them; only the person who ran the command can use them.
- During setup, the manager dashboard shows **Add** and **Invite** while seats are open.
  Each opens a modal with one user select capped at the open seats; every picked player is checked on their own
  and the outcome goes above the refreshed dashboard (`✅ Invited A, B`, then one `❌ Name: reason` line each).
  Pending invitations are listed with their expiry and can be withdrawn from a select.
- An **Invitation** is a DM with Accept and Decline buttons that expires after 24 hours. The
  first players to accept take the seats; everything is re-checked on Accept. A closed invitation keeps its title,
  loses its buttons and states the outcome. Accepts and declines post one line, without pings, in the staff
  channel. Creating the bracket, cancelling or ending the Final withdraws pending invitations.
- **Confirm Lineup** appears with five to eight entrants. The bot then posts the lineup in `#elo-final`,
  with bold seed numbers and bold display names linked to Discord profiles. The dashboard links to the post and
  shows **Create Bracket**. Roster changes during setup require confirmation again and reuse the same post.
  A confirmed lineup with fewer than eight entrants uses byes and skips opponent picks.
- Seeds #1, #2 and #3 take turns choosing from the remaining seeds #5–#8. Each has 16 hours. The DM
  shows the deadline, one dropdown and **Confirm**. On timeout the bot randomly assigns an eligible
  opponent. Seed #4 gets the remaining player.
  Managers can use **Create Bracket** during or after the picks. The editor prefills confirmed choices and
  fills the open slots by seed. Confirming the bracket closes any remaining picks.
- After the bracket is created, Replace Player swaps a quarterfinal entrant whose first match has not started
  (for a bye, their semifinal). The replacement keeps the slot, inherits predictions on that player and is seeded
  by their current Elo. A pairing whose round started keeps its thread: it is renamed, its opening message mentions
  the replacement, they join it (pinged once) and the leaving player is removed. Bets on the old pairing are refunded
  and a new market opens. Stored bases must be undone first. Started matches use `/final match forfeit`.
- Ending or cancelling a Final archives and locks its match threads. If Discord cannot confirm the archive,
  the reply reports it as pending and the recovery task retries it. Threads are due for deletion 7 days after
  closing the Final. `/thread delete` removes one sooner once the Final is no longer running.
- Bets show `**Won:** `x/y` → `%`` and `**Profit:** +1,250 🪙 · `+41.67%``, counting settled bets only: per Final
  on the Final profile, overall on `/tokens balance` (Available, Debt when owed, Bets, Open Bets while in play) and
  on the Betting leaderboard (ranked by profit). Token history labels are inline code (`` `Bet switched` ``).
- `/tokens balance` and `/tokens inventory` default to your wallet. Select `user` to view another
  player's wallet. The embed title names the player using their Discord handle.
- While betting is open, your own `/tokens balance` has a "⚔️ Choose a match to bet on" select above History. It
  lists the running Final's open matches except your own, labelled like the betting board (`QF2 · A vs. B`) and
  described by your bet ("Your bet: 500 on A" or "No bet yet"). Picking one opens the board's private bet view.
- Final and token buttons ignore double clicks: a second click while the first runs, or a click on a view the
  same user's earlier click already replaced, is acknowledged without a reply (`ignore_repeated_clicks`).
- `/tokens add` and `/tokens remove` (level-1 roles) change a player's Available tokens and show as a Manager
  adjustment in History on `/tokens balance`. Remove never takes more than the Available balance.
- **History** on `/tokens balance` turns the same message into the history pager, keeping its visibility;
  **Back** redraws the current balance from any page. The controls belong to whoever ran the command.
- `/tokens shop` and `/tokens inventory` are public by default. Use `hidden:True` for a private view.
  Using Challenge Override immediately sends one private code per copy and shows when the codes expire.
  Save the codes for `/challenge send`.
  Other players' inventory views only offer page navigation. A select lists the usable items in your own inventory;
  picking one opens its **Use** form (Amount, plus District for District Choice), and the inventory redraws with
  the outcome. **Active Items** on your own inventory shows your activations, lets you disable unused ones and
  **Back** returns to the inventory page. Purchases use an owner-only confirmation; `/tokens shop` with `item`
  and `amount` opens that confirmation directly. Item emojis use the shared config when registered.
- Players can use `/match stake` once their match thread is created and until the match starts.
  The command replies privately and posts an offer in the thread that pings only the opponent.
  **Match Stake** accepts the displayed amount and **Pass** closes the offer without moving tokens.
  Matching appends *Stake matched.* to the original offer and removes its buttons.
  Show the offer and reply in the match announcement's **Notes** field, one line per player.
  Use `put 500 {TOKEN_EMOJI} at stake`, `matches the stake with 500 {TOKEN_EMOJI}`, or `went all in (500 {TOKEN_EMOJI})`.
  Edit the offer's existing line when it changes. Show the actual held amount if a short all-in reduces the offer.
  Wallet balance lists locked match stakes separately from spectator bets.
- Create Bracket on `/final dashboard` opens one seeded draft owned by the manager after lineup confirmation.
  The select swaps exactly two slots. Reset restores Elo seeding; Confirm publishes and pins the saved bracket;
  Cancel discards the draft. Confirm uses `SUCCESS` and `TICK_EMOJI`; Cancel uses `DANGER` and `CROSS_EMOJI`.
- A pairing starts as soon as its own players are known: once QF1 and QF2 are decided, SF1 can start while QF3
  and QF4 are still played. The dashboard's start button names what it starts, `Start Quarterfinals` or
  `Start Semifinals` when a whole round starts together, otherwise the pairings (`Start SF1`). Starting lists
  each thread or its error, opens those pairings' betting markets and their round's betting board, and offers
  Close Predictions while predictions remain open. Scheduling, accepting a start
  and submitting a result likewise check only that pairing's own players (`require_pairing_ready`).
- Match posts push the bracket up the Final channel, so once every match of the semifinals (or the Final) has
  started, the bracket is posted again (pinned; the old post is deleted) and then the round's betting board below
  it, once per round: an earlier board of a partly started round is posted anew and the old one deleted. Earlier
  match posts that replied to the old bracket then show Discord's "Original message was deleted". If the new
  bracket post fails, the old one stays the bracket, the start reports it and the betting board is still posted so
  betting opens; starting again posts the bracket (below that board). If the new post went out but pinning or a
  check failed, the old post is still deleted and `/final recover` finishes the new one.
- Predictions live on the pinned bracket post: a Predictions field (`Open · 42 submitted`) and, while
  predictions are open, a Predict button that is removed when they close. The private wizard lists the
  page's pairings in the embed with one winner select each (seed Elo in the options), then Back and
  Next; a page never exceeds five rows. Review shows the bracket image, one pick per line (`` `QF1` Name ``, 🏆
  for the champion), Back and Submit. The submitted screen keeps the image and offers Edit Picks until closure.
- `/final predictions view` lists submitted predictions (`1. **Spyke** · 🏆 Kaito · \`3/5\``, score once a
  match is played) with a "🔍 View a player's picks" select that anyone can use: it opens that player's card
  privately and leaves the list unchanged; `player:` opens one card directly. A card is the marked bracket
  image, the score as `5/7` once a match is played, and the results. Everyone can view after predictions close; LVL1
  managers can view before that, always privately. Only submitted picks appear. Paging stays with the user who ran the command.
  More than 25 predictors page with `◀️` `2/3` `▶️`.
- Betting stays in one private message through the chooser, amount modal, review, cancellation and
  receipt. Modal submission defers with `edit_origin=True`. Back edits the chooser. A closed market
  retires the panel's controls.
- Each round has one public betting post with a match list, token pools and a Media Gallery of H2H posters.
  Use one `## S15 · Quarterfinal Betting` heading for the season and round. **⚔️ Choose a match** sits below
  the card, lists open markets and opens that match's private betting panel. The bot edits the board
  in place as bets and market statuses change. The first successful board publication turns earlier per-match
  cards into links to the round board. Existing bets and private bet panels keep their market IDs.
- Result previews last 15 minutes and survive a restart. Persistent Confirm and Cancel callbacks
  recheck the owner, role, Final and match before saving. Saved replies identify who advances; the next
  round is called ready only by the result that completes the current round. Tied scores are refused; staff
  replay a district to break the tie. Failed follow-up work keeps the saved result and shows pending updates.
- A played Final result is posted in its match thread with a scoreboard image
  (`attachment://scoreboard.png`, rendered on `assets/finals/elo_final_scoreboard.png`): nicknames,
  avatars, stars and destruction per district and in total, the loser muted. The
  embed keeps the title, `A ▼ vs. B ▲` and any Recovery field; the district lines and Total
  appear only when the image fails. Forfeits have no scoreboard. In the Final channel, a match with a live
  announcement shows its result only as the board on that announcement; war-style matches, forfeits before a
  start, results that already had their own Final-channel post and failed renders still get a separate result
  post there. Corrections edit every post that shows the result.
- Helper captures scout images for submitted Final bases and queues captures for assigned Helper bases as
  soon as they are saved. Pending captures retry automatically. Scouting opens 30 minutes before the
  attacker's scheduled time. The opponent's bases lock when scouting opens or the start is accepted,
  whichever comes first. Before scouting opens, `/match base scout` shows a relative countdown when the
  player's attack is scheduled. During scouting, attackers can run `/match base scout` in the Final match thread
  and use the district dropdown, or the `◀️️` `3/7` `▶️` buttons under it, to browse one image at a time in a
  private message. The page number is a label: the dropdown already jumps to any district. 📨 Forward DMs all
  seven scout images as plain attachments in one DM, with district-identifying filenames under `**Match against Name**
  in #thread` (a manager's view reads `**A vs. B**`), once every image is ready. If the DM cannot be delivered, the
  player is asked to DM Elo Bot and retry; scout images and links are never posted in the match thread.
  Participants, including managers, can only scout and forward the opponent's bases, including Helper
  assignments. Non-playing LVL1 managers can select either player's attacking view. Each view follows
  that player's schedule. Automatic Helper selection ranks unexpired Excellent bases with at least six recorded defenses
  for each district. It uses the best half, rounded up, by lowest average stars and then lowest average
  destruction, both to two decimals. Equal scores are ordered by link. Each automatically assigned link
  can appear only once across the Final. Used links still count toward the cutoff. When the best half has
  no eligible link, the slot stays open. Player submissions do not count toward the one-use limit.
  A manual abort pauses scouting for both live players or the aborted war side. If you reschedule,
  scouting reopens 30 minutes before the new time and uses any saved scout images. Helper rollbacks
  keep the scouting window.
- `/final match forfeit` (helpers and managers) takes the forfeiting player and finds their unfinished pairing. The staff member enters
  a reason and confirms that the opponent advances. Any bets on the forfeited match are refunded.
- **Stream Link** (message command, helpers and managers) on a Final match post in the Final channel opens a
  one-field form prefilled with the saved link. A link adds a Watch link button beside Spectate; an empty field
  removes it. Discord shows link buttons in grey, so its red YouTube icon comes from the `youtube` application emoji.
  The link is saved on the match, so Watch survives the match ending (Spectate goes, Watch stays as the VOD),
  restarts and repairs, and appears on the bracket's "🔍 View a match" result card. Thread cleanup saves the
  latest link with the result, so the card can still show Watch if the announcement is deleted. Older results
  can use the link from their public result post. Clearing a match post's controls keeps its link buttons.
- Final match management is LVL2 (helpers and managers): hosting, results and corrections, forfeits, and Helper
  runs including district replays. Final administration stays LVL1: start, roster, bracket, rounds, scouting either side, predictions,
  betting, recover, end, cancel and the dashboard.
- A Final match thread has only Submit Result. Its opening embed links to `/match base submit` and
  `/match base scout`, and asks players to submit bases at least 30 minutes before their match. Players
  agree on a live match time, with war-style matches available in the quarterfinals and semifinals if
  needed. An older Submit Bases button on a Final thread points players to `/match base submit`.
  A player who mentions the staff role in their match thread adds it to the hosting queue.
  A scheduled live match appears once with both players and its shared time. War schedules list each side separately.
- Leave `clan` blank on `/match autostart` (with `player` for war-style) to use an available Helper clan with
  enough base slots. Autostart prefers an eligible scheduled host clan and uses the clan that holds ready
  stored bases or already hosts a district rerun when applicable. Manual starts require a clan.
- Final hosting: `/match autostart` (with `player` for war-style) runs one sequential Helper job for all seven
  districts unless `sequential:False` or `district:` is given. Live `attacks_first` posts that player's
  challenge first each cycle; blank posts both together. Unsubmitted districts get Excellent library bases.
  Final hosting can start without a schedule, including after a manual abort. Open predictions and a
  conflicting live or war format prevent a start before bases are drawn or Helper is asked. `/self` hosting
  is refused for Finals.
- Schedule commands require a future time. In a match thread, **Match Schedule** and **Match War Schedule**
  under a message's Apps menu use its first future Discord timestamp. The war action schedules the
  author’s side and requires the author to be a player in the match.
- Scheduled thread posts show **Set the host clan**, **Host**, **Start Match**, and **Abort**; a scheduled war
  side also shows **Store Result**, which only staff who are not playing may use, for a side played outside the
  bot. **Start Match** starts Helper hosting immediately in the selected clan and uses ready stored bases when
  available. Finals start sequentially. The same post shows **Match Started** and **Store Result** after hosting
  starts. Staff who are not playing may set the host clan on any side, as the host may.
- A non-Final opening post has a "📥 Store a player's result" select above **Submit Result**. Staff who are not
  playing pick a player to open that side's Store Result form, for a war played without a bot schedule or start.
  Every Store Result form, a Final side's included, accepts partial results: blank lines leave districts empty.
  When a completed side's match message could not be marked ended, the scores-saved reply adds an
  `IMPORTANT_EMOJI` note; storing the same result again retries the edit.
- `/match base store` and `/match base autostore` take `player:` Player 1, Player 2 or Both and an optional
  `clan:`; storage does not depend on whether the match is war-style or live. **Both** reserves Slot 1 for Player 1
  and Slot 2 for Player 2 in one clan. Without `clan:`, storage prefers the scheduled host clan. A scheduled side's
  host clan follows the clan holding its bases, so **Start Match** starts there, and **Set the host clan** refuses
  other clans. Storage is refused once that side has started; a schedule alone does not count.
- A failed stored-base action says why, in Helper's words when Helper gave a reason. Undo always releases the
  slot; when Helper could not remove the bases, the reply starts with `IMPORTANT_EMOJI` and names the clan and
  slot to clear in game.
- Raid auto-store handles scheduled matches first, earliest first, stores a scheduled live match as a pair, and
  lets scheduled sides use the two slots it otherwise keeps free for helpers. The Thursday raid reminder skips Finals.
  The run log shows its title once and continues in description-only embeds when it needs more room.
- The sequential progress message (`**QF4 · Sequential Hosting**`) has no fields: a status line with the
  current phase and `updated` with a relative timestamp, followed by one row per district. It is edited only
  when its content changes, so the timestamp is the last change, not the last Helper check
  (`Helper status unavailable · since …` while checks fail). A row shows when a challenge
  was sent, an attack finished, or scores were stored. Until scores are stored, a row shows Helper's live
  values per player, in match order without P1/P2 labels: `1🗡️ 35%` (attacks so far, latest destruction) while
  attacks come in, then
  `2⭐ 73%` once Helper verifies the score.
  Job IDs and run details stay in `/match helper status`.
- Continue opens a private district picker with the first unfinished district selected. Starting later
  leaves earlier unfinished districts available for another run.
- Helpers and managers can select any districts with **Replay** on the latest closed Helper run before the Final
  result is submitted. Replay uses the original layouts and preserves saved scores until Helper verifies
  their replacements. Live scores are replaced together for each district. War replay updates only the
  selected side. **Submit Result** confirmation waits for the replay to finish. Open a fresh preview after
  scores change.
- Cancel Final and End Final ask for confirmation. Cancellation offers optional match thread deletion;
  cancellation itself retains stored-base reservations. Confirmed Discord thread deletion releases them
  through the existing deletion listener. The public bracket (including its Predictions field) and markets reflect closure.
