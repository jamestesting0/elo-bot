# Discord QA for matchmaking and Finals

Do not treat a workflow as a list of unrelated slash commands. Read the current code, build its dependency graph, and execute the real path into the state being tested. For every step record: actor/role, prerequisite state, actual command/control, expected writes, expected response/destination, and the signal that permits the next step.

For a queue-to-match-to-helper scenario, start with this map in the current checkout and recheck it when code changes:

| Concern | Code to read |
|---|---|
| Queue eligibility, tier selection, district picker | `elo_bot/extensions/match/queue.py`: `match_queue`, `_send_queue_district_picker`, `queued_district_action`; `elo_bot/features/queue/matching.py`: `queue_player` |
| Opponent selection and durable match creation | `elo_bot/features/queue/matching.py`: `find_opponent`, `match_with_best_queue`; `elo_bot/features/matches/lifecycle.py`: `initiate_match` |
| Participant confirmation and private thread publication | `elo_bot/extensions/match/lifecycle.py`: `_match_confirm_button`, `_confirm_match_participant`; `elo_bot/features/matches/lifecycle.py`: `confirm_match` |
| Helper/host authorization and stale control checks | `elo_bot/extensions/match/hosting.py`: `host_match_button`; `elo_bot/features/matches/controls.py`: `check_match_control`, `update_match_control` |
| Stored bases, live start, results and cleanup | `elo_bot/extensions/match/base_store.py`: `match_base_store`; helper stored-start/Undo callbacks; `elo_bot/extensions/match/hosting.py`: `match_start`; result finalization in `elo_bot/features/results/` and shared reservation helpers in `elo_bot/features/base_store/` |
| Viewing/toggling the queue | `elo_bot/extensions/queue.py` |
| Persistence contracts | `elo_bot/db/` models used by the handlers, and their shared writer/reconciliation functions |

`docs/commands.md` in the checkout maps every command, callback and task to its handler; use it to find a flow that is not listed here.

Read the relevant decorators, checks, shared preflight, callback body, and existing regression tests. A command's description or visible button label does not establish its permission rules or persistence behavior. Helper commands do not all have identical authorization.

## Behaviors traced in the current checkout

These are source-derived checkpoints, not live test results. Re-read the named functions after code changes:

| Source | Actual branch to account for |
|---|---|
| `queue_player` | Checks blacklist, disabled queue, registration, duplicate membership, and occupied state before matching. Existing mixed-tier candidates are checked with a 200 Elo window. If still unmatched and the bot ID differs from production `BOT_ID`, the beta branch saves the player into the mixed queue and returns `BETA_QUEUED`. |
| `find_opponent` | Rejects self and incompatible Elo; repeat-opponent restrictions have a mixed-tier exception. Occupied queued candidates are removed from that queue. Two logged-in accounts alone do not guarantee a match. |
| `queued_district_action` | Binds controls to owner ID and queue attempt ID. Before matching, district changes clear selection confirmation; Confirm validates all three and saves confirmation. After matching, the same attempt can resolve to the created match; after a thread exists these queue controls are retired. |
| `initiate_match` | Inserts `Match` before calling the matched-queue removal callback. Presets or a confirmed queue selection can make participants already confirmed. Each participant receives a DM; Forbidden delivery falls back to `COMMAND_CHANNEL`. If both are already confirmed, `confirm_match` is called immediately. |
| `_confirm_match_participant` | Saves that participant's confirmation first. With only one confirmed it waits; with both it calls `confirm_match`. In the November 2 live test, the DM update accessed `ctx.guild` and raised before the thread call; the confirmation remained saved and the user saw an unexpected-error response. The automatic confirmation sweep later published the thread. Inspect current state and logs rather than clicking Confirm repeatedly or assuming immediate publication. |
| `confirm_match` | Ordinary matches use `MATCH_CHANNEL` as the parent for a private thread. It saves the thread/district state, publishes/binds/pins the announcement, and returns the thread ID. The initial announcement has Submit Result; it is not the message that produces a Host button. |
| `match_war_schedule` | `/match war schedule` requires `LVL2_ROLES`, a valid match thread, and an accepted timestamp. It writes `is_war=True`, the selected side's time, and an empty host, appends a helper task, then publishes the side message with Host/Store Result/Abort and clan selection. |
| `host_match_button` | Operates on a current side message bound by `old_msgs[player]`. It checks `STAFF_ROLE`, `SEN_ROLE`, `MODERATOR_ROLE`, or `ADMIN_ROLE`, rejects the targeted player's own hosting and ended sides, conditionally writes `hosts[player]`, and publishes the updated message. This is not the same permission set as every `LVL2_ROLES` command. |
| `match_base_store` / `match_base_autostore` | Both resolve the match from the current thread, but their participant checks differ. Manual store rejects either participant except the bot owner; autostore has an opposing-side/LVL2 exception. Do not copy the expectation from one command onto the other. |
| `match_start` / `_start_live` | `/match start` requires `LVL2_ROLES`. Preflight rejects missing/finished matches, existing start/host state, and participating hosts except the bot owner; fetches the linked CoC accounts and rejects town halls >=6; checks scout data when requested, clan availability, and available stored slots. Raid-weekend special handling is additionally conditional on the production bot ID. |

Check the current category of both `COMMAND_CHANNEL` and `MATCH_CHANNEL` in
`elo_bot/config/ids.py` before each beta session. A slash command can also send DMs,
post fallbacks, create threads or trigger dashboard and scheduled work. Verify
each destination. Use designated test clans for `/match war start` and `/match start`,
even when the automatic Helper job is disabled.

## Final tournament setup and routing

| Step | Actual behavior |
|---|---|
| `/final start season:<number>` | Manager-only; opens registration for one existing, uniquely mapped completed season. Omitting `season` selects the latest completed archive. An active Final or an existing edition for that season blocks creation. |
| `/final add player:<user> nickname:<label>` | Adds an already registered beta player, up to eight entrants. Use a labelled QA nickname for a test roster. |
| Bracket setup | Seeds, byes and pairing go through the current `/final bracket` controls before a round is ready. |
| `/final round create` | Checks readiness only; does not create threads. |
| `/final round start` | Creates or resumes private match threads; does not start hosting. An entrant's unfinished match blocks provisioning. |

`elo_bot/extensions/final/setup.py:final_start` passes `FINAL_CHANNEL` into `elo_bot/features/finals/lifecycle.py:start_final`, which persists it as `EloFinal.channel_id`; `elo_bot/features/finals/matches.py:prepare_match` copies it to `Match.routing_channel_id`, and `confirm_match` creates a Final match's private thread there. Ordinary matches use `MATCH_CHANNEL`. The command's input channel never decides the thread's parent. Existing editions keep their captured `channel_id`, so changing the constant does not reroute them; brackets, betting announcements and result fallbacks use that captured channel too. Resolve its current name and category before the run.

For a retained owner-testing tournament, first verify a qualifying completed archive and no conflicting active edition in `elo_beta`; a second `/final start` conflicts with an existing one. Record the created edition and label its roster and evidence. Do not manufacture a completed production season or cancel someone else's Final to satisfy setup; if no qualifying archive exists, report that blocker before seeding anything.

Use a bettor outside the selected match: a manager who is also a participant must be denied betting on that match. Useful Final scenarios: bracket setup (saved bracket and rendered attachment agree), predictions (draft, Back/Next, review, submit, closure rejecting later submissions), betting (`/final betting announce`, a nonparticipant confirming, editing and cancelling a stake with wallet, ledger and pool agreeing), and results (seven score lines per player, ephemeral preview, Cancel unchanged, Confirm once, manager correction repairing dependent state).

`tests/integration/_final_fixture.py` creates and drops disposable `elo_final_it_*` databases with synthetic users; it is not a setup script for live `elo_beta`. It needs a loopback MongoDB replica set started as in the checkout's CI workflow:

```bash
FINAL_TEST_MONGO_URI='mongodb://127.0.0.1:27018/?replicaSet=elo-final-it&directConnection=true' \
  .venv/bin/python -m pytest tests/integration -k final
```

Missing MongoDB, zero collected tests or a skipped suite is not a passing gate.

## Example: two participants queue, create a match, then a helper acts

1. **Choose distinct actors.** Use A and B as the two participants. A positive helper/host test needs a separate nonparticipant C with the code-required roles; assigning a helper role to A does not make A eligible to host their own match. Add an unprivileged actor only where a distinct negative case requires it. Record actual roles and IDs, not assumed historical account labels.
2. **Check prerequisites from code.** A/B must have valid beta `Player` records, be eligible for the enabled queue, not be blacklisted or occupied, and meet opponent-selection rules. Inspect existing queue entries so the fixture does not match unrelated people. Use controlled, compatible beta Elo values and district preferences; do not broaden matchmaking rules to force the test.
3. **Queue A through Discord.** In the approved test channel, select Elo Beta's `/match queue`. Inspect its private result and district-selection controls as A. Verify the persisted queue membership, attempt/selection identity, and no duplicate membership. The inspected beta path adds an unmatched player to the mixed queue for instant matching; do not wait the production queue's advertised hours.
4. **Complete A's intended district choices.** Read and use the current picker. Track whether choices are confirmed/locked before matching. Do not assume default preferences always leave the match unconfirmed: `initiate_match` can derive confirmation from presets or a confirmed queue selection.
5. **Queue B through Discord.** Switch accounts, verify B, use Elo Beta's `/match queue`, and inspect the actual outcome. Observe the expected `Match` creation and removal of matched queue entries. Record one match token and its two participant IDs. If matching fails, investigate queue/tier/Elo/occupancy/history preconditions and logs before clicking again. Do not insert a finished match directly and call the queue path tested.
6. **Inspect each participant's actual match UI.** Follow only the test match's own DM/announcement/control context. DMs may be unavailable for a test account; inspect the current publication/fallback code and report that path honestly. Select any missing districts and confirm as the owning participant. Check the first participant's saved confirmation, then the second's, rather than assuming a confirmation embed means both are done.
7. **Verify creation/publication once.** Check the same durable match token, both confirmation states, created private thread ID, bound announcement message, and participant access. Match data may commit before publication completes; report incomplete publication rather than creating another match. Before entering or acting in the new thread, verify its parent is within the authorized testing scope. The parent for ordinary matches comes from routing such as `MATCH_CHANNEL`; launching commands in the test channel alone does not establish safe output routing.
8. **Test participant behavior.** As A and B, use the controls intended for them and inspect each private response with its owning account. Test a foreign/stale control where applicable and verify no unauthorized state change. Preserve the match token, selected districts, and relevant message IDs across account switches.
9. **Select the helper branch before changing its prerequisites.** The new match announcement does not have a Host button. Use a fresh owned match for each incompatible branch below; in particular, scheduling a war side sets `is_war` and a start time, so do not then treat that fixture as an untouched live-start match.
10. **Exercise the actual branch as C.**
    - **Scheduled war-side/host-claim test:** as an account with `LVL2_ROLES`, run Elo Beta's `/match war schedule` with the current player selector and a valid controlled timestamp in the match thread. Verify the side's saved time, war flag, empty host, helper task, and published side message. Only then click that message's Host button as the eligible helper, verify `hosts[player]` and the rendered host field, and exercise stale/ended/permission/targeted-player denials on appropriate fixtures. Read the current scheduling tasks so the fixture timestamp does not trigger unplanned remote work.
    - **Manual war-start test:** as an eligible nonparticipant, invoke Elo Beta's `/match war start` in the exact match thread with the intended player and designated test clan. Verify `is_war`, the selected side's time, host, clan and bound message, the clan's beta availability record, and the published controls. This manual command is not an automatic Helper hosting job.
    - **Manual live-start test:** on a fresh confirmed match, invoke Elo Beta's `/match start` as a permitted nonparticipant C with the designated test clan and scout option. Satisfy and observe the actual CoC account, town-hall, scout, clan, slot, and match-state preflight. Do not first claim a war-side host and assume `/match start` will still pass its empty-host/time gate.
    - **Stored-base test:** invoke Elo Beta's `/match base store` with the actual player/clan/slot selectors in the match thread, then verify the reservation and publication. If the issue is `/match base autostore`, test that distinct handler and its different participant/role rules rather than substituting manual store. Test its Start/Undo controls only after their required storage state exists.
    - Keep external Helper API, linked CoC accounts, and hosting clans on designated test resources. If those resources are missing, mark the affected branch unverified; do not fabricate a success or use real users' clans.
11. **Follow through to the reported failure.** Continue the relevant base, start, result, retry, or Undo path, preserving the real state created by earlier steps. Verify both user-visible outcomes and required match/player/base/helper bookkeeping. Keep stored-slot reservations until a valid lifecycle release condition holds; Start, Abort, autowin alone, or one participant's result is not a reason to clear them.
12. **Check recovery, then finish the fixture.** Use separate owned fixtures for cancellation versus successful completion when one path would destroy another's prerequisites. Verify stale/duplicate callbacks do not create duplicate matches, host assignments, results, or releases. Record cleanup and any autoqueue preference of the test participants; do not leave them unintentionally queued or remove unrelated queue entries.

The same method applies to other difficult flows: derive prerequisites and role boundaries from their real writers/callbacks, exercise the transitions through Discord, observe the matching durable state, and carry the scenario through its actual failure/recovery branch. Seeded state, mocks, or role bypasses cannot replace an untested transition.
