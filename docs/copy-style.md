# Writing bot messages

Lead with the outcome, choice, or next action. Keep everything needed to understand a match, pick a stake, diagnose a failure, or recover unfinished work. Cut filler, generic praise, repeated explanations, internal jargon (*provisioning, node, logical round* → *creating a match thread, match, round*), and controls that add no information. Visual layout, emojis, and formatting live in [bot-ui.md](bot-ui.md).

## Recurring system messages

Reuse the exact existing copy instead of inventing variants:

| Situation | Existing message |
|---|---|
| Failed permission check | `You do not have permission to run this command!` (components: `...to interact with this component!`) |
| Cooldown | `Command is on cooldown, you can use it again {relative time}.` |
| Another user's control | `You cannot interact with another user's components.` |
| Stale paginated message | `The paginated message is no longer available.` |
| Clash of Clans unavailable | `Clash of Clans is currently under maintenance.` / `Clash of Clans' API server is having some unexpected issues.` |
| Discord rejected interaction | `Looks like something is wrong with Discord, please try again later.` |
| Unexpected error | Global handler's message with **Report Bug**; never write another |
| DM delivery fallback | `*This message is sent here, because you have disabled direct messages.*` |

## Terminology

- **Elo** capitalized for the rating and system (`Highest Elo`, `starting Elo`; use `Elo` in new copy).
- **Helper** capitalized = the Helper bot/API (``Helper score job `123` has been queued.``); **helper** lowercase = a person with the helper role (`Please contact a helper.`).
- **match-making** (hyphenated) inside queue copy only.
- **cancelled** / **cancelling** (matches stored statuses and Helper jobs).
- Use user-facing object names: match thread, match, round, district, base, clan.

## Capitalization

- **Title Case** for headings and labels: embed titles, field names (`**Base Quality**`), inline stat labels (`Average Stars:`), button labels (`Start Match`), select options and slash choices (`Oldest First`, `All Districts`), modal titles (`Confirm Match`), and text-input labels. Lower-case short articles/conjunctions/prepositions inside labels (`Jump to Page`, `Store Live Match Results`).
- **Sentence case** for sentences and descriptions: replies, embed descriptions, select placeholders (`📊 Select the district type`), option descriptions (`Default`), notes, and slash command/option descriptions (plain text, no trailing period, e.g. `"Show a player's Final result history"`).
- Proper nouns keep their capitals everywhere: Elo, Helper, Discord, districts, clans, players.

## Button labels

Read each button alongside the title, active select, and sibling controls. Drop words the screen already supplies; keep the distinguishing word if omitting it could mislead; use a short noun for buttons that open a view.

| Context | Label | Why |
|---|---|---|
| Decision in Approved or Declined | Undo | Selected category identifies the decision |
| Pending tier change | Approve · Decline | Card already shows the proposed move |
| Base defense history | Defenses | Destination is enough |
| Match card with a thread | Delete Thread | Delete alone could mean deleting the match |

## Editing checklist

- **Shape:** One status emoji + direct sentence; put a required next action after the sentence or a blank line (`{ERROR_EMOJI} This search expired. Run a new search.`). Put scope in the title or one field instead of repeating it on every row.
- **Verbs:** Prefer short concrete verbs (`saved`, `cancelled`, `closed`, `choose`, `submit`). In new copy, write `Base deleted.` instead of `"You have successfully..."` (leave untouched legacy messages alone). Avoid rhetorical questions, routine praise, and `"This isn't about X, it's about Y"` filler.
- **Partial completion & errors:** Never hide a committed write behind a generic `"Something went wrong"`. State what completed, what failed, what did not change (`"Results were not changed."`, `"No Helper storage was requested."`), and the recovery command in backticks.
- **Whole-screen check:** Review title, description, fields, controls, receipts, and errors together for repetition. The project's bold titles and functional emojis ([bot-ui.md](bot-ui.md)) take precedence over generic prose advice.
