import json
import logging
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError

from cnaas_nms.api.v2 import jobs
from cnaas_nms.api_v2 import app
from cnaas_nms.app_settings import api_settings, auth_settings
from cnaas_nms.db.session import redis_session
from cnaas_nms.tools.redis_handler import RedisHandler, job_log_key


@pytest.fixture
def log_cache(monkeypatch):
    redis = AsyncMock()
    redis.__aenter__.return_value = redis
    monkeypatch.setattr(jobs, "Redis", Mock(return_value=redis))
    return redis


@pytest.fixture
def client(monkeypatch, log_cache):
    monkeypatch.setattr(api_settings, "JWT_ENABLED", False)
    monkeypatch.setattr(auth_settings, "OIDC_ENABLED", False)

    with TestClient(app) as client:
        yield client


def test_v2_logs_replay_then_follow_with_heartbeat(client, log_cache, monkeypatch):
    fields = {"job_id": "42", "level": "INFO", "message": "line one\nline two"}
    log_cache.xread.side_effect = [
        [("job_logs:42", [("100-0", fields)])],
        [],
        [("job_logs:42", [("101-0", {**fields, "message": "new log"})])],
    ]
    monkeypatch.setattr(jobs.Request, "is_disconnected", AsyncMock(side_effect=[False, False, False, True]))

    response = client.get("/api/v2/jobs/42/logs")

    assert response.status_code == 200
    assert response.headers["content-type"] == "text/event-stream; charset=utf-8"
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-accel-buffering"] == "no"
    assert response.text == (
        f"event: log\ndata: {json.dumps(fields)}\nid: 100-0\n\n"
        ": ping\n\n"
        f"event: log\ndata: {json.dumps({**fields, 'message': 'new log'})}\nid: 101-0\n\n"
    )
    assert [call.args[0] for call in log_cache.xread.await_args_list] == [
        {"job_logs:42": "0-0"},
        {"job_logs:42": "100-0"},
        {"job_logs:42": "100-0"},
    ]


def test_v2_logs_resume_after_last_event_id(client, log_cache, monkeypatch):
    log_cache.xread.return_value = []
    monkeypatch.setattr(jobs.Request, "is_disconnected", AsyncMock(side_effect=[False, True]))

    assert client.get("/api/v2/jobs/42/logs", headers={"Last-Event-ID": "100-2"}).status_code == 200

    log_cache.xread.assert_awaited_once_with({"job_logs:42": "100-2"}, count=100, block=15000)


@pytest.mark.parametrize("cursor", ["invalid", "0-0\r\n", "-1-0", "$", "0"])
def test_invalid_cursor_rejected(client, log_cache, cursor):
    assert client.get("/api/v2/jobs/42/logs", headers={"Last-Event-ID": cursor}).status_code == 422
    log_cache.xread.assert_not_awaited()


@pytest.mark.parametrize("job_id", ["invalid", "0", "-1"])
def test_invalid_job_id_rejected(client, log_cache, job_id):
    assert client.get(f"/api/v2/jobs/{job_id}/logs").status_code == 422
    log_cache.xread.assert_not_awaited()


def test_v2_logs_require_authentication(client, monkeypatch, log_cache):
    monkeypatch.setattr(api_settings, "JWT_ENABLED", True)
    assert client.get("/api/v2/jobs/42/logs").status_code == 401
    log_cache.ping.assert_not_awaited()


def test_cache_unavailable_before_stream_returns_503(client, log_cache):
    log_cache.ping.side_effect = ConnectionError("Redis unavailable")
    response = client.get("/api/v2/jobs/42/logs")
    assert response.status_code == 503
    assert response.json() == {"detail": "Job log cache unavailable"}


def test_cache_failure_during_stream_emits_error_and_closes(client, log_cache, monkeypatch):
    log_cache.xread.side_effect = ConnectionError("Redis unavailable")
    monkeypatch.setattr(jobs.Request, "is_disconnected", AsyncMock(return_value=False))

    response = client.get("/api/v2/jobs/42/logs")

    assert response.text == 'event: error\ndata: {"detail": "Job log cache unavailable"}\n\n'
    assert log_cache.xread.await_count == 1


@pytest.mark.integration
def test_real_redis_log_replay_and_resume(redis, monkeypatch):
    job_id = uuid4().int
    other_job_id = uuid4().int
    handler = RedisHandler(job_id=job_id)
    monkeypatch.setattr(api_settings, "JWT_ENABLED", False)
    monkeypatch.setattr(auth_settings, "OIDC_ENABLED", False)
    try:
        handler.emit(logging.makeLogRecord({"msg": "first log\nwith newline"}))
        RedisHandler(job_id=other_job_id).emit(logging.makeLogRecord({"msg": "another job"}))
        with TestClient(app) as client:
            monkeypatch.setattr(jobs.Request, "is_disconnected", AsyncMock(side_effect=[False, True]))
            response = client.get(f"/api/v2/jobs/{job_id}/logs")
            assert response.status_code == 200
            lines = response.text.splitlines()
            data = json.loads(next(line.removeprefix("data: ") for line in lines if line.startswith("data: ")))
            assert data["job_id"] == str(job_id)
            assert data["message"] == "first log\nwith newline"
            cursor = next(line.removeprefix("id: ") for line in lines if line.startswith("id: "))

            handler.emit(logging.makeLogRecord({"msg": "second log"}))
            monkeypatch.setattr(jobs.Request, "is_disconnected", AsyncMock(side_effect=[False, True]))
            response = client.get(f"/api/v2/jobs/{job_id}/logs", headers={"Last-Event-ID": cursor})
            assert response.status_code == 200
            assert "second log" in response.text
            assert "first log" not in response.text
            assert "another job" not in response.text
    finally:
        with redis_session() as conn:
            conn.delete(job_log_key(job_id), job_log_key(other_job_id))
