from uuid import uuid4

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from cnaas_nms.api.v2 import groups
from cnaas_nms.api_v2 import app
from cnaas_nms.app_settings import api_settings, auth_settings
from cnaas_nms.db.device import Device, DeviceState, DeviceType
from cnaas_nms.db.session import sqla_session
from cnaas_nms.db.settings_fields.groups import f_group, f_groups

pytestmark = pytest.mark.integration


@pytest.fixture
def group_devices(postgresql):
    prefix = f"groups-{uuid4().hex[:12]}-"
    hostnames = [f"{prefix}{name}" for name in ("switch1", "switch2", "other")]
    with sqla_session() as session:
        devices = [
            Device(hostname=hostname, state=DeviceState.MANAGED, device_type=DeviceType.ACCESS)
            for hostname in hostnames
        ]
        session.add_all(devices)
        session.flush()
        device_ids = [device.id for device in devices]
    try:
        yield device_ids, hostnames
    finally:
        with sqla_session() as session:
            session.query(Device).filter(Device.id.in_(device_ids)).delete(synchronize_session=False)


@pytest.fixture
def client(monkeypatch, group_devices):
    monkeypatch.setattr(api_settings, "JWT_ENABLED", False)
    monkeypatch.setattr(auth_settings, "OIDC_ENABLED", False)
    _, hostnames = group_devices
    group_settings = f_groups(
        groups=[
            f_group(name="switch1", devices=[hostnames[0]], group_priority=10),
            f_group(name="access", device_filter={"hostname": f"^({'|'.join(hostnames[:2])})$"}),
        ]
    )
    monkeypatch.setattr(groups, "get_group_settings", lambda: (group_settings, {}))

    with TestClient(app, base_url="https://testserver") as client:
        yield client


@pytest.fixture
def jwt_key(client, monkeypatch, tmp_path):
    key = ec.generate_private_key(ec.SECP256R1())
    public_key = tmp_path / "public.pem"
    public_key.write_bytes(
        key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    )
    monkeypatch.setattr(api_settings, "JWT_ENABLED", True)
    monkeypatch.setattr(api_settings, "JWT_CERT", public_key)
    return key


def test_v2_group_responses(client, group_devices):
    device_ids, _ = group_devices
    response = client.get("/api/v2/groups")
    assert response.status_code == 200
    expected_list = ["access", "switch1"]
    expected_one = {"name": "switch1", "group_priority": 10, "templates_branch": None, "device_ids": device_ids[:1]}

    assert sorted(response.json().get("groups", [])) == sorted(expected_list)
    response = client.get("/api/v2/groups/switch1")

    assert response.status_code == 200
    assert response.json() == expected_one

    response = client.get("/api/v2/groups/access")
    assert response.status_code == 200

    payload = response.json()
    assert sorted(payload["device_ids"]) == sorted(device_ids[:2])
    assert payload["name"] == "access"
    assert payload["group_priority"] == 0
    assert payload["templates_branch"] is None


def test_v2_group_not_found(client):
    response = client.get("/api/v2/groups/NON_EXISTENT")
    assert response.status_code == 404


@pytest.mark.parametrize("name,status", [("UNKNOWN", 404), ("invalid name", 422), ("x" * 254, 422)])
def test_v2_group_lookup_errors(client, name, status):
    assert client.get(f"/api/v2/groups/{name}").status_code == status
