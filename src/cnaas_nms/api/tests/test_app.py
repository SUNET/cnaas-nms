from functools import partial

import pytest
import requests
from authlib.integrations.flask_oauth2 import ResourceProtector
from flask import Flask

from cnaas_nms.api import app
from cnaas_nms.app_settings import auth_settings
from cnaas_nms.tools.security import MyBearerTokenValidator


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
