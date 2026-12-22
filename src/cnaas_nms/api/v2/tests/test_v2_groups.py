import time

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from cnaas_nms.api_v2 import app
from cnaas_nms.app_settings import api_settings, auth_settings
from cnaas_nms.db import settings
from cnaas_nms.db.settings_fields.groups import f_group, f_groups
from cnaas_nms.models.permissions import PemissionConfig, PermissionModel, PermissionsModel, RoleModel
from cnaas_nms.tools import security


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(api_settings, "JWT_ENABLED", False)
    monkeypatch.setattr(auth_settings, "OIDC_ENABLED", False)
    groups = f_groups(groups=[f_group(name="ACCESS", devices=["switch1"], group_priority=10)])
    monkeypatch.setattr(settings, "get_group_settings", lambda: (groups, {}))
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


def test_group_responses(client):
    response = client.get("/api/v2/groups")
    assert response.status_code == 200
    expected = {
        "name": "ACCESS",
        "devices": ["switch1"],
        "device_filter": None,
        "group_priority": 10,
        "templates_branch": None,
    }
    assert response.json() == {"groups": [expected]}
    response = client.get("/api/v2/groups/ACCESS")
    assert response.status_code == 200
    assert response.json() == expected


@pytest.mark.parametrize("name,status", [("UNKNOWN", 404), ("invalid name", 422), ("x" * 254, 422)])
def test_group_lookup_errors(client, name, status):
    assert client.get(f"/api/v2/groups/{name}").status_code == status


@pytest.mark.parametrize("location", ["header", "query"])
def test_existing_jwt_accepted(client, jwt_key, location):
    token = jwt.encode({"sub": "reader"}, jwt_key, algorithm="ES256")
    kwargs = {"headers": {"Authorization": f"Bearer {token}"}} if location == "header" else {"params": {"jwt": token}}
    assert client.get("/api/v2/groups", **kwargs).status_code == 200


@pytest.mark.parametrize("claims", [{"sub": "reader", "exp": 1}, {"sub": "reader", "type": "refresh"}, {}])
def test_invalid_jwt_rejected(client, jwt_key, claims):
    token = jwt.encode(claims, jwt_key, algorithm="ES256")
    assert client.get("/api/v2/groups", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_wrong_jwt_signer_rejected(client, jwt_key):
    token = jwt.encode({"sub": "reader"}, ec.generate_private_key(ec.SECP256R1()), algorithm="ES256")
    assert client.get("/api/v2/groups", headers={"Authorization": f"Bearer {token}"}).status_code == 401


@pytest.mark.parametrize("path", ["/api/v2/groups", "/api/v2/groups/ACCESS"])
def test_authentication_required(client, monkeypatch, path):
    monkeypatch.setattr(api_settings, "JWT_ENABLED", True)
    assert client.get(path).status_code == 401


@pytest.mark.parametrize(
    "endpoints,excluded,path,status",
    [
        (["/groups"], [], "/api/v2/groups", 200),
        (["/groups"], [], "/api/v2/groups/ACCESS", 403),
        (["/groups/**"], [], "/api/v2/groups/ACCESS", 200),
        (["*"], ["/groups"], "/api/v2/groups", 403),
    ],
)
def test_existing_oidc_permissions(client, jwt_key, monkeypatch, endpoints, excluded, path, status):
    monkeypatch.setattr(auth_settings, "OIDC_ENABLED", True)
    monkeypatch.setattr(auth_settings, "AUDIENCE", "test-client")
    monkeypatch.setattr(auth_settings, "VERIFY_AUDIENCE", True)
    monkeypatch.setattr(auth_settings, "PERMISSIONS_DISABLED", False)
    monkeypatch.setattr(
        auth_settings,
        "PERMISSIONS",
        PermissionsModel(
            config=PemissionConfig(default_permissions="reader", user_info_db_attr=[]),
            roles={
                "reader": RoleModel(
                    permissions=[PermissionModel(methods=["GET"], endpoints=endpoints, exclude_endpoints=excluded)]
                )
            },
        ),
    )
    monkeypatch.setattr(security, "get_key", lambda kid: api_settings.JWT_CERT.read_text())
    monkeypatch.setattr(security, "get_oauth_token_info", lambda token: {"sub": "reader"})
    token = jwt.encode(
        {"sub": "reader", "aud": "test-client", "exp": int(time.time()) + 60}, jwt_key, algorithm="ES256"
    )
    assert client.get(path, headers={"Authorization": f"Bearer {token}"}).status_code == status
