# Architecture

EloBot is one Python package, `elo_bot`, started by two identical launchers (`main.py`, `beta.py`). The launcher's
file name picks the deployment (`main` -> `elo_bot`, `beta` -> `elo_beta`).

## Layers

```text
elo_bot.app          startup sequence, client, extension registry, root callbacks, error listeners, backups
   |
elo_bot.extensions   one interactions.py Extension per slash command (decorators, checks, thin handlers)
   |
elo_bot.features     domain logic per feature: queue, matches, results, base_store, hosting, bases, finals, ...
   |
elo_bot.db | elo_bot.discord | elo_bot.integrations
   |        Beanie models   Discord helpers   Helper API, HTTP, files
elo_bot.core         pure logic: Elo, parsing, raid weekend, links, finals vocabulary, match results
   |
elo_bot.config       env settings, Discord IDs, emojis, game tables, presentation constants
```

A layer imports only layers below it. `db`, `discord` and `integrations` are peers and do not import each other.
Extensions never import each other. Both rules are import-linter contracts in `pyproject.toml`, checked in CI
(`lint-imports`). Imports that exist only for type checking are exempt; module-level imports are the rule
(ruff `PLC0415`), except the deferred ML loaders in `elo_bot/features/bases/fingerprints` and `scripts/`.

## Startup

`main.py` -> `elo_bot.app.bootstrap.run(__file__)`: derive `VERSION` and build the client
(`elo_bot.app.client.create_client`, which publishes `elo_bot.discord.runtime.bot`), then in `main()`: log in to the
CoC API, connect MongoDB, `init_beanie` and create the indexes, start the backup tasks (main only), set the shared
bot fields (`coc_client`, `file_locks`, `coc_client_lock`, `match_id_choices`, `builder_names`,
`base_fingerprints`), load `EXTENSIONS` in order, register the root callbacks (`elo_bot.app.root_callbacks`) and
start the client. The order is part of the behavior; change it only deliberately.

## Database copies and restore limits

Main mirrors application collections to `elo_backup1` and `elo_backup2`. These are rolling
copies, not immutable backups or atomic point-in-time snapshots. A sync copies collections
sequentially and can overlap live writes. If it fails, its destination can contain a mix of
old and new data. The sync skips MongoDB system collections and timestamp posts and does not
copy collection/index definitions. A copy cannot supply the required startup singleton if it was absent in the source.

Do not restore directly from a possibly interrupted mirror. For a recoverable restore point,
use a separately verified database snapshot and rehearse recovery into an isolated database.
Check required indexes, the server singleton and cross-collection relationships before
switching over. Routine mirror jobs are not proof that restoration will succeed.

## Where new code goes

| You are adding | Put it in |
|---|---|
| A slash command, subcommand, button, modal or Task | the matching module in `elo_bot/extensions` (a mixin for `/match` and `/base`) |
| A new top-level slash command | a new module in `elo_bot/extensions` plus an entry in `elo_bot/app/extensions.py:EXTENSIONS` |
| Logic a handler needs that touches the database, Discord or Helper | the feature package in `elo_bot/features` |
| Embed/component builders and custom IDs | the feature's `presentation.py`/`ui.py` (or the extension, if only it uses them) |
| Named thresholds and tuning values | the feature's `policy.py`, or `elo_bot/config/game.py` for game-wide tables |
| A Beanie document or embedded model | `elo_bot/db`, registered with its indexes in `elo_bot/app/bootstrap.py` |
| A pure calculation with no I/O | `elo_bot/core` |
| A Discord-wide helper (checks, pagination, edits) | `elo_bot/discord` |
| A deployment ID, emoji or env setting | `elo_bot/config` |

A feature never imports an extension: if two extensions need the same code, it belongs in a feature.

## Extensions as mixin packages

`MatchCommands`, `BaseCommands` and `FinalCommands` are composed from mixins (`elo_bot/extensions/match/*.py`,
`elo_bot/extensions/base/*.py`, `elo_bot/extensions/final/*.py`). interactions.py registers the callbacks it finds on the class with
`inspect.getmembers`, sorted by attribute name, so the split does not change registration. The slash command and
its groups are defined in the package's `groups.py` and bound as class attributes on the composed class and on each
mixin that decorates with them.

## Changing a handler

Effect order is observable (Discord responses, database writes, Helper calls). When splitting a long handler:
extract contiguous statements only; an extracted block containing `return` returns a result the caller re-checks at
the same point; never move an `await` across another `await`, a lock boundary, a `try`/`finally` or a `ctx`
response; keep exception types and messages; pass locals explicitly.

## Season reset

`/season reset` requires a MongoDB replica set or sharded cluster, the same prerequisite as Elo Finals.
One transaction updates live ratings and archives the original ratings; a standalone server is refused before
any ratings change. If the bot says it could not verify a reset, check the latest season archive before issuing
a fresh command. A fresh command is a new reset request, even if it uses the same dates.

## Normal Helper base rotation

Each district and effective tier has a counter in `helper_base_pools`. A replica-set transaction commits the
match slots, layout assignment times, and counter increments together. The counter starts at zero on first use.
Layouts with no rotation history use their latest dated defense, or their catalog creation time if none is known.
Newly admitted public layouts get Fresh priority until they have 10 recorded defenses. Layouts already in the public
catalog when this starts are eligible through Oldest. The attacker's encounter history takes precedence over the
rotation turn. When they have already faced every eligible layout, the picker favors their least recent encounters.

Saved assignments refer to the layout ID and preserve the original link. Renewal retains prior links on the layout.
Existing defense records and completed Final results supply historical exposure. Normal Helper handoffs save the
first attempt time on the assignment and update the attacker's layout history in one transaction before external
delivery. Retries keep that timestamp, including after an uncertain delivery. An assignment removed before its
handoff frees that attacker's active reservation. Historical exposures without recoverable records remain unknown.

Tier approvals from `/base review` update the same live catalog quality as `/base edit`. Saved match slots
keep their assigned quality. Subsequent selections, including unfilled slots and Final eligibility, read
the updated catalog. Review and approval both check open slots in selected districts. Normal matches
keep each side's last eligible choice and the ability to draw two distinct layouts. Until the secondary
slot is set, both possible tiers are checked. For the active Final, re-rank the Excellent pool before
excluding used links. A move is blocked if a slot loses its last choice or fewer open slots can receive
distinct links. These checks do not assign or reserve bases.

Approval rechecks the individual move in a transaction, stores the manager and tier transition in the
layout's operation receipts, and increments `review_revision` for both affected pools. Concurrent
approvals touching the same pool retry against fresh data. Older pool records default to revision zero.
Approvals leave the rotation pick counter alone. Approval, manual edits and re-adding a link use the
same conditional write to append a tier change. The length of that history is the placement revision.
Normal Helper assignments carry it into the permanent district result. Review scores the latest
placement separately from previous placements, including when a base returns to a former tier.

Decline saves the target, manager and timestamp on the layout. Undo clears them. Both increment
the layout's own `review_revision` so older controls cannot overwrite a decision, even after an undo.
Existing layouts default to no `declined_target` and revision zero. No backfill or new index is needed.
A tier change clears the decline in the same write. Declines affect the review's projected supply only.

An approval records `approved_by` on the tier change. Only the latest change can be undone. An older
change without this field qualifies when its tier pair occurs once in the history and exactly one
approval receipt matches. Manual changes and ambiguous receipts never enable Undo. Reversing an approval
checks the current tier, revision, visibility, pool supply and open match slots in the transaction.
It appends a new placement and a separate undo receipt. Existing assignments keep their original
revision, and lifetime records remain available for Elo and Defenses. No backfill is required.

## Elo Information

Initial posts and sticky reposts use `send_static_embed`. Elo Information uses the same date formatter
on publication and refresh. Refresh replaces the two schedule lines in the posted text, preserving
custom notes, section headings and artwork.

Ordinary Elo Information posts register their channel and message IDs in the server singleton's
`elo_information_posts` list. Existing records default to an empty list. On main, if the information
channel has no tracked copy, the bot adopts its latest matching post among the last 100 messages.
Sticky copies use `sticky_messages` directly. Refresh reads their current IDs under the channel's
sticky lock so a concurrent repost cannot redirect an edit to the retired copy.

The hourly UTC check reads the latest archive and current season's non-cancelled Final. A successful
calendar check is cached until the dates change, a reset commits or the process restarts. Discord
edits only replace the schedule. Failed edits retry on the next check, independently of the reset
transaction. The calendar never resets ratings or starts a Final.

## Base Elo

The public leaderboard and `/base view` share a deployment-local snapshot. Fit the public catalog together
before filtering by district or quality. Each layout contributes one result per attacker and season, taking
the first valid dated encounter or the average of undated entries for the unknown period. The review fit
estimates average stars as district baseline + attacker-season effect + layout offset. Base Elo also
fits career skill and calibrates the layout offset using historical forecasts. For new layouts the
frozen tier estimate replaces five neutral observations. Apply one fixed display scale to all
layouts before rounding. Tier changes alone never award points. No player rating enters this fit.
Review verification, supply checks, Helper selection and player leaderboards stay independent.

The snapshot reader checks the catalog and season windows together, excludes pending result revisions and
restores their previous observations until completion. The serialized rebuild runs off the event loop.
On a failed refresh, the last complete snapshot carries a cached timestamp. Missing scores never default
to a public 1,000. See [the data and evaluation guide](base-elo.md).

## Token item activations


Token item activations persist one record per copy. `activation_order` follows the wallet's version counter.
For queued activations, one item per category can be ready or reserved. Finishing or disabling a
copy promotes the oldest waiting copy in the same transaction. Rank Protection still permits one use per season.
Challenge Override issues one independently redeemable code per copy immediately. Issued codes use the armed
state with `active=False`, so they stay available to challenge redemption without occupying an activation slot.
Legacy queued copies still advance through their original slot. Bulk activation commits the inventory deduction
and all unit records together. Each record stores its batch size to reject retries with a changed amount. Older
activation records default to a batch size of one.
At startup, `register_final_indexes` creates the `token_item_head` constraint before dropping the old
`token_active_item_slot` index. Existing activations keep their state and default to order zero. Older releases
cannot read queued activations; return waiting copies to inventory before downgrading.

Match stake offers store the Discord message and offer revision on the stake. The publication task can recover
a sent message by its button IDs before sending again. A button reply checks that binding inside the same
transaction that accepts or closes the offer. Older stake records can omit the message fields.

## Tests

See [the testing guide](testing.md) and [tests/AGENTS.md](../tests/AGENTS.md) for what to test, what not to test,
and how to run focused vs parallel suites.

- Patch a name where the code under test looks it up (its import site), not where it is defined.
- When one name is looked up in several modules, `tests/_patch_sites.patch_sites((...), ...)` installs one shared
  mock at each site; `patch_family(MATCH_MODULE_FAMILY | BASE_MODULE_FAMILY, name, ...)` does it for every module of
  the match or base extension package that binds the name.
- `tests/test_contract_snapshots.py` compares the interaction surface and the persistence contract with
  `tests/snapshots/`. After an intended change run `python -m tests._contract_snapshots --update` and review the diff.
- `docs/commands.md` maps every command, component, modal, listener and Task to its code; regenerate it with
  `python scripts/commands_index.py` (a unit test fails while it is stale).
- `.github/workflows/python-tests.yml` filters CI by changed files: docs/static-asset edits run only lightweight checks
  and skip MongoDB integration shards.

## Known follow-ups

- Package-level dependency cycles remain between some feature packages (`base_store` and `hosting`, `matches` and
  `queue`); modules themselves are acyclic. Moving the shared modules would allow an `acyclic_siblings` contract.
- The longest handlers (`challenge_send`, `_start_war`, `_publish_match_results_locked`, `_start_live`,
  `match_autowin`, `match_base_submit`) are candidates for extraction into feature services under the rules above.

### Confirmed thread deletion

A thread deletion event, successful deletion request, or authoritative Discord NotFound can release stored
slots. The same recovery path keeps unfinished results on their Match and writes a small cleanup record
before attempting any Match deletion. Clan and Helper-task cleanup only run after the guarded deletion;
those effects retry even if the Match is gone. Helper cancellation is outside the shared reservation lock.
If Helper's job ID was never confirmed, cleanup closes the run without contacting Helper, like **Discard** in
`/match helper recover`, and records that Helper may still be hosting. Helper refuses a new job in a clan
that still has an open one.
