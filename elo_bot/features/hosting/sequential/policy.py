from typing import Final

POLL_INTERVAL_SECONDS: Final = 5
MAX_POLL_BACKOFF_SECONDS: Final = 60
TRACKING_STALE_SECONDS: Final = 30
EVENT_LOG_LIMIT: Final = 200
STATUS_EVENT_COUNT: Final = 10
LIST_PAGE_SIZE: Final = 10
PROMPT_TIMEOUT_SECONDS: Final = 120
# Unfinished cleanup after a Helper job ends blocks its clan and match; give up and report it after this.
TERMINAL_CLEANUP_RETRY_SECONDS: Final = 60 * 60
# Helper's clock may run behind ours; a job created this long before its run can still be that run's job.
HELPER_CLOCK_SKEW_SECONDS: Final = 60

HELPER_DISTRICT_NAMES: Final = {
    "CP": "Capital Peak",
    "BC": "Barbarian Camp",
    "WV": "Wizard Valley",
    "BL": "Balloon Lagoon",
    "BW": "Builder's Workshop",
    "DC": "Dragon Cliffs",
    "GQ": "Golem Quarry",
    "SP": "Skeleton Park",
    "GM": "Goblin Mines",
}
