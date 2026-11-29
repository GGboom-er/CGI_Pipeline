"""Use distinguishable in-memory endpoints; no test in this module opens a socket."""

from pathlib import Path
import runpy

import pytest

from cgi_pipeline import paths
from cgi_pipeline.capabilities.pipeline.pipeline.write_task_report import write_task_report
from cgi_pipeline.core import progress, redis_runtime, run_archive, service_manager as services

BROKER = "redis://127.0.0.1:26379/4"
RESULT = "redis://127.0.0.1:26380/9"
OLD_ROUTE = "redis://127.0.0.1:6379/0"
ALIASES = ("CELERY_BROKER_URL", "CELERY_BROKER_READ_URL", "CELERY_BROKER_WRITE_URL", "CELERY_RESULT_BACKEND")


@pytest.fixture(autouse=True)
def explicit_redis_urls(monkeypatch):
    for name in ("REDIS_URL", "REDIS_RESULT_URL", *ALIASES):
        monkeypatch.delenv(name, raising=False)
    redis_runtime.redis_client.cache_clear()
    yield
    redis_runtime.redis_client.cache_clear()


class MemoryRedis:
    def __init__(self, initial=None, *, ready=True):
        self.hashes = initial or {}
        self.published = []
        self.values = {}
        self.ready = ready

    def ping(self):
        return self.ready

    def hget(self, key, field):
        return self.hashes.get(key, {}).get(field)

    def hset(self, key, field=None, value=None, *, mapping=None):
        self.hashes.setdefault(key, {}).update(mapping or {field: value})

    def publish(self, channel, data):
        self.published.append((channel, data))

    def expire(self, key, ttl):
        pass

    def set(self, key, value):
        self.values[key] = value

    def get(self, key):
        return self.values.get(key)


def test_directory_progress_report_and_probe_share_the_configured_route(tmp_path, monkeypatch):
    import redis

    monkeypatch.setenv("REDIS_URL", BROKER)
    monkeypatch.setenv("REDIS_RESULT_URL", RESULT)
    monkeypatch.setattr(paths, "REPOSITORY_ROOT", tmp_path)
    monkeypatch.setattr(run_archive, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(services, "is_worker_alive", lambda _: (False, None))
    cache_key = "wf:p046QueueProof:state"
    foreign = tmp_path.parent / "other-data-root"
    shared = MemoryRedis({cache_key: {"sandbox_dir": str(foreign)}})
    selected = MemoryRedis()
    results = MemoryRedis()
    routes = {OLD_ROUTE: shared, BROKER: selected, RESULT: results}
    calls = []

    def from_url(url, **options):
        calls.append(url)
        assert options["decode_responses"] is True
        return routes[url]

    monkeypatch.setattr(redis.Redis, "from_url", from_url)
    config = runpy.run_path(str(paths.SOURCE_ROOT / "cgi_pipeline/server/celeryconfig.py"))
    assert (config["broker_url"], config["result_backend"]) == (BROKER, RESULT)
    assert services.is_redis_alive()
    status = services.get_service_status()["redis"]
    assert status == {"alive": True, "host": "127.0.0.1", "port": 26379, "db": 4,
                      "result": {"host": "127.0.0.1", "port": 26380, "db": 9}}

    workspace = run_archive.create_run_dir(
        "p046QueueProof", "default", "maya-validation", directory_name="p046QueueProof",
    )
    assert workspace.is_relative_to(tmp_path / "projects")
    assert selected.hashes[cache_key] == {"sandbox_dir": str(workspace)}
    assert run_archive.get_run_dir("p046QueueProof") == workspace
    assert write_task_report._resolve_run_dir("p046QueueProof", "") == workspace

    progress.publish_event("p046QueueProof", {"event_type": "step.start", "step": 1})
    progress.persist_outputs("p046QueueProof", {"report_path": str(workspace / "REPORT.md")})
    assert progress.get_latest_state("p046QueueProof")["step"] == 1
    assert progress.restore_outputs("p046QueueProof")["report_path"] == str(workspace / "REPORT.md")
    assert selected.hashes[cache_key]["sandbox_dir"] == str(workspace)
    assert selected.published[0][0] == "wf:p046QueueProof"
    assert shared.hashes == {cache_key: {"sandbox_dir": str(foreign)}}
    assert results.hashes == {} and results.published == []
    assert calls == [BROKER, RESULT]

    results.ready = False
    assert not services.is_redis_alive()


def test_default_result_db_follows_the_same_explicit_redis_instance(monkeypatch):
    assert redis_runtime.redis_urls() == (OLD_ROUTE, OLD_ROUTE.removesuffix("/0") + "/1")
    monkeypatch.setenv("REDIS_URL", "rediss://example.invalid:26379?db=4&ssl_cert_reqs=required")
    assert redis_runtime.redis_urls() == (
        "rediss://example.invalid:26379/4?ssl_cert_reqs=required",
        "rediss://example.invalid:26379/1?ssl_cert_reqs=required",
    )
    monkeypatch.setenv("REDIS_URL", "redis://example.invalid:26379/5?db=4")
    with pytest.raises(ValueError, match="one database number"):
        redis_runtime.redis_urls()


@pytest.mark.parametrize("alias", ALIASES)
def test_conflicting_celery_alias_refuses_to_probe_or_start(alias, monkeypatch):
    monkeypatch.setenv("REDIS_URL", BROKER)
    monkeypatch.setenv("REDIS_RESULT_URL", RESULT)
    monkeypatch.setenv(alias, OLD_ROUTE)

    def forbidden(*args, **kwargs):
        pytest.fail("Conflicting configuration must be rejected before Redis or process I/O")

    monkeypatch.setattr(services, "redis_client", forbidden)
    monkeypatch.setattr(services, "_spawn_shared_process", forbidden)
    assert not services.is_redis_alive()
    assert not services.start_redis()


def test_managed_custom_start_uses_only_its_configured_port(tmp_path, monkeypatch):
    redis_exe = tmp_path / "redis-server.exe"
    config = tmp_path / "isolated.conf"
    for path in (redis_exe, config):
        path.touch()

    monkeypatch.setenv("REDIS_URL", BROKER)
    monkeypatch.setenv("REDIS_SERVER_PATH", str(redis_exe))
    monkeypatch.setattr(services, "is_redis_alive", lambda: False)

    launches = []
    monkeypatch.setattr(services, "_managed_procs", [])
    monkeypatch.setattr(services, "_spawn_shared_process", lambda cmd, **kwargs: launches.append(cmd))
    monkeypatch.setattr(services.time, "sleep", lambda _: None)
    assert not services.start_redis()
    assert launches == []

    monkeypatch.setenv("REDIS_CONFIG_PATH", str(config))
    readiness = iter((False, True))
    monkeypatch.setattr(services, "is_redis_alive", lambda: next(readiness))
    assert services.start_redis()
    assert launches == [[str(redis_exe), str(config), "--bind", "127.0.0.1", "--port", "26379"]]
