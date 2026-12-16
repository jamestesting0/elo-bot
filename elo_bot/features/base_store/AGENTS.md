# Stored-base reservations

Stored bases are Clan Capital layouts a participant pre-stores in a resource clan slot before a match starts.
This package owns the reservation records on `Match.participants[i].base_store`, the slot accounting per clan,
the success/control messages, and raid-weekend auto-storage.

| Concern | Module |
|---|---|
| Reserve a slot (shared lock `BASE_STORE_RESERVATION_LOCK`) | `preparation.py` |
| Store, clear, sync and release slots | `storage.py`, `slots.py`, `repository.py` |
| Success embeds, controls, retirement | `presentation.py`, `publication.py`, `messages.py`, `controls.py` |
| Live-match stored bases | `live*.py` |
| `/self` stored bases | `self_service.py` |
| Raid weekend auto-store | `raid_policy.py`, `raid_task.py` |
| Start of a match on stored bases | `start.py` |
| Scheduled host clan follows the stored bases' clan | `schedule_clan.py` |
| Wrappers the match extension calls (test patch seam) | `match_adapters.py` |

## Reservation lifecycle

Release an established stored-base slot reservation only for these reasons:

1. **Undo:** the exact reservation is undone. Helper is asked to remove the bases first; if Helper refuses, fails
   or cannot be reached, the slot is released anyway and the reply names the clan and slot to clear in game.
   Only a declined Helper queue prompt stops Undo.
2. **Completed match:** both participants' complete results and all required record, player, base, and Helper bookkeeping are durably stored.
3. **Raid weekend end:** release reservations covered by the expired weekend, preserving any newer storage.
4. **Confirmed match-channel deletion:** release all reservations belonging to the deleted channel, even if pending operation records must remain for recovery.
5. **Refused storage:** when Helper refuses the store job (a 400 or a busy 409), nothing was stored, so the
   attempt releases the slots it reserved and shows Helper's reason. A pair is released only when its first job
   is refused; later failures keep the reservation with Undo.

- Starting a match does not release stored-base slots. A failed or cancelled Start Match attempt must retain them. Abort, autowin alone, one participant's results, and base submission alone are not release conditions either.
- Use the shared reservation lock and release helpers. Recheck current state under the lock and condition writes on the exact reservation/operation identity so stale callbacks, retries, and cleanup cannot overwrite newer state.
- Confirm channel deletion from its deletion event or an authoritative Discord NotFound response. Cache absence, a missing cached parent, Forbidden, or a transient HTTP error does not establish deletion. A failed deletion attempt must retain reservations.
- After a release, reconcile clan slot availability and retire any surviving stored-base success message and controls. Deleted channels need no message edit. If retirement fails, record the failure for recovery rather than silently accepting a misleading message.
- Keep pending-operation recovery separate from reservation occupancy: retaining an operation record after confirmed channel deletion must not keep that channel's slots occupied.

## Command & raid auto-store rules

- `/match base store` and `/match base autostore` take `player:` (`Player 1`, `Player 2`, or `Both`) and optional `clan:`, regardless of whether the match is live or war-style. **Both** reserves Slot 1 for Player 1 and Slot 2 for Player 2 in one clan.
- Without `clan:`, storage prefers the scheduled host clan. A scheduled side's host clan follows the clan holding its stored bases (`Start Match` starts there; `Set the host clan` refuses other clans). Storage is refused once that side has started (a schedule alone does not count).
- A failed stored-base action states why (using Helper's reason when given).
- Raid auto-store processes scheduled matches first (earliest first), stores a scheduled live match as a pair, and lets scheduled sides use the two slots otherwise held free for helpers. The Thursday raid reminder skips Finals. The run log shows its title once and continues in description-only embeds if needed.
