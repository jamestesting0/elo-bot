# Database maintenance

## Base-link uniqueness

Some EloBot databases were provisioned without the declared unique index on
`base_layouts.link`. Existing deployments may already have it. Before changing
anything, take a tested backup and verify the exact MongoDB endpoint and database.
Run the preflight with a read-only identity and the connection string in the
`MONGO_DB_URL` environment variable (including the deployment's TLS options).
It does not load a `.env` file.

```sh
python scripts/check_base_link_index.py --database elo_bot
# Use --database elo_beta to preflight beta.
```

The script reports whether the startup `server_state` singleton exists. It does not
create or repair it. Interpret the index field as follows:

- `present`: an unconditional unique link index already exists; do not recreate it.
- `missing`: both advisory scans passed and this run did not create an index.
- `invalid_links`, `duplicate_links`, `conflicting_index`, or
  `unsupported_collection_collation`: stop and reconcile the data or index definitions
  with the database owner. The tool deliberately does not disclose values or modify records.
- `not_verified`: the command could not verify the index. Check the deployment's
  database logs/connection and run the preflight again. A network failure may mean
  a requested build actually committed.

If preflight passes and the database owner approves, stop base writes for the
maintenance window, use an identity with index creation permission, and rerun
with explicit apply. MongoDB still rejects concurrent duplicates during the index build;
the preflight is not a write lock.

```sh
python scripts/check_base_link_index.py --database elo_bot --apply
python scripts/check_base_link_index.py --database elo_bot
```

The only possible write is creating the unique index when it is absent. No index
is dropped or converted. If a build fails, do not delete data or disable
constraints to pass the check.

## Impossible base records

Each base record starts with `[attacker, stars, destruction]`. Newer rows add the attack time and
linked results append a fifth [defense key](base-elo.md). Preserve these fields, the frozen `elo_seed`,
ordered `tier_history` and assignment/result `tier_revision` during repairs. Reordering or trimming
the transitions breaks the association between defenses and tier placements. Score entry
now accepts only 0–3 stars and 0–100% destruction, but older records can hold impossible values
(for example 86 stars), which inflate a base's Average Stars and its performance rank. The report
lists each affected base with the record's position and its stars and destruction, without attacker IDs:

```sh
python scripts/repair_base_records.py --database elo_bot
```

After a tested backup, remove the reported records. A base whose records changed during the run is
left unchanged and listed under `changed_during_run`; run the command again for it.

```sh
python scripts/repair_base_records.py --database elo_bot --apply
python scripts/repair_base_records.py --database elo_bot
```

Only records with impossible values are removed. Valid records, including old ones without an attack
time, stay.

The report also lists recorded-match district scores outside that range under `recorded_match_scores`
(match ID, player 1 or 2, district and values). They feed the Hitrate boards and `/player hitrates`, but they
also produced Elo changes, so the script never edits them; correct them by hand with the match's result.
