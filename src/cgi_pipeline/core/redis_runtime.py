"""Resolve one Redis route for the broker, progress, workspace cache, and readiness."""

from functools import lru_cache
import os
from urllib.parse import parse_qsl, urlencode, urlsplit


DEFAULT_REDIS_HOST = "127.0.0.1"
DEFAULT_REDIS_PORT = 6379
DEFAULT_BROKER_URL = f"redis://{DEFAULT_REDIS_HOST}:{DEFAULT_REDIS_PORT}/0"


def _parse_url(value):
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in {"redis", "rediss"} or not parsed.hostname or parsed.fragment:
            raise ValueError
        if parsed.port is not None and parsed.port < 1:
            raise ValueError
        query = parse_qsl(parsed.query, keep_blank_values=True)
        query_db = [int(item) for key, item in query if key == "db"]
        path_db = int(parsed.path[1:]) if parsed.path not in ("", "/") else None
        choices = set(query_db)
        if path_db is not None:
            choices.add(path_db)
        if len(choices) > 1 or any(db < 0 for db in choices):
            raise ValueError
        return parsed._replace(
            path=f"/{next(iter(choices), 0)}",
            query=urlencode([(key, item) for key, item in query if key != "db"]),
        )
    except ValueError:
        # Connection strings may contain credentials.
        raise ValueError("Redis requires a valid redis:// or rediss:// endpoint and one database number.") from None


def redis_urls():
    """Return the exact connection strings used by CGI's broker and result backend."""
    broker = _parse_url(os.environ.get("REDIS_URL", DEFAULT_BROKER_URL))
    configured_result = os.environ.get("REDIS_RESULT_URL")
    result = _parse_url(configured_result) if configured_result is not None else broker._replace(path="/1")
    for alias, expected in (
        ("CELERY_BROKER_URL", broker),
        ("CELERY_BROKER_READ_URL", broker),
        ("CELERY_BROKER_WRITE_URL", broker),
        ("CELERY_RESULT_BACKEND", result),
    ):
        configured = os.environ.get(alias)
        # Celery reads these environment aliases directly, bypassing this module.
        # Require the canonical value so Celery never sees an unnormalised db alias.
        if configured and configured != expected.geturl():
            raise ValueError(f"{alias} conflicts with the configured CGI Redis route.")
    return broker.geturl(), result.geturl()


@lru_cache(maxsize=8)
def redis_client(url):
    import redis

    return redis.Redis.from_url(url, decode_responses=True, socket_connect_timeout=2, socket_timeout=2)


def broker_client():
    broker, _ = redis_urls()
    return redis_client(broker)
