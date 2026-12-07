"""pytest setup for running the integration suite in parallel and across CI shards.

MongoDB failpoints (configureFailPoint) are server-wide, so tests that share a server cannot run
concurrently. Under pytest-xdist, worker gwN therefore talks to the MongoDB on the configured port + N:
start one replica set per worker. `python -m unittest` runs are unaffected.
"""

import os
from urllib.parse import urlsplit, urlunsplit

import pytest

MONGO_URI_VARIABLES = ("FINAL_TEST_MONGO_URI", "INTEGRATION_MONGO_URI")


def worker_uri(uri: str, worker: int) -> str:
    parsed = urlsplit(uri)
    host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    return urlunsplit(parsed._replace(netloc=f"{host}:{parsed.port + worker}"))


if (worker_id := os.environ.get("PYTEST_XDIST_WORKER")) is not None:
    for variable in MONGO_URI_VARIABLES:
        if os.environ.get(variable):
            os.environ[variable] = worker_uri(os.environ[variable], int(worker_id.removeprefix("gw")))


def pytest_addoption(parser):
    parser.addoption("--shard", metavar="INDEX/TOTAL",
                     help="Run only every TOTAL-th collected test, starting at INDEX (1-based).")


def pytest_collection_modifyitems(config, items):
    if not (shard := config.getoption("shard")):
        return
    index, total = map(int, shard.split("/"))
    if not 1 <= index <= total:
        raise pytest.UsageError(f"--shard {shard}: INDEX must be between 1 and TOTAL.")
    # Interleaving by position spreads each slow file across shards; every test builds its own database.
    selected, deselected = [], []
    for position, item in enumerate(items):
        (selected if position % total == index - 1 else deselected).append(item)
    config.hook.pytest_deselected(items=deselected)
    items[:] = selected
