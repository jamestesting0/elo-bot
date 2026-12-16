# Bot UI conventions

Read this before changing anything users see: messages, embeds, Components V2 cards, buttons, selects, modals, DMs, or thread names. Compare against the closest existing screen and reuse its helpers. Wording and tone live in [copy-style.md](copy-style.md); feature-specific layouts live in each package's `AGENTS.md`.

## Shared UI helpers and assets

| Location | Owns |
|---|---|
| [elo_bot/config/presentation.py](../elo_bot/config/presentation.py) | `EMBED_COLORS`, `RED_COLOR`, `GREEN_COLOR`, `FOOTER_TEXT`, `ASSETS_URL`, link prefixes, `ORDINAL_REPRESENTATIONS`, `LB_ENTRIES_PER_PAGE`, leaderboard options |
| [elo_bot/config/emojis.py](../elo_bot/config/emojis.py) | Custom application emojis and rank, quality, town hall, and league emoji tables |
| [elo_bot/discord/pagination.py](../elo_bot/discord/pagination.py) | `build_page_button`, `build_page_jump_modal`, `parse_page_number`, `clamp_page` |
| [elo_bot/discord/mentions.py](../elo_bot/discord/mentions.py) | `mention_user` |
| [elo_bot/discord/embeds.py](../elo_bot/discord/embeds.py), [message_edits.py](../elo_bot/discord/message_edits.py), [channel_edits.py](../elo_bot/discord/channel_edits.py) | `embed_color`, `footer_image`, `v2_footer_text`, `add_line_fields`, `embed_edit_payload`, rate-limited edits, thread-name edits |
| `elo_bot/features/<feature>/presentation.py`, `ui.py` | Feature-owned embed and component builders |
| `assets/embeds/*.md`, `assets/tips/*.json` | Runtime copy read by `/embed` and match publication tips |

Never hard-code a color, footer, emoji ID, or image URL that already has a constant.

**Application emoji sync:** Sources live in `assets/emojis/` with catalog `application_sources.json`; startup reads main/beta IDs from `application_ids.json`. After an approved icon addition, run `venv/bin/python scripts/sync_application_emojis.py beta`, verify, then run for `main`.

## Message formats and emojis

- **Action responses** (confirmations, refusals, errors, queued jobs): plain text starting with one status emoji, never an embed (`f"{ERROR_EMOJI} You are not the host of this match."`).
- **Displays** (profiles, leaderboards, announcements, bases, panels): either a **Classic Embed** or a **Components V2 card** (`ContainerComponent`, used for interactive multi-part panels such as `/player settings`, `/base view`, `/base review`, and round betting boards).

| Emoji | Use |
|---|---|
| `SUCCESS_EMOJI` | Action completed and required durable state is committed |
| `ERROR_EMOJI` | Rejection, failure, or expired control; nothing changed unless stated |
| `IMPORTANT_EMOJI` | Attention required: cancellations, reminders, partial completion and what remains |
| `LOADING_EMOJI` | Queued or running work (usually a Helper or extraction job with ID in backticks) |
| `TICK_EMOJI`, `CROSS_EMOJI` | Icons on Confirm/Accept and Cancel/Reject/Delete Thread buttons |
| `TOKEN_EMOJI` | After every token amount and on betting controls |
| `STAR_EMOJI`, `WIN_EMOJI`, `LOSS_EMOJI` | Plain-text star scores and Elo gains/losses |
| `LIVE_EMOJI` | Animated; live Final match on bracket and dashboard (`Live`) |
| `RANK_EMOJIS`, `RANK_REVERSED_EMOJIS` | Leaderboard top 3 (reversed set for Elo Reversed) |
| `DISTRICT_EMOJI`, `CLAN_EMOJI`, `STAFF_EMOJI`, `GIVEAWAY_EMOJI`, `CLASHING_SWORD_EMOJI` | District lists, clan links, staff actions, giveaways, play actions |
| `BASE_QUALITY_EMOJIS`, `TOWNHALL_EMOJIS`, `LEAGUE_EMOJIS` | Beside the quality, town hall, or league they name |

**Star formatting (embeds and V2):**
- Inside backticks, use Unicode `⭐` in one span (`` `2.61⭐ 95.14%` ``, `` `2.56⭐` ``). Never split a code span to insert a custom emoji.
- Outside backticks, use `STAR_EMOJI` (rate labels like `1{STAR_EMOJI}`, defense logs).

Interpolate shared `PartialEmoji` constants for custom emojis. Neutral views and confirmation prompts carry no success icon.

## Embed and card anatomy

- **Title:**
  - Classic embed: bold, `title="**Tokens**"` (scope after ` · `, e.g. `**{district} Base**`; season-level Final embeds put `Season N Final` above the title via `final_embed()`). Never use markdown headings or small text in classic embeds.
  - Components V2 card: start the first `TextDisplayComponent` with `## Title`, use bold body text for section labels (`**Defenses**`), and omit headings on untitled status cards.
- **Author:** Player and helper views show the person's linked Discord display name and avatar.
- **Color:** `embed_color()` default (including scheduled/rescheduled matches); `GREEN_COLOR` for hosted/live announcements and accepted submissions; `RED_COLOR` for aborted live matches, rejected submissions, and removed bases.
- **Footer:** `FOOTER_TEXT` + `footer_image()` on classic embeds; `v2_footer_text()` as the final `TextDisplayComponent` on V2 cards.
- **Fields & labels:** Leave `inline=False` unless side-by-side layout was explicitly asked for. Bold field names (`**Available Tokens**`); `__**...**__` for section headers inside profiles/instructions. Use `**Label:** value` in profile descriptions/stat blocks and ``Label: `value` `` in count/performance lists.
- **Images:** `set_image(base.image_url)`, `UNAVAILABLE_IMAGE` fallback, `url="attachment://name.png"` for generated images, `ASSETS_URL` for static art. Leave image `description` (alt text) unset on attachments and Media Gallery items to avoid ALT badges.
- **Empty states:** Short placeholder (`No recent matches.`, `No defenses so far`). Omit optional zero-sample stats and avoid repeating empty text; keep meaningful zeroes, coverage context, and error/recovery info.
- **Limits:** Field value 1,024 chars; description 4,096; title 256; select label / autocomplete name 100; 25 autocomplete choices; V2 cards max 40 total components and 4,000 text chars. Use `add_line_fields` (`elo_bot/discord/embeds.py`) to spill long line lists across blank-named continuation fields.

Check desktop and narrow mobile widths. Do not add decorative headings, icons, or buttons just to fill space.

## Text, number, time and link formatting

- **Users & builders:** Use `mention_user(member, user_id, mention_type)` for bold, non-pinging profile links (`display_name=name` for saved names; `include_wishlist_tab=True` in message content, omitted in embeds). Fallbacks: `❌Invalid Player`, `❓Unknown Builder`, `❌Invalid Helper`. Unresolved builders with an ID keep linking to that ID; with no ID, use `mention_user(None, mention_type="Builder")` for display only (never persist it). Ping (`<@id>` / `member.mention`) only when notification is required; pass `AllowedMentions.none()` on bulk posts or `AllowedMentions(users=[...])` for targeted pings.
- **Channels & commands:** `<#channel_id>` for channels; backticks (`` `/player register` ``) or `bot.mention_command(...)` for commands — never bare slash text.
- **Numbers:** Inline code in rows/stat lists; comma separators for counts and tokens (`1,250 {TOKEN_EMOJI}`); **no commas** for player or Base Elo (`` `2134` ``); 2 decimals for averages and percentages (`f"{rate:.2f}%"`, except betting pool share whole % from `pool_shares`); arrow from count to rate (`` `12` → `66.67%` ``); `ORDINAL_REPRESENTATIONS` for ordinals.
- **Times:** Discord timestamps only — `RelativeTime` for ages, countdowns, expiry, cooldowns; `LongDateTime` for schedules and season bounds (match **Time** adds `RelativeTime` on the next line); `LongDate` for whole days; durations as `1h 2m 3s`.
- **Links:** Clans `[Name (#TAG)](share_link)`, in-game players `[name (tag)](share_link)`, base URLs via `format_base_link(url)` (`[Base Link](url)`; district lists use `[District](url)`; editable inputs stay raw; parsers use `extract_base_link`). Wrap profile URLs in `<...>` or send raw link lists with `suppress_embeds=True`.
- **Emphasis:** Bold for the state or quantity that matters (`**cancelled**`); italics for reminders/notes (put supplementary guide notes in separate italic paragraphs; escape literal `\*`).

## Ranked rows

Leaderboards show `LB_ENTRIES_PER_PAGE` (10) rows: rank (`RANK_EMOJIS` / `RANK_REVERSED_EMOJIS` for top 3, `**#4**` after), linked name, value (e.g. ``🥇 **[Dominik](<...>)** `1543` ``). Do not repeat column labels on every row.

- Derived metrics: `` `30` → `2.10⭐ 81.50%` ``; predictions: `` `correct/eligible` → `pct%` ``; tokens: `` `1,250` `` + icon + optional `· Debt: …`.
- Hitrate rankings compare displayed 2-decimal average stars first, then average destruction (`core/performance.py`).

## Components and pagination

### Buttons

Use the shortest clear label (see [button labels](copy-style.md#button-labels)). Hide unavailable buttons when they convey nothing; keep disabled buttons when layout or prerequisites matter (pager arrows). Add a control only when it gives a needed action. Back/Next belong only to multi-step forms, never history arrows. Retire controls (`components=[]`) on completion, cancellation, or expiry, keeping `URL` link buttons intact.

| Purpose | Label | Style | Emoji |
|---|---|---|---|
| Page back / forward | `◀️️` / `▶️` (exact strings) | `PRIMARY` | none |
| Page number & jump | `2/7` via `build_page_button` | `SECONDARY` | none |
| Refresh view | none | `SECONDARY` | `REFRESH_EMOJI` (🔄) |
| Confirm / accept | Confirm, Accept | `SUCCESS` | `TICK_EMOJI` |
| Cancel / reject | Cancel, Reject | `DANGER` | `CROSS_EMOJI` |
| Form steps | Back / Next / Submit | `SECONDARY` / `PRIMARY` / `SUCCESS` | none |
| Match workflow | Submit Bases, Start Match, Host, Store Result, Submit Result, Renew, Play Again | `SECONDARY` | existing (📥, ⚔️, `CLASHING_SWORD_EMOJI`) |
| Destructive / reversing | Undo, Delete, Delete Thread, Abort, Cancel Bet, Report Bug | `DANGER` | `CROSS_EMOJI` on Delete Thread |
| Result tools | Find Similar, Compare, Show Labels, Reveal Opponent, Spectate | `SECONDARY` | 🔍, ↔️, 🏷️, 👀 |
| External links | Clan Link, Open In-game, Watch | `URL` | `CLAN_EMOJI` / `WATCH_EMOJI` |

(`GRAY`/`GREY` are aliases of `SECONDARY`; `RED` is `DANGER`.)

### Selects, modals and state

- `StringSelectMenu` placeholders start with an emoji and name the choice (`"📊 Select the district type"`). Mark the active choice `default=True` (preset district: `✅ {district} (Preset)`). Trim option labels to 100 chars. No confirmation reply when the select already displays the chosen value.
- **Selects always sit above button rows, never below.**
- Modal titles are short noun phrases; use `ShortText` vs `ParagraphText` with format placeholders (`"Format: [stars].[destruction]"`). Use `ModalSelectLabel` for modal selects and convert user/member selections to string IDs before domain/DB calls.
- Custom IDs follow `name|arg|arg` so controls survive restarts by reading state from the custom ID or message.
- Owner-bound controls compare `interaction.user` against `ctx.author`. Single-step state-mutating buttons wrap `ignore_repeated_clicks` outside the acknowledgement decorator; prompt-based buttons do not.

### Pagination

- Pager row: `◀️️` (`PRIMARY`), `build_page_button` (`SECONDARY`, opens **Jump to page** modal via `build_page_jump_modal`), `▶️` (`PRIMARY`). Disable boundary arrows; keep `1/1` clickable on one populated page; remove or disable all three when empty. Read-only counts are allowed only when a separate select jumps to every page (e.g. Final scouting).
- Recompute against live counts: arrows/refresh clamp to the nearest valid page; typed jumps validate against live bounds via `parse_page_number` and send out-of-range errors via `reply_privately` so the original page stays visible.
- Open jump modals immediately after checking access; recheck ownership, permissions, and expiry on submit while preserving filters/sort. Defer DB reads with `defer(edit_origin=True)`. Buttons/selects edit with `ctx.edit_origin(...)`; modals edit with `ctx.edit("@original", ...)`.

## Delivery, editing and errors

- **Editing channel messages:** Always use `edit_channel_message` (never direct `message.edit(...)`; interaction-route `ctx.edit_origin` / `context=` bypass it). Pass `require_confirmation=True` when a Final edit must be confirmed before marking complete. Callbacks waiting on a lock acknowledge first: `@acknowledge_silently` (updates clicked message) or `@acknowledge_privately` (sends private reply). Ephemeral messages edit only via the interaction. Use `embed_edit_payload(embed)` when clearing a description.
- **Visibility:** Errors, confirmations, previews, and personal tools are ephemeral (`await ctx.defer(ephemeral=True)`). Display commands accept `hidden`: profiles and match history default `False`; queue and base listings default `True`. Destructive actions use `confirm_prompt` (Cancel/expiry → `Nothing changed.`).
- **Silent vs receipt replies:** Controls whose result shows on the edited message send no separate receipt. After a deferred update, send refusals/errors via `reply_privately` (using `ctx.send` would overwrite the clicked message). If state saved but the message edit failed, state what was saved.
- **Loading status:** Edit the initial `LOADING_EMOJI` status message with the final outcome (`ctx.edit(message, content=...)`) instead of leaving an unfinished loading reply.
- **DMs:** Try `user.send` first; on `Forbidden`, post in `COMMAND_CHANNEL` with a user ping and `*This message is sent here, because you have disabled direct messages.*` (from a private panel, fall back to a private reply with the same note). Owner DMs/uploads use `silent=True`.
- **Match thread names:** Update only via `schedule_channel_name_edit`: `🟡` waiting/aborted, `🔵` scheduled without both hosts, `🟢` hosts set or live, `🔴` result submitted. Thread names are display-only; decisions read persisted state (`is_match_decided`).
- **Errors:** Let `elo_bot/app/errors.py` handle permissions, cooldowns, CoC outages, Discord Unknown interaction, and unexpected exceptions (**Report Bug**). Raise domain errors (e.g. `FinalError`) for expected failures (`f"{ERROR_EMOJI} {error}"`). Queued Helper jobs show `LOADING_EMOJI` + job ID until Helper confirms completion.

## Visual scenarios

PRs that alter a screen render before/after previews offline via `tests/_visual_<feature>.py` (`SCREENS` mapping unique lowercase keys to builders calling `tests._visual.screen(...)`):

- Build payloads with real builders or mocked handlers (`call=ctx.send.await_args`); never hand-write Discord JSON.
- Use synthetic fixture names, IDs, and images only (renders publish on GitHub). Local uploads go in `files=`; `ASSETS_URL` images resolve from the repo.
- Keep screens deterministic (fixed clock, no randomness; enforced by `test_visual_catalog.py`).
- `where` names command + situation; `title` differentiates states sharing a `where`; pass `invoked={"user": ..., "command": "/..."}` for command replies. Add a screen when changing uncovered UI.
