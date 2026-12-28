from __future__ import annotations

import time
from urllib.parse import urlsplit

from authlib.common.errors import AuthlibBaseError
from authlib.integrations.starlette_client import OAuth
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse, RedirectResponse
from httpx import HTTPError
from starlette.middleware.sessions import SessionMiddleware

from .state import Config, Store

SESSION_SECONDS = 12 * 60 * 60


def configure_auth(app: FastAPI, config: Config, store: Store) -> None:
    settings = (
        config.oidc_issuer,
        config.oidc_client_id,
        config.oidc_client_secret,
        config.session_secret,
        config.public_url,
    )
    enabled = any(settings)
    if enabled:
        if not all(settings):
            raise ValueError("OIDC requires issuer, client ID, client secret, session secret, and public URL")
        if len(config.session_secret) < 32:
            raise ValueError("ACCESSION_SESSION_SECRET must contain at least 32 random characters")
        for value in (config.oidc_issuer, config.public_url):
            parsed = urlsplit(value)
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or parsed.username
                or parsed.password
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError("OIDC issuer and public URL must be HTTPS URLs without credentials or query strings")
        if urlsplit(config.public_url).path not in {"", "/"}:
            raise ValueError("ACCESSION_PUBLIC_URL must be an HTTPS origin without a path")
        oauth = OAuth()
        client = oauth.register(
            "oidc",
            client_id=config.oidc_client_id,
            client_secret=config.oidc_client_secret,
            server_metadata_url=config.oidc_issuer.rstrip("/") + "/.well-known/openid-configuration",
            client_kwargs={"scope": "openid", "code_challenge_method": "S256", "timeout": 15},
        )
        app.state.oidc = client

    async def authenticate(request: Request) -> None:
        request.state.user_id = None
        if not enabled or request.url.path in {"/health", "/health/ready", "/auth/login", "/auth/callback"}:
            return
        user_id = request.session.get("user_id")
        expires_at = request.session.get("expires_at", 0)
        if not isinstance(user_id, str) or not isinstance(expires_at, (int, float)) or expires_at <= time.time():
            request.session.clear()
            raise HTTPException(401, "sign in required")
        try:
            store.user(user_id)
        except KeyError as error:
            request.session.clear()
            raise HTTPException(401, "sign in required") from error
        request.state.user_id = user_id
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            # Check the origin even for same-site sibling hosts; SameSite alone does not isolate them.
            origin = request.headers.get("origin")
            if origin is None:
                try:
                    referer = urlsplit(request.headers.get("referer", ""))
                    origin = f"{referer.scheme}://{referer.netloc}"
                except ValueError:
                    origin = ""
            if origin != config.public_url.rstrip("/"):
                raise HTTPException(403, "same-origin request required")

    async def authorize_job(request: Request) -> None:
        if not enabled:
            request.state.user_id = None
            return
        job_id = request.path_params.get("job_id")
        if job_id is not None:
            try:
                job = store.get(job_id)
            except KeyError as error:
                raise HTTPException(404, "job not found") from error
            if job["user_id"] != request.state.user_id:
                raise HTTPException(404, "job not found")

    app.router.dependencies.append(Depends(authorize_job))

    if not enabled:
        return

    @app.middleware("http")
    async def private_responses(request: Request, call_next):
        try:
            if not request.url.path.startswith("/static/"):
                await authenticate(request)
        except HTTPException as error:
            response = await auth_error(request, error)
        else:
            response = await call_next(request)
        if not request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    app.add_middleware(
        SessionMiddleware,
        secret_key=config.session_secret,
        session_cookie="__Host-accession",
        max_age=SESSION_SECONDS,
        same_site="lax",
        https_only=True,
    )

    @app.exception_handler(HTTPException)
    async def auth_error(request: Request, error: HTTPException):
        if error.status_code == 401 and not request.url.path.startswith("/api/"):
            if request.headers.get("hx-request") == "true":
                return JSONResponse(
                    {"detail": "sign in required"}, status_code=401, headers={"HX-Redirect": "/auth/login"}
                )
            return RedirectResponse("/auth/login", status_code=303)
        return await http_exception_handler(request, error)

    @app.get("/auth/login")
    async def login(request: Request):
        request.session.clear()
        try:
            metadata = await client.load_server_metadata()
            if metadata.get("issuer") != config.oidc_issuer:
                raise ValueError("discovery issuer does not match configured issuer")
            for name in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
                endpoint = urlsplit(metadata.get(name, ""))
                if endpoint.scheme != "https" or not endpoint.hostname or endpoint.username or endpoint.password:
                    raise ValueError("OIDC endpoints must use HTTPS without credentials")
            return await client.authorize_redirect(request, config.public_url.rstrip("/") + "/auth/callback")
        except (AuthlibBaseError, HTTPError, KeyError, ValueError, RuntimeError) as error:
            request.session.clear()
            raise HTTPException(503, "identity provider unavailable") from error

    @app.get("/auth/callback")
    async def callback(request: Request) -> RedirectResponse:
        try:
            token = await client.authorize_access_token(
                request, claims_options={"iss": {"essential": True, "value": config.oidc_issuer}}
            )
            claims = token.get("userinfo")
            if (
                not token.get("id_token")
                or not isinstance(claims, dict)
                or claims.get("iss") != config.oidc_issuer
                or not isinstance(claims.get("sub"), str)
                or not claims["sub"]
            ):
                raise ValueError("missing verified identity")
        except (AuthlibBaseError, HTTPError, KeyError, ValueError, RuntimeError) as error:
            request.session.clear()
            raise HTTPException(400, "OIDC sign-in failed; start a new sign-in") from error
        user = store.oidc_user(config.oidc_issuer, claims["sub"])
        request.session.clear()
        request.session.update(user_id=user["id"], expires_at=int(time.time()) + SESSION_SECONDS)
        return RedirectResponse("/", status_code=303)

    @app.post("/auth/logout")
    async def logout(request: Request) -> RedirectResponse:
        request.session.clear()
        return RedirectResponse("/", status_code=303)

    @app.get("/api/me")
    def me(request: Request) -> dict[str, object]:
        return {"id": request.state.user_id}
