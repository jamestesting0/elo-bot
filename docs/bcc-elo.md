# Better Clan Capital and the beta bot

Use one beta bot process and a transaction-capable MongoDB replica set. Keep
`BETA_SYNC_FROM_MAIN` off. Start the updated bot before enabling game admission.
The game only uses `elo_beta`. It matches game clients with game clients.
Discord queue entries still require Discord confirmation and a Clash tag.

The bot marks the existing `server_state/server` document with `bcc_protocol = 1`.
While Discord holds its queue lock it writes a majority-acknowledged unique
`bcc_busy` owner. The game checks that field and increments `bcc_revision` in
every admission and settlement transaction. Only the active beta bot may clear
a stale owner on startup. Stop the old process before starting its replacement.
If the bot crashes while busy, game admissions and result delivery wait until
restart. A game already in progress keeps its original deadlines.

The game owns `bcc_slots.<Discord ID>.ranked` and `.challenge` in this document.
Each entry names the game, opponent and acceptance state. Both applications
check occupancy and opponent conflicts. The bot also guards deregistration and
identity migration in their transactions. Pause admission and drain these
slots before a season reset, database restore or downgrade. Remove the
protocol marker before running a bot without this coordination.

New game registrations store an empty Clash tag and `bcc_registered`. The usual
player registration command fills in the validated tag without changing the
rating, wallet or match links. The game records its send cooldown in
`players.bcc_last_sent`. A missing `recorded_matches.bcc_forfeit` means false,
so existing results require no backfill. Forfeits grant no activity credit.
New ratings use each district's own destruction in the points calculation.
No past rating or result is recalculated by this change.

Game admission sets `players.bcc_first_entry` atomically on the first ranked
search or accepted challenge. Cancelling a search keeps that marker. A stale
Discord registration menu also checks the marker when updating a beta rating.

The game derives Clan House milestones from the existing `highest_elo` field
when reading the player, including players who have never joined a BCC match.
In beta, changing the starting choice preserves the maximum already reached.
Neither the new game tag nor a loss resets that field. The game stores an
explicit house selection separately from the player's rating.
