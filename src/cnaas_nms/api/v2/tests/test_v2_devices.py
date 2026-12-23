import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from cnaas_nms.api.v2 import devices
from cnaas_nms.api_v2 import app
from cnaas_nms.app_settings import api_settings, auth_settings
from cnaas_nms.db.device import Device, DeviceState, DeviceType
from cnaas_nms.db.job import Job, JobStatus
from cnaas_nms.db.session import async_sqla_session, sqla_session


@pytest.fixture
def db():
    session = AsyncMock(spec=AsyncSession)
    session.execute.return_value = [
        SimpleNamespace(id=1, hostname="switch1", state=DeviceState.MANAGED),
        SimpleNamespace(id=2, hostname="switch2", state=DeviceState.UNMANAGED),
        SimpleNamespace(id=3, hostname="switch3", state=DeviceState.DISCOVERED),
    ]
    added = []

    def add(job):
        job.id = 101 + len(added)
        added.append(job)

    session.add = Mock(side_effect=add)
    return session


@pytest.fixture
def client(monkeypatch, db):
    monkeypatch.setattr(api_settings, "JWT_ENABLED", False)
    monkeypatch.setattr(auth_settings, "OIDC_ENABLED", False)

    async def override_db():
        yield db

    app.dependency_overrides[async_sqla_session] = override_db
    try:
        with TestClient(app) as client:
            yield client
    finally:
        app.dependency_overrides.pop(async_sqla_session)


def test_v2_facts_schedules_unique_valid_devices_and_reports_errors(client, db):
    response = client.post("/api/v2/devices/facts", json={"device_ids": [2, 1, 2, 99, 3]})

    assert response.status_code == 202
    assert response.json() == {
        "jobs": [{"device_id": 2, "job_id": 101}, {"device_id": 1, "job_id": 102}],
        "errors": [
            {"device_id": 99, "detail": "Device not found"},
            {"device_id": 3, "detail": "Device is in invalid state DISCOVERED"},
        ],
    }
    jobs = [call.args[0] for call in db.add.call_args_list]
    assert [job.start_arguments for job in jobs] == [{"hostname": "switch2"}, {"hostname": "switch1"}]
    assert all(job.callable_path == "cnaas_nms.devicehandler.update:update_facts" for job in jobs)
    assert all(job.scheduled_by == "admin" and job.status == JobStatus.SCHEDULED for job in jobs)
    db.commit.assert_awaited_once()


def test_v2_facts_with_no_eligible_devices_returns_error(client, db):
    response = client.post("/api/v2/devices/facts", json={"device_ids": [99, 3, 99]})

    assert response.status_code == 400
    assert response.json()["detail"]["errors"] == [
        {"device_id": 99, "detail": "Device not found"},
        {"device_id": 3, "detail": "Device is in invalid state DISCOVERED"},
    ]
    db.add.assert_not_called()
    db.commit.assert_not_awaited()


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"device_ids": []},
        {"device_ids": [0]},
        {"device_ids": [-1]},
        {"device_ids": [2147483648]},
        {"device_ids": ["1"]},
        {"device_ids": [True]},
    ],
)
def test_v2_facts_validates_device_ids(client, db, body):
    assert client.post("/api/v2/devices/facts", json=body).status_code == 422
    db.add.assert_not_called()


def test_v2_facts_requires_authentication(client, db, monkeypatch):
    monkeypatch.setattr(api_settings, "JWT_ENABLED", True)
    assert client.post("/api/v2/devices/facts", json={"device_ids": [1]}).status_code == 401
    db.execute.assert_not_awaited()


def test_v2_facts_records_authenticated_submitter(client, db, monkeypatch, tmp_path):
    key = ec.generate_private_key(ec.SECP256R1())
    public_key = tmp_path / "public.pem"
    public_key.write_bytes(
        key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    )
    monkeypatch.setattr(api_settings, "JWT_ENABLED", True)
    monkeypatch.setattr(api_settings, "JWT_CERT", public_key)
    token = jwt.encode({"sub": "operator"}, key, algorithm="ES256")

    response = client.post(
        "/api/v2/devices/facts",
        json={"device_ids": [1]},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 202
    assert db.add.call_args.args[0].scheduled_by == "operator"


@pytest.fixture
def real_devices(postgresql, scheduler, monkeypatch):
    scheduler.shutdown()
    monkeypatch.setattr(api_settings, "JWT_ENABLED", False)
    monkeypatch.setattr(auth_settings, "OIDC_ENABLED", False)
    with sqla_session() as session:
        records = [
            Device(
                hostname=f"facts-{uuid4().hex[:12]}",
                state=state,
                device_type=DeviceType.ACCESS,
                last_seen=datetime.datetime.now(datetime.UTC).replace(tzinfo=None),
            )
            for state in (DeviceState.MANAGED, DeviceState.UNMANAGED, DeviceState.DISCOVERED)
        ]
        session.add_all(records)
        session.flush()
        device_ids = [record.id for record in records]
        hostnames = [record.hostname for record in records]
    try:
        yield device_ids, hostnames
    finally:
        with sqla_session() as session:
            session.query(Job).filter(Job.start_arguments["hostname"].astext.in_(hostnames)).update(
                {Job.status: JobStatus.ABORTED}, synchronize_session=False
            )
            session.query(Device).filter(Device.id.in_(device_ids)).delete(synchronize_session=False)
        scheduler.start()


@pytest.mark.integration
def test_v2_facts_commits_jobs_using_async_database_dependency(real_devices):
    device_ids, hostnames = real_devices
    with TestClient(app) as client:
        response = client.post("/api/v2/devices/facts", json={"device_ids": [*device_ids, device_ids[0], 2147483647]})

    assert response.status_code == 202
    payload = response.json()
    assert [job["device_id"] for job in payload["jobs"]] == device_ids[:2]
    assert [error["device_id"] for error in payload["errors"]] == [device_ids[2], 2147483647]
    with sqla_session() as session:
        jobs = session.query(Job).filter(Job.id.in_([job["job_id"] for job in payload["jobs"]])).order_by(Job.id).all()
        assert [job.start_arguments for job in jobs] == [{"hostname": hostname} for hostname in hostnames[:2]]
        assert all(job.status == JobStatus.SCHEDULED and job.scheduled_by == "admin" for job in jobs)


@pytest.mark.integration
def test_v2_facts_rolls_back_batch_on_submission_failure(real_devices, monkeypatch):
    device_ids, hostnames = real_devices
    submit = devices.schedule_job_async
    submissions = 0

    async def fail_after_flush(*args, **kwargs):
        nonlocal submissions
        job_id = await submit(*args, **kwargs)
        submissions += 1
        if submissions == 2:
            raise RuntimeError("Submission failed")
        return job_id

    monkeypatch.setattr(devices, "schedule_job_async", fail_after_flush)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post("/api/v2/devices/facts", json={"device_ids": device_ids[:2]})

    assert response.status_code == 500
    assert submissions == 2
    with sqla_session() as session:
        assert session.query(Job).filter(Job.start_arguments["hostname"].astext.in_(hostnames)).count() == 0
