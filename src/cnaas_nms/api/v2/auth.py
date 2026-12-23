from typing import Annotated

import jwt
from authlib.oauth2.rfc6749 import OAuth2Request
from fastapi import HTTPException, Request, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jwt.exceptions import InvalidKeyError, InvalidTokenError

from cnaas_nms.app_settings import api_settings, auth_settings
from cnaas_nms.tools.oidc.token import Token
from cnaas_nms.tools.security import MyBearerTokenValidator
from cnaas_nms.version import __api_version__

bearer = HTTPBearer(auto_error=False)


def require_login(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Security(bearer)],
) -> str | None:
    if not auth_settings.OIDC_ENABLED and not api_settings.JWT_ENABLED:
        return "admin"

    token_string = credentials.credentials if credentials else None
    if not auth_settings.OIDC_ENABLED and token_string is None:
        token_string = request.query_params.get("jwt")
    if not token_string:
        raise HTTPException(status_code=401, detail="Bearer token required", headers={"WWW-Authenticate": "Bearer"})

    try:
        if auth_settings.OIDC_ENABLED:
            validator = MyBearerTokenValidator()
            token = validator.authenticate_token(token_string)
            # The existing permission validator expects the v1 prefix; rules use versionless paths.
            permission_path = f"/api/{__api_version__}{request.url.path.removeprefix('/api/v2')}"
            permission_url = request.url.replace(path=permission_path)
            oauth_request = OAuth2Request(request.method, str(permission_url), headers=dict(request.headers))
            validator.validate_token(token, None, oauth_request)
            if isinstance(token, Token):
                identity = (
                    token.decoded_token.get(auth_settings.OIDC_USERNAME_ATTRIBUTE)
                    or token.decoded_token.get("client_id")
                    or token.decoded_token.get("sub")
                )
                if isinstance(identity, str) and identity:
                    return identity
        else:
            claims = jwt.decode(
                token_string,
                api_settings.JWT_CERT.read_text(),
                algorithms=["ES256"],
                options={"require": ["sub"], "verify_aud": False},
            )
            if claims.get("type", "access") != "access":
                raise HTTPException(status_code=401, detail="Access token required")
            return claims["sub"]
    except (InvalidTokenError, InvalidKeyError) as exc:
        raise HTTPException(
            status_code=401, detail="Invalid or expired token", headers={"WWW-Authenticate": "Bearer"}
        ) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="You don't have permission to execute this call") from exc
    return None
