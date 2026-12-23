import sys
from datetime import UTC, datetime
from email.utils import format_datetime
from typing import TypedDict
from urllib.parse import quote

import werkzeug.exceptions
from authlib.integrations.flask_client import OAuth
from authlib.oauth2.rfc6749 import MissingAuthorizationError
from engineio.payload import Payload
from flask import Flask, Response, jsonify, request
from flask_cors import CORS
from flask_jwt_extended import JWTManager, decode_token
from flask_jwt_extended.exceptions import InvalidHeaderError, NoAuthorizationError
from flask_restx import Api
from flask_socketio import SocketIO, emit, join_room
from jwt import decode
from jwt.exceptions import DecodeError, ExpiredSignatureError, InvalidKeyError, InvalidSignatureError, InvalidTokenError
from pydantic import ValidationError

from cnaas_nms.api.auth import api as auth_api
from cnaas_nms.api.device import (
    device_api,
    device_cert_api,
    device_discover_api,
    device_init_api,
    device_initcheck_api,
    device_synchistory_api,
    device_syncto_api,
    device_update_facts_api,
    device_update_interfaces_api,
    devices_api,
)
from cnaas_nms.api.firmware import api as firmware_api
from cnaas_nms.api.groups import api as groups_api
from cnaas_nms.api.health import health_bp
from cnaas_nms.api.interface import api as interfaces_api
from cnaas_nms.api.jobs import job_api, joblock_api, jobs_api
from cnaas_nms.api.json import CNaaSJSONEncoder
from cnaas_nms.api.linknet import linknet_api, linknets_api
from cnaas_nms.api.mgmtdomain import mgmtdomain_api, mgmtdomains_api
from cnaas_nms.api.models.socket import SocketSubscription
from cnaas_nms.api.plugins import api as plugins_api
from cnaas_nms.api.rbac import rbac_api
from cnaas_nms.api.repository import api as repository_api
from cnaas_nms.api.settings import api as settings_api
from cnaas_nms.api.system import api as system_api
from cnaas_nms.app_settings import api_settings, auth_settings
from cnaas_nms.tools.log import get_logger
from cnaas_nms.tools.security import get_oauth_token_info, oauth_required
from cnaas_nms.version import __api_version__

logger = get_logger()
DEPRECATED_AT = int(datetime(2026, 12, 23, tzinfo=UTC).timestamp())
SUNSET_AT = format_datetime(datetime(2027, 12, 31, tzinfo=UTC), usegmt=True)


class DeprecatedEndpoint(TypedDict):
    deprecated_at: int
    sunset_at: str
    link: str
    methods: list[str]


DEPRECATED_ENDPOINTS: dict[str, DeprecatedEndpoint] = {
    "/api/v1.0/groups": {
        "deprecated_at": DEPRECATED_AT,
        "sunset_at": SUNSET_AT,
        "link": "/api/v2/groups",
        "methods": ["GET"],
    },
    "/api/v1.0/groups/<string:group_name>": {
        "deprecated_at": DEPRECATED_AT,
        "sunset_at": SUNSET_AT,
        "link": "/api/v2/groups/<group_name>",
        "methods": ["GET"],
    },
    "/api/v1.0/groups/<string:group_name>/os_version": {
        "deprecated_at": DEPRECATED_AT,
        "sunset_at": SUNSET_AT,
        "link": "/api/v2/groups/<group_name>",
        "methods": ["GET"],
    },
    "/api/v1.0/device_update_facts": {
        "deprecated_at": DEPRECATED_AT,
        "sunset_at": SUNSET_AT,
        "link": "/api/v2/devices/facts",
        "methods": ["POST"],
    },
}

authorizations = {
    "apikey": {
        "type": "apiKey",
        "in": "header",
        "name": "Authorization",
        "description": "Type 'Bearer <your JWT token here>' to authenticate, or leave empty to use token from WebUI login.",
    }
}


class CnaasApi(Api):
    def handle_error(self, e):
        if isinstance(e, DecodeError):
            data = {"status": "error", "message": "Could not decode JWT token"}
            return jsonify(data), 401
        elif isinstance(e, PermissionError):
            data = {"status": "error", "message": "You don't seem to have the rights to execute this call"}
            return jsonify(data), 403
        elif isinstance(e, ExpiredSignatureError):
            data = {"status": "error", "message": "The JWT token is expired", "errorCode": "auth_expired"}
            return jsonify(data), 401
        elif isinstance(e, InvalidKeyError):
            data = {"status": "error", "data": "Invalid keys {}".format(e)}
            return jsonify(data), 401
        elif isinstance(e, InvalidTokenError):
            data = {"status": "error", "message": "Invalid authentication header: {}".format(e)}
            return jsonify(data), 401
        elif isinstance(e, InvalidSignatureError):
            data = {"status": "error", "message": "Invalid token signature"}
            return jsonify(data), 401
        elif isinstance(e, InvalidHeaderError):
            data = {"status": "error", "message": "Invalid header, JWT token missing? {}".format(e)}
            return jsonify(data), 401
        elif (
            isinstance(e, MissingAuthorizationError) or isinstance(e, NoAuthorizationError) or isinstance(e, IndexError)
        ):
            # We might catch IndexErrors which are not caused by JWT,
            # but this is better than nothing.
            data = {"status": "error", "message": "JWT token missing?"}
            return jsonify(data), 401
        elif isinstance(e, ConnectionError):
            data = {"status": "error", "message": "ConnectionError: {}".format(e)}
            return jsonify(data), 500
        elif isinstance(e, werkzeug.exceptions.HTTPException):
            data = {"status": "error", "message": "{}".format(e.name)}
            return jsonify(data), 401
        else:
            return super(CnaasApi, self).handle_error(e)


app = Flask(__name__)

# To register the OAuth client
oauth = OAuth(app)
client = oauth.register(
    "connext",
    server_metadata_url=auth_settings.OIDC_CONF_WELL_KNOWN_URL,
    client_id=auth_settings.OIDC_CLIENT_ID,
    client_secret=auth_settings.OIDC_CLIENT_SECRET,
    client_kwargs={"scope": auth_settings.OIDC_CLIENT_SCOPE, "code_challenge_method": "S256"},
    authorize_params={"audience": auth_settings.AUDIENCE},
    response_type="code",
    response_mode="query",
)

app.config["RESTX_JSON"] = {"cls": CNaaSJSONEncoder}

# TODO: make origins configurable
cors = CORS(
    app,
    resources={r"/api/*": {"origins": "*"}},
    expose_headers=[
        "Content-Type",
        "Authorization",
        "X-Total-Count",
        "Link",
        "Set-Cookie",
        "Cookie",
        "Deprecation",
        "Sunset",
    ],
    supports_credentials=True,
)
Payload.max_decode_packets = 500
socketio = SocketIO(app, cors_allowed_origins="*")


if api_settings.JWT_ENABLED or auth_settings.OIDC_ENABLED:
    app.config["SECRET_KEY"] = api_settings.JWT_SECRET_KEY
if api_settings.JWT_ENABLED and not auth_settings.OIDC_ENABLED:
    try:
        jwt_pubkey = open(api_settings.JWT_CERT).read()
    except Exception as e:
        print("Could not load public JWT cert from api.yml config: {}".format(e))
        sys.exit(1)

    app.config["JWT_PUBLIC_KEY"] = jwt_pubkey
    app.config["JWT_IDENTITY_CLAIM"] = "sub"
    app.config["JWT_ALGORITHM"] = "ES256"
    app.config["JWT_ACCESS_TOKEN_EXPIRES"] = False
    app.config["JWT_TOKEN_LOCATION"] = ("headers", "query_string")

    jwt = JWTManager(app)

api = CnaasApi(
    app, prefix="/api/{}".format(__api_version__), authorizations=authorizations, security="apikey", doc="/api/doc/"
)

# Health endpoints live outside the flask_restx API and the versioned prefix, so a probe
# can read them without a token and they stay out of the swagger docs
app.register_blueprint(health_bp)

api.add_namespace(auth_api)
api.add_namespace(device_api)
api.add_namespace(devices_api)
api.add_namespace(device_init_api)
api.add_namespace(device_initcheck_api)
api.add_namespace(device_syncto_api)
api.add_namespace(device_discover_api)
api.add_namespace(device_update_facts_api)
api.add_namespace(device_update_interfaces_api)
api.add_namespace(device_cert_api)
api.add_namespace(device_synchistory_api)
api.add_namespace(linknets_api)
api.add_namespace(linknet_api)
api.add_namespace(firmware_api)
api.add_namespace(interfaces_api)
api.add_namespace(job_api)
api.add_namespace(jobs_api)
api.add_namespace(joblock_api)
api.add_namespace(mgmtdomain_api)
api.add_namespace(mgmtdomains_api)
api.add_namespace(groups_api)
api.add_namespace(repository_api)
api.add_namespace(settings_api)
api.add_namespace(plugins_api)
api.add_namespace(system_api)
api.add_namespace(rbac_api)


# SocketIO on connect
@socketio.on("connect")
def socketio_on_connect():
    # get the token string
    token_string = request.args.get("jwt")
    if not token_string:
        return False
    # if oidc, get userinfo
    if auth_settings.OIDC_ENABLED:
        try:
            token = oauth_required.get_token_validator("bearer").authenticate_token(token_string)
            token_info = get_oauth_token_info(token)
            user = token_info[auth_settings.OIDC_USERNAME_ATTRIBUTE]
        except InvalidTokenError as e:
            logger.exception(e)
            return False
    # else decode the token and get the sub there
    else:
        try:
            user = decode(token_string, app.config["JWT_PUBLIC_KEY"], algorithms=[app.config["JWT_ALGORITHM"]])["sub"]
        except DecodeError as e:
            logger.exception(e)
            return False

    if user:
        logger.info("User: {} connected via socketio".format(user))
        return True
    else:
        return False


# SocketIO join event rooms
@socketio.on("events")
def socketio_on_events(data: dict):
    try:
        sub = SocketSubscription(**data)
    except ValidationError as e:
        emit("error", {"message": str(e)})
        return False

    join_room(sub.to_room())


@app.after_request
def add_deprecation_headers(response: Response) -> Response:
    if request.url_rule is None:
        return response
    deprecation = DEPRECATED_ENDPOINTS.get(request.url_rule.rule)
    if deprecation is None or request.method not in deprecation["methods"]:
        return response
    successor = deprecation["link"]
    for name, value in (request.view_args or {}).items():
        successor = successor.replace(f"<{name}>", quote(str(value), safe=""))
    response.headers["Deprecation"] = f"@{deprecation['deprecated_at']}"
    response.headers["Sunset"] = deprecation["sunset_at"]
    response.headers.add("Link", f'<{successor}>; rel="successor-version"')
    return response


# Log all requests, include username etc
@app.after_request
def log_request(response):
    user = ""
    url = request.url
    if "/auth/" in request.url:
        user = "User: unauthenticated, "
        url = request.url.split("?", 1)[0]  # don't log query params like code etc for auth requests
    elif "Authorization" not in request.headers:
        user = "User: unauthenticated, "
    elif request.method in ["GET", "POST", "PUT", "DELETE", "PATCH"]:
        try:
            if auth_settings.OIDC_ENABLED:
                token_string = str(request.headers.get("Authorization")).split(" ")[-1]
                token = oauth_required.get_token_validator("bearer").authenticate_token(token_string)
                token_info = get_oauth_token_info(token)
                if token_info is not None and auth_settings.OIDC_USERNAME_ATTRIBUTE in token_info:
                    user = "User: {} ({}), ".format(
                        get_oauth_token_info(token)[auth_settings.OIDC_USERNAME_ATTRIBUTE],
                        auth_settings.OIDC_USERNAME_ATTRIBUTE,
                    )
                elif token_info is not None and "client_id" in token_info:
                    user = "User: {} (client_id), ".format(get_oauth_token_info(token)["client_id"])
                else:
                    logger.warning("Could not get user info from token")
                    raise ValueError
            else:
                token_string = str(request.headers.get("Authorization")).split(" ")[-1]
                user = "User: {}, ".format(decode_token(token_string).get("sub"))
        except Exception:
            user = "User: unknown, "

    try:
        if request.headers.get("content-type") == "application/json":
            logger.info(
                "{}Method: {}, Status: {}, URL: {}, JSON: {}".format(
                    user, request.method, response.status_code, url, request.json
                )
            )
        else:
            logger.info("{}Method: {}, Status: {}, URL: {}".format(user, request.method, response.status_code, url))
    except Exception:
        pass
    return response
