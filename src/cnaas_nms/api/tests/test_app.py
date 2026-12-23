from functools import partial

import pytest
import requests
from authlib.integrations.flask_oauth2 import ResourceProtector
from flask import Flask

from cnaas_nms.api import app
from cnaas_nms.app_settings import auth_settings
from cnaas_nms.tools.security import MyBearerTokenValidator
from cnaas_nms.version import __api_version__


def test_request_without_token_is_logged_as_unauthenticated_without_asking_the_oidc_provider(monkeypatch, caplog):
    monkeypatch.setattr(auth_settings, "OIDC_ENABLED", True)
    monkeypatch.setattr(
        auth_settings, "OIDC_CONF_WELL_KNOWN_URL", "https://idp.example.org/.well-known/openid-configuration"
    )
    oauth_required = ResourceProtector()
    oauth_required.register_token_validator(MyBearerTokenValidator())
    monkeypatch.setattr(app, "oauth_required", oauth_required)
    monkeypatch.setattr(requests.Session, "get_adapter", lambda session, url: pytest.fail(f"Contacted {url}"))
    # Other tests wrap the shared app to send a token with every request
    monkeypatch.setattr(app.app, "wsgi_app", partial(Flask.wsgi_app, app.app))

    with caplog.at_level("INFO", logger="cnaas-nms"):
        app.app.test_client().get("/api/health/live")

    assert caplog.messages == ["User: unauthenticated, Method: GET, Status: 200, URL: http://localhost/api/health/live"]


@pytest.mark.parametrize("status_code", [200, 400, 401])
def test_facts_deprecation_headers_on_success_and_errors(monkeypatch, status_code):
    monkeypatch.setattr(app.app, "wsgi_app", partial(Flask.wsgi_app, app.app))
    path = f"/api/{__api_version__}/device_update_facts"
    endpoint = next(rule.endpoint for rule in app.app.url_map.iter_rules() if rule.rule == path)
    existing_link = '</api/doc/>; rel="help"'
    monkeypatch.setitem(
        app.app.view_functions,
        endpoint,
        lambda: ({"message": "test"}, status_code, {"Link": existing_link}),
    )

    response = app.app.test_client().post(path, headers={"Origin": "https://client.example.org"})

    assert response.status_code == status_code
    assert response.json == {"message": "test"}
    assert response.headers["Deprecation"] == "@1797984000"
    assert response.headers["Sunset"] == "Fri, 31 Dec 2027 00:00:00 GMT"
    assert response.headers.getlist("Link") == [
        existing_link,
        '</api/v2/devices/facts>; rel="successor-version"',
    ]
    assert "Deprecation" in response.headers["Access-Control-Expose-Headers"]
    assert "Sunset" in response.headers["Access-Control-Expose-Headers"]


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/health/live"),
        ("GET", f"/api/{__api_version__}/device_update_facts"),
        ("POST", f"/api/{__api_version__}/device_update_interfaces"),
    ],
)
def test_deprecation_headers_only_apply_to_configured_methods(monkeypatch, method, path):
    monkeypatch.setattr(app.app, "wsgi_app", partial(Flask.wsgi_app, app.app))
    endpoint = next(rule.endpoint for rule in app.app.url_map.iter_rules() if rule.rule == path)
    monkeypatch.setitem(app.app.view_functions, endpoint, lambda: ({"message": "test"}, 200))

    response = app.app.test_client().open(path, method=method)

    assert "Deprecation" not in response.headers
    assert "Sunset" not in response.headers
    assert '</api/v2/devices/facts>; rel="successor-version"' not in response.headers.getlist("Link")


@pytest.mark.parametrize(
    ("rule_path", "path", "successor"),
    [
        ("/groups", "/groups", "/api/v2/groups"),
        ("/groups/<string:group_name>", "/groups/ACCESS", "/api/v2/groups/ACCESS"),
        (
            "/groups/<string:group_name>/os_version",
            "/groups/ACCESS/os_version",
            "/api/v2/groups/ACCESS",
        ),
        (
            "/groups/<string:group_name>",
            "/groups/access%20core",
            "/api/v2/groups/access%20core",
        ),
    ],
)
def test_group_deprecation_headers_match_route_patterns(monkeypatch, rule_path, path, successor):
    monkeypatch.setattr(app.app, "wsgi_app", partial(Flask.wsgi_app, app.app))
    prefix = f"/api/{__api_version__}"
    endpoint = next(rule.endpoint for rule in app.app.url_map.iter_rules() if rule.rule == prefix + rule_path)
    monkeypatch.setitem(app.app.view_functions, endpoint, lambda **kwargs: ({"message": "test"}, 404))

    response = app.app.test_client().get(prefix + path)

    assert response.status_code == 404
    assert response.headers["Deprecation"] == "@1797984000"
    assert response.headers["Sunset"] == "Fri, 31 Dec 2027 00:00:00 GMT"
    assert response.headers["Link"] == f'<{successor}>; rel="successor-version"'


def test_deprecation_headers_use_endpoint_configuration(monkeypatch):
    path = f"/api/{__api_version__}/groups"
    monkeypatch.setitem(
        app.DEPRECATED_ENDPOINTS,
        path,
        {
            "deprecated_at": 1688169599,
            "sunset_at": "Sat, 01 Jan 2028 00:00:00 GMT",
            "link": "/api/v2/replacement",
            "methods": ["GET"],
        },
    )
    with app.app.test_request_context(path):
        response = app.add_deprecation_headers(app.app.response_class())

    assert response.headers["Deprecation"] == "@1688169599"
    assert response.headers["Sunset"] == "Sat, 01 Jan 2028 00:00:00 GMT"
    assert response.headers["Link"] == '</api/v2/replacement>; rel="successor-version"'


def test_unmatched_routes_have_no_deprecation_headers(monkeypatch):
    monkeypatch.setattr(app.app, "wsgi_app", partial(Flask.wsgi_app, app.app))

    response = app.app.test_client().get("/api/no-such-endpoint")

    assert "Deprecation" not in response.headers
    assert "Sunset" not in response.headers


def test_swagger_marks_facts_update_deprecated():
    with app.app.test_request_context():
        paths = app.api.__schema__["paths"]

    operation = paths["/device_update_facts"]["post"]
    assert operation["deprecated"] is True
    assert "2027-12-31 at 00:00 UTC" in operation["description"]
    assert "/api/v2/devices/facts with device_ids instead of hostname" in operation["description"]
    assert not paths["/device_update_interfaces"]["post"].get("deprecated", False)
