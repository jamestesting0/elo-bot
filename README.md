# Elo Bot

Elo Bot is a Discord bot for running competitive Clash of Clans Clan Capital matches. It brings matchmaking, ratings, match administration, and base management into the server where players organize their games.

The project combines asynchronous Discord workflows with MongoDB persistence and integrations with the Clash of Clans and Helper APIs. It also includes image-based base search and tools for managing raid weekends and tournament finals.

**Over 7,200 matches played by 377 players across 15 seasons.** *(Last updated: November 4, 2026.)*

<p align="center">
  <img src=".github/images/hall-of-fame.png" alt="Clan Capital Elo System welcome message with the Hall of Fame" width="520">
</p>

<p align="center">
  <img src=".github/images/player-profile.png" alt="Player profile with Elo, league, rank and recent matches" height="460">
  <img src=".github/images/season-stats.png" alt="Season 14 activity and district statistics" height="460">
</p>

<p align="center">
  <img src=".github/images/head-to-head.png" alt="Head-to-head player record with a 5–4 score, district stats and recent matches" width="520">
</p>

Watch Elo matches on our collaboration YouTube channel, [SenFGr](https://www.youtube.com/@SenFGr), and in the [Clan Capital Elo playlist](https://www.youtube.com/playlist?list=PLCBSjHpUFbfGiwqK-xf1R5FdGqrFBf3rk).

## Features

- Matchmaking queues and player challenges, with match channels and result reporting.
- Elo ratings, player profiles, match history, leaderboards, and seasons.
- Base submission, storage, renewal, and image-based search.
- Raid-weekend workflows, match hosting, and Helper integration.
- Finals brackets and predictions, plus staff tools for administration and corrections.

## How it works

The bot uses `interactions.py` for Discord interactions and `coc.py` for Clash of Clans data. MongoDB stores the application state through Beanie models. The entry points initialize the services and load the extensions in `elo_bot/extensions/`. [docs/architecture.md](docs/architecture.md) describes the layers and where code goes; [docs/commands.md](docs/commands.md) maps every command to its handler. [docs/bot-ui.md](docs/bot-ui.md) and [docs/copy-style.md](docs/copy-style.md) set the presentation and message conventions, and [docs/base-fingerprints.md](docs/base-fingerprints.md) covers the base finder.

| Path | Purpose |
| --- | --- |
| `main.py`, `beta.py` | Production and beta entry points (identical launchers) |
| `elo_bot/extensions/` | Discord commands and background workflows |
| `elo_bot/features/` | Domain logic: matchmaking, results, stored bases, hosting, base search, finals |
| `elo_bot/app/`, `elo_bot/config/`, `elo_bot/core/` | Startup, configuration and pure calculations |
| `elo_bot/db/` | Beanie documents and persistence models |
| `elo_bot/discord/`, `elo_bot/integrations/` | Discord helpers, Helper API, downloads |
| `scripts/` | Base-finder setup and diagnostic utilities |
| `tests/` | Automated regression tests |
| `watchdog.py` | Optional supervisor for the production process |

The base finder uses PyTorch, Ultralytics, SAHI, and OpenCV. Its model weights are included under `models/`. The model manifest records that upstream redistribution permission is unresolved; review it before distributing the weights.

## Running locally

This is a deployment-specific bot, not a turnkey Discord application. Running it requires Python 3.12, MongoDB, Discord bot credentials, and Clash of Clans API credentials. Helper-backed workflows also require access to the Helper API.

1. Create a virtual environment and install the dependencies:

   ```bash
   python3.12 -m venv .venv
   source .venv/bin/activate
   python -m pip install -r requirements.txt
   ```

   The dependency list includes machine-learning packages; installation can be substantial and PyTorch wheel selection varies by platform.

2. Copy the environment template and fill in the credentials for the deployment:

   ```bash
   cp .env.example .env
   mkdir -p data temp
   ```

   Use `BOT_MAIN_TOKEN` for the production entry point or `BOT_BETA_TOKEN` for beta. Both use `COC_API_EMAIL`, `COC_API_PASSWORD`, and `MONGO_DB_URL`. Set `HELPER_API_BASE_URL` and `HELPER_API_KEY` for Helper-backed features. Keep `.env` private.

3. Review `elo_bot/config/` (`ids.py`, `emojis.py`) and the command extensions for the existing server's guild, channel, role, emoji, and other deployment-specific IDs. Configure your Discord bot's permissions and intents for your server before starting it.

4. Start the desired deployment:

   ```bash
   python main.py
   # or
   python beta.py
   ```

   Production uses the `elo_bot` database and beta uses `elo_beta`. Both entry points connect to external services; they do not provide an offline mode.

For database index preflight and maintenance, see [Database maintenance](docs/database-maintenance.md).

For base-image search, `scripts/setup_base_finder.py` can download and verify the model specified in `elo_bot/features/bases/fingerprints/model_manifest.json`. Check the model's permission status before using or redistributing it.

## Tests

Run the test suite from the project root:

```bash
python -m unittest discover -v tests
```

For a faster run, `python -m pytest tests --ignore=tests/integration -n auto` runs the same unit tests in parallel
(pytest and pytest-xdist are in `requirements-dev.txt`).

Tests mock external services where appropriate. Running the bot itself requires service credentials and deployment configuration.

### MongoDB integration tests

Use a new disposable loopback MongoDB replica set. The suite writes temporary databases,
drops them on teardown, and enables MongoDB test commands. Never forward this port to a
shared or production server. The example uses host port 27028 to avoid the usual 27017.

```sh
docker run --detach --rm --name elobot-test-mongo \
  --publish 127.0.0.1:27028:27017 mongo:7.0 \
  --replSet rs0 --bind_ip_all --setParameter enableTestCommands=1
until docker exec elobot-test-mongo mongosh --quiet --eval 'db.adminCommand({ping: 1})' >/dev/null 2>&1; do sleep 1; done
docker exec elobot-test-mongo mongosh --quiet --eval \
  'rs.initiate({_id:"rs0",members:[{_id:0,host:"127.0.0.1:27017"}]}); while (!db.hello().isWritablePrimary) sleep(500)'
FINAL_TEST_MONGO_URI='mongodb://127.0.0.1:27028/?replicaSet=rs0' \
INTEGRATION_MONGO_URI='mongodb://127.0.0.1:27028/?replicaSet=rs0' \
  python -m unittest discover -s tests/integration -v
docker stop elobot-test-mongo
```

To run the integration suite in parallel, start one such replica set per pytest-xdist worker on consecutive host
ports and pass the first port in the URIs: worker `gwN` uses port + N, because MongoDB failpoints are server-wide
(see `tests/integration/conftest.py`). For example, with replica sets on 27028–27031:
`python -m pytest tests/integration -n 4`. CI also splits the suite into two jobs with `--shard 1/2` and `--shard 2/2`.

A loopback check does not prove that the database is disposable. Use the dedicated container
above (or an equivalent isolated instance), not an existing local or tunneled server.
