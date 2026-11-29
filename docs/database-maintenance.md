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
