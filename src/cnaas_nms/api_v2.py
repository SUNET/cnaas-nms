import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from html import escape

from fastapi import FastAPI
from fastapi.openapi.docs import swagger_ui_default_parameters
from fastapi.responses import HTMLResponse, RedirectResponse

from cnaas_nms.api.v2 import router
from cnaas_nms.db.session import close_async_db


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    try:
        yield
    finally:
        await close_async_db()


app = FastAPI(
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    title="CNaaS-NMS API",
    description="CNaaS-NMS API",
    version="2.0.0",
    openapi_url="/api/v2/openapi.json",
    swagger_ui_parameters={
        "urls": [
            {"url": "/api/v1.0/swagger.json", "name": "v1"},
            {"url": "/api/v2/openapi.json", "name": "v2"},
        ],
        "urls.primaryName": "v2",
        "displayRequestDuration": True,
        "validatorUrl": None,
        "layout": "StandaloneLayout",
        "requestInterceptor": """(request) => {
            const token = localStorage.getItem("token");
            const hasAuthorization = Object.keys(request.headers).some(
                name => name.toLowerCase() === "authorization"
            );
            if (token && !hasAuthorization) {
                request.headers.Authorization = `Bearer ${token}`;
            }
            return request;
        }""",
    },
)
app.include_router(router)


@app.get("/api/docs", include_in_schema=False)
def swagger_docs() -> HTMLResponse:
    parameters = {**swagger_ui_default_parameters, **(app.swagger_ui_parameters or {})}
    # Callbacks must be emitted as JavaScript functions, not JSON strings.
    request_interceptor = parameters.pop("requestInterceptor")
    parameters["url"] = app.openapi_url
    config = json.dumps(parameters).replace("<", "\\u003c")
    return HTMLResponse(
        f"""<!DOCTYPE html>
<html>
<head>
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>{escape(app.title)} - Swagger UI</title>
    <link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui.css">
</head>
<body>
    <div id="swagger-ui"></div>
    <script src="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui-bundle.js"></script>
    <script src="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui-standalone-preset.js"></script>
    <script>
        const config = {config};
        config.presets = [SwaggerUIBundle.presets.apis, SwaggerUIStandalonePreset];
        config.requestInterceptor = {request_interceptor};
        config.oauth2RedirectUrl = window.location.origin + "/api/docs/oauth2-redirect";
        window.ui = SwaggerUIBundle(config);
    </script>
</body>
</html>"""
    )


@app.get("/api/docs/", include_in_schema=False)
@app.get("/api/v2/docs", include_in_schema=False)
@app.get("/api/v2/redoc", include_in_schema=False)
def redirect_docs() -> RedirectResponse:
    return RedirectResponse("/api/docs", status_code=308)
