"""Validate disposable integration-test targets before constructing a client."""

import os
from urllib.parse import urlsplit


def disposable_mongo_uri(variable: str) -> str:
    uri = os.environ.get(variable, "")
    try:
        parsed = urlsplit(uri)
        valid = (parsed.scheme == "mongodb" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
                 and parsed.port is not None and parsed.port > 0 and "," not in parsed.netloc
                 and parsed.username is None and parsed.password is None and not parsed.fragment)
    except ValueError:
        valid = False
    if not valid:
        raise RuntimeError(f"{variable} must name an explicit disposable loopback MongoDB endpoint.")
    return uri
