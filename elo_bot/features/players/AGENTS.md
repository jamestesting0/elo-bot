# Players & Leaderboards (`elo_bot/features/players`, `elo_bot/features/leaderboards`)

Owns player profiles, match history, `/player settings`, and ranked/prediction leaderboards.

## Player commands

- `/player profile`, `/player hitrates`, and `/player matches` default to the caller (`user` switches target; match ID autocomplete follows the selected player).
- `/player profile` description lists `**Elo:**`, `**Highest Elo:**`, `**League:**`, `**Rank:**`, and `**Tokens:**`. Statistics show player vs opponent averages side by side (`**Stars:** {avg:.2f}{STAR_EMOJI} - {opp_avg:.2f}{STAR_EMOJI}`); Final profiles use `Avg. Stars` and `Avg. Destruction`. Recent Matches lists `vs. {opponent} ({elo change}) {relative time}` then both scores; Final history shows the current official result once per match.

## `/player settings` (`preferences.py`)

- Private Components V2 card: `## Player Settings`, setting summaries, **District Presets** (one menu per slot; Wizard Valley and Capital Peak render their fallback menu directly below their slot), **Blocked Challengers** with pager, and `v2_footer_text()`.
- Below the card: autoqueue select, blocked-users select, and toggle buttons.
- The blocked-users select mutates **only** the currently displayed page (unresolved IDs stay blocked and are never preselected/unblocked). A stale panel drawn before another change redraws instead of applying.

## Leaderboards (`elo_bot/features/leaderboards`)

- Prediction leaderboards rank by accuracy then correct picks, using compact rows (``🥇 **@Dominik** `0/1` → `0.00%` ``).
- Label cached leaderboard results when player-history refresh fails (bot retries automatically); the 🔄 refresh button never claims cached results are up to date and preserves the selected leaderboard option.
