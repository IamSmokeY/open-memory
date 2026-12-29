"""One server for everything: the viewer page, its data API, and MCP.

    /, /connect        the viewer page (sign-in, and allowing an AI app)
    /api/...           viewer data; each signed-in user sees only their own memory
    /mcp               MCP for AI apps; needs an agent token when sign-in is on
    /authorize, /token, /register, /revoke, /.well-known/...   agent sign-in (oauth.py)
    /health            for Cloud Run and uptime monitors
    /docs              API docs, local only

Settings: config.py and the README.
"""

import argparse
import asyncio
import json
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from mcp.server.auth.handlers import revoke as sdk_revoke
from mcp.server.auth.handlers.metadata import MetadataHandler
from mcp.server.auth.routes import build_metadata, cors_middleware
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.routing import Route
from starlette.staticfiles import StaticFiles

from . import home
from .auth import COOKIE, SESSION_DAYS, SignInError, ViewerAuth
from .config import database_target, frontend_dir, load_env_file, version
from .db import describe, open_database
from .embeddings import embedder_from_env
from .oauth import MAX_CLIENT_NAME, SCOPE, MemoryOAuthProvider
from .server import build_server
from .store import GraphError, GraphStore, NotFound
from .summaries import SummaryError, summarizer_from_env
from .telemetry import event, request_trace, setup_logging, started
from .users import SignedInAgentStore, UserStores


class _RevocationRequest(sdk_revoke.RevocationRequest):
    """The SDK's revocation form requires client_secret, which apps without one
    (Claude, ChatGPT, Codex: method "none") can't send, so their disconnects
    failed with a 400 and the app stayed listed. Optional, as in its token form."""

    client_secret: str | None = None


sdk_revoke.RevocationRequest = _RevocationRequest

NO_STORE = {"Cache-Control": "no-store"}


class SummaryRequest(BaseModel):
    subject: str | None = Field(None, max_length=64)
    range: str | None = Field(None, max_length=16)
    tz: str | None = Field(None, max_length=64)


class BriefRequest(BaseModel):
    period: str = Field(max_length=16)
    tz: str | None = Field(None, max_length=64)
    since: str | None = Field(None, max_length=40)


class ReportRequest(BaseModel):
    subject: str = Field(max_length=64)
    tz: str | None = Field(None, max_length=64)


class AskTurn(BaseModel):
    q: str = Field(max_length=500)
    a: str = Field(max_length=6000)


class AskImage(BaseModel):
    media_type: str = Field(pattern=r"^image/(jpeg|png|webp|gif)$")
    data: str = Field(max_length=4_000_000, pattern=r"^[A-Za-z0-9+/=]+$")  # base64


class AskRequest(BaseModel):
    question: str = Field(max_length=500)
    images: list[AskImage] = Field(default_factory=list, max_length=4)
    subject: str | None = Field(None, max_length=64)
    history: list[AskTurn] = Field(default_factory=list, max_length=6)
    tz: str | None = Field(None, max_length=64)
    focus: str | None = Field(None, max_length=64)


class PlanRequest(BaseModel):
    id: str = Field(max_length=64)
    status: str | None = Field(None, max_length=10)
    due: str | None = Field(None, max_length=40)


class UndoRequest(BaseModel):
    kind: str = Field(max_length=20)
    id: str = Field(max_length=64)
    before: str | None = Field(None, max_length=5000)
    rev: int | None = None


SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",  # the consent screen must never sit in someone else's frame
    "Referrer-Policy": "strict-origin-when-cross-origin",
}


def content_security_policy(auth_domain: str | None) -> str:
    """Scripts only from this site (plus Google's sign-in helper), so injected
    markup or a javascript: link can't run; no framing; nothing else loaded
    from elsewhere but fonts, profile pictures and Google sign-in."""
    sign_in_frame = f" https://{auth_domain}" if auth_domain else ""
    return "; ".join(
        [
            "default-src 'self'",
            "script-src 'self' https://apis.google.com",
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
            "font-src 'self' https://fonts.gstatic.com",
            "img-src 'self' data: blob: https://*.googleusercontent.com",
            "connect-src 'self' https://*.googleapis.com",
            f"frame-src https://apis.google.com https://accounts.google.com{sign_in_frame}",
            "object-src 'none'",
            "base-uri 'none'",
            "form-action 'self'",
            "frame-ancestors 'none'",
        ]
    )


log = logging.getLogger("open_memory")


def create_app(
    store: GraphStore,
    auth: ViewerAuth,
    public_url: str | None = None,
    users: UserStores | None = None,
    local_url: str = "http://localhost:8766",
) -> FastAPI:
    """`store` is the local memory, used by MCP and the viewer when sign-in
    is off; `users` hands each signed-in user their own memory."""
    if public_url and not auth.enabled:
        raise RuntimeError(
            "OPEN_MEMORY_PUBLIC_URL is set but sign-in isn't (OPEN_MEMORY_FIREBASE_CONFIG); refusing to start."
        )
    users = users or UserStores(store.db)
    base_url = (public_url or local_url).rstrip("/")
    oauth = None
    if auth.enabled:
        oauth = MemoryOAuthProvider(store.db, base_url)
        settings = AuthSettings(
            issuer_url=base_url,
            resource_server_url=oauth.resource,
            validate_token_resource=True,
            required_scopes=[SCOPE],
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]
            ),
            revocation_options=RevocationOptions(enabled=True),
        )

        async def app_name(client_id: str) -> str | None:
            client = await oauth.get_client(client_id)
            name = (client.client_name or "").strip()[:MAX_CLIENT_NAME] if client else ""
            # Reserve built-in author names to prevent impersonation.
            reserved = ("system", "agent", "open memory", "an ai app")
            return name if name and name.casefold() not in reserved else None

        mcp = build_server(SignedInAgentStore(users, app_name), settings, oauth)

        async def apps_changed(uid: str) -> None:
            await users.for_user(uid).update_root(apps=await oauth.connected_apps(uid))

        oauth.on_apps_changed = apps_changed
    else:
        mcp = build_server(store)
    secure_cookies = bool(public_url and public_url.startswith("https://"))

    # Deployed MCP uses token auth; DNS-rebinding checks apply only locally.
    if public_url:
        security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    else:
        security = TransportSecuritySettings(
            allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*"],
            allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"],
        )
    # Firebase Hosting buffers responses, so MCP must not hold streams open.
    mcp_app = mcp.streamable_http_app(
        streamable_http_path="/mcp", transport_security=security, stateless_http=True, json_response=True
    )
    # Reject unsupported listening streams immediately.
    mcp_app.router.routes.insert(
        0,
        Route(
            "/mcp",
            endpoint=lambda _: Response(status_code=405, headers={"Allow": "POST"}),
            methods=["GET"],
        ),
    )
    if oauth is not None:
        metadata = build_metadata(
            settings.issuer_url, None, settings.client_registration_options, settings.revocation_options
        )
        metadata.client_id_metadata_document_supported = True
        # Document clients use public-client authentication for revocation too.
        methods = ["client_secret_post", "client_secret_basic", "none"]
        metadata.token_endpoint_auth_methods_supported = methods
        metadata.revocation_endpoint_auth_methods_supported = methods
        mcp_app.router.routes.insert(
            0,
            Route(
                "/.well-known/oauth-authorization-server",
                endpoint=cors_middleware(MetadataHandler(metadata).handle, ["GET", "OPTIONS"]),
                methods=["GET", "OPTIONS"],
            ),
        )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await store.db.open()
        # Warm up before startup completes; Cloud Run may suspend idle CPU.
        embedders = {e for e in (store.embedder, users.embedder if users else None) if e}
        await asyncio.gather(*(e.warm_up() for e in embedders))
        started(database=store.db.kind, embeddings=bool(embedders), sign_in=auth.enabled)
        sweeper = asyncio.create_task(_sweep(auth, oauth))
        try:
            async with mcp.session_manager.run():
                yield
        finally:
            sweeper.cancel()
            await store.db.close()

    local = public_url is None
    app = FastAPI(
        title="Open Memory",
        description="Viewer data API. Agents use MCP at /mcp, which is not listed here.",
        lifespan=lifespan,
        docs_url="/docs" if local else None,
        redoc_url=None,
        openapi_url="/openapi.json" if local else None,
    )
    if local:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "[::1]", "::1"])

    policy = content_security_policy((auth.firebase_config or {}).get("authDomain"))

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("Content-Security-Policy", policy)
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        if request.url.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")  # never in a shared cache
        return response

    @app.middleware("http")
    async def traced(request: Request, call_next):
        """Our log lines carry the request's trace, so they sit under it in the log viewer."""
        with request_trace(request.headers.get("x-cloud-trace-context")):
            return await call_next(request)

    @app.middleware("http")
    async def same_site_writes(request: Request, call_next):
        """Changes to the viewer's data come from this site's own page only.

        Without this, another site could post a form that signs a visitor in
        to the attacker's account (so their AI saves into it) or sign them
        out. Browsers name where a request came from in Origin and
        Sec-Fetch-Site; requests without them (curl, scripts) aren't
        browsers riding someone's cookie."""
        if request.method in ("POST", "PUT", "PATCH", "DELETE") and request.url.path.startswith("/api/"):
            site = request.headers.get("sec-fetch-site")
            origin = request.headers.get("origin")
            own = (public_url or f"{request.url.scheme}://{request.headers.get('host', '')}").rstrip("/")
            if (site and site not in ("same-origin", "none")) or (origin and origin.rstrip("/") != own):
                return JSONResponse({"error": "Requests must come from this site."}, status_code=403)
            if request.method == "POST" and "application/json" not in request.headers.get("content-type", ""):
                return JSONResponse({"error": "Send JSON."}, status_code=415)
        return await call_next(request)

    web = frontend_dir()
    page, logo = web / "index.html", web / "logo.svg"

    def session_token(request: Request) -> str | None:
        return request.cookies.get(COOKIE)

    async def signed_in_profile(request: Request) -> dict:
        profile = await auth.profile(session_token(request))
        if profile is None:
            raise HTTPException(401, "Sign in first.")
        return profile

    async def user_store(request: Request) -> GraphStore:
        """The signed-in user's own memory; the only memory when sign-in is off."""
        if not auth.enabled:
            return store
        return users.for_user((await signed_in_profile(request))["uid"])

    #  Public

    @app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse, include_in_schema=False)
    @app.get("/connect", response_class=HTMLResponse, include_in_schema=False)
    def index() -> Response:
        return HTMLResponse(page.read_bytes(), headers=NO_STORE)

    @app.api_route("/app.js", methods=["GET", "HEAD"], include_in_schema=False)
    def app_js() -> Response:
        return Response((web / "app.js").read_bytes(), media_type="text/javascript", headers=NO_STORE)

    app.mount("/vendor", StaticFiles(directory=web / "vendor"), name="vendor")

    @app.api_route("/logo.svg", methods=["GET", "HEAD"], include_in_schema=False)
    def logo_svg() -> Response:
        return Response(logo.read_bytes(), media_type="image/svg+xml")

    def serve_icon(name: str, media_type: str) -> None:
        def icon() -> Response:
            return Response(
                (web / name).read_bytes(), media_type=media_type, headers={"Cache-Control": "max-age=86400"}
            )

        app.add_api_route(f"/{name}", icon, methods=["GET", "HEAD"], include_in_schema=False)

    serve_icon("favicon.ico", "image/x-icon")
    serve_icon("apple-touch-icon.png", "image/png")
    serve_icon("icon-192.png", "image/png")
    serve_icon("icon-512.png", "image/png")
    serve_icon("icon-maskable-512.png", "image/png")
    serve_icon("manifest.webmanifest", "application/manifest+json")  # lets browsers install the app
    serve_icon("og-image.png", "image/png")  # the picture in link previews

    @app.get("/health", tags=["ops"])
    @app.head("/health", include_in_schema=False)
    async def health() -> Response:
        """Alive and able to reach the database."""
        try:
            await store.db.ping()
        except Exception as exc:  # any failure here means "not healthy"
            log.warning("health check failed: %s", exc)  # details in the log, not to the public
            return JSONResponse({"status": "error", "database": "unreachable"}, status_code=503, headers=NO_STORE)
        return JSONResponse({"status": "ok", "database": "ok", "version": version()}, headers=NO_STORE)

    @app.get("/api/me", tags=["auth"])
    async def me(request: Request) -> dict:
        profile = await auth.profile(session_token(request)) if auth.enabled else None
        return {
            "auth_enabled": auth.enabled,
            "firebase": auth.firebase_config,
            "signed_in": not auth.enabled or profile is not None,
            "profile": profile,
            "version": version(),
        }

    @app.post("/api/session", tags=["auth"])
    async def sign_in(request: Request) -> Response:
        try:
            body = await request.json()
        except ValueError:
            body = {}
        try:
            token, profile = await auth.sign_in(str((body or {}).get("token", "")))
        except SignInError as exc:
            # A reason, never the message: a rejected token's error can quote the token.
            rejected = exc.__cause__ is not None
            event(
                "sign_in",
                logging.WARNING,
                outcome="error",
                reason="invalid_token" if rejected else str(exc),  # else one of auth.py's fixed sentences
                error_type=type(exc.__cause__).__name__ if rejected else None,
            )
            return JSONResponse({"error": str(exc)}, status_code=403)
        event("sign_in", outcome="success", user=profile["uid"])
        try:
            await users.for_user(profile["uid"]).update_root(
                account={"user_id": profile["uid"], "email": profile["email"]},
                apps=await oauth.connected_apps(profile["uid"]) if oauth else None,
            )
        except Exception:  # signed in either way; Root catches up next time
            log.exception("couldn't update Root on sign-in")
        response = JSONResponse({"profile": profile})
        response.set_cookie(
            COOKIE, token, max_age=SESSION_DAYS * 86400, httponly=True, samesite="lax", secure=secure_cookies
        )
        return response

    @app.post("/api/logout", tags=["auth"])
    async def sign_out(request: Request) -> Response:
        await auth.sign_out(session_token(request))
        response = JSONResponse({"ok": True})
        response.delete_cookie(COOKIE, httponly=True, samesite="lax", secure=secure_cookies)
        return response

    #  Viewer data (signed in)

    # Authenticate at router level so new data routes are protected too.
    data = APIRouter(prefix="/api", dependencies=[Depends(user_store)], tags=["memory"])

    @data.get("/graph")
    async def graph(mine: GraphStore = Depends(user_store)) -> Response:
        return JSONResponse(await mine.export_graph(), headers=NO_STORE)

    @data.get("/feed")
    async def feed(
        before: str | None = None,
        type: str | None = None,
        about: str | None = None,
        by: str | None = None,
        mine: GraphStore = Depends(user_store),
    ) -> Response:
        """The memory feed, newest first, a page at a time (see GraphStore.feed)."""
        try:
            return JSONResponse(await mine.feed(before, type, about, by), headers=NO_STORE)
        except GraphError as exc:
            raise HTTPException(400, str(exc)) from exc

    @data.get("/changes")
    async def changes(since: int = Query(0, ge=0, le=2**62), mine: GraphStore = Depends(user_store)) -> Response:
        """What changed after change number `since` (from /graph or the last
        call), so the page patches its graph instead of reloading it."""
        return JSONResponse(await mine.changes_since(since), headers=NO_STORE)

    @data.get("/node/{node_id}")
    async def node(node_id: str, mine: GraphStore = Depends(user_store)) -> dict:
        found = (await mine.get_nodes([node_id]))["nodes"]
        if not found:
            raise HTTPException(404, str(NotFound(f"node {node_id!r} does not exist.")))
        return found[0]

    @data.get("/summary")
    async def summary(
        subject: str | None = None,
        range: str | None = None,
        tz: str | None = Query(None, max_length=64),
        mine: GraphStore = Depends(user_store),
    ) -> Response:
        """The stored summary of a subject or a range; never writes one (see GraphStore.summary)."""
        try:
            return JSONResponse(await mine.summary(subject, range, tz), headers=NO_STORE)
        except NotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except GraphError as exc:
            raise HTTPException(400, str(exc)) from exc

    @data.post("/summary")
    async def write_summary(body: SummaryRequest, mine: GraphStore = Depends(user_store)) -> Response:
        """The same, writing it first if it's missing or stale."""
        try:
            out = await mine.summary(body.subject, body.range, body.tz, write=True)
        except NotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except GraphError as exc:
            raise HTTPException(400, str(exc)) from exc
        except SummaryError as exc:
            raise HTTPException(503, str(exc)) from exc
        return JSONResponse(out, headers=NO_STORE)

    async def _home(call) -> Response:
        """A home.py call as a response, its errors as the viewer expects them."""
        try:
            return JSONResponse(await call, headers=NO_STORE)
        except NotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except GraphError as exc:
            raise HTTPException(400, str(exc)) from exc
        except SummaryError as exc:
            raise HTTPException(503, str(exc)) from exc

    @data.get("/home")
    async def home_page_data(
        tz: str | None = Query(None, max_length=64),
        since: str | None = Query(None, max_length=40),
        mine: GraphStore = Depends(user_store),
    ) -> Response:
        """What the home page shows without any writing (home.home)."""
        return await _home(home.home(mine, tz, since))

    @data.get("/trend")
    async def trend(
        tz: str | None = Query(None, max_length=64),
        days: int = Query(30, ge=7, le=120),
        mine: GraphStore = Depends(user_store),
    ) -> Response:
        """Each project's memories a day over the last days (home.trend)."""
        return await _home(home.trend(mine, tz, days))

    @data.post("/brief")
    async def brief(body: BriefRequest, mine: GraphStore = Depends(user_store)) -> Response:
        """What changed in a period; written when it's missing or its memories changed."""
        return await _home(home.brief(mine, body.period, body.tz, body.since))

    @data.get("/subject/{subject_id}")
    async def subject(
        subject_id: str, tz: str | None = Query(None, max_length=64), mine: GraphStore = Depends(user_store)
    ) -> Response:
        return await _home(home.subject(mine, subject_id, tz))

    @data.post("/report")
    async def report(body: ReportRequest, mine: GraphStore = Depends(user_store)) -> Response:
        """Where a subject stands; written when it's missing or its memories changed."""
        return await _home(home.report(mine, body.subject, body.tz))

    @data.post("/ask")
    async def ask(body: AskRequest, mine: GraphStore = Depends(user_store)) -> Response:
        """An answer from the memories closest to the question."""
        history = [turn.model_dump() for turn in body.history]
        return await _home(home.ask(mine, body.question, body.subject, history, body.tz, body.focus))

    @data.get("/skills")
    async def skills() -> Response:
        """What the agent can run as a whole when its name is typed after a slash."""
        listed = [
            {"name": k, "title": v["title"], "about": v["about"]} for k, v in home.SKILLS.items() if not v.get("hidden")
        ]
        return JSONResponse({"skills": listed}, headers=NO_STORE)

    @data.post("/ask/stream")
    async def ask_stream(body: AskRequest, s: GraphStore = Depends(user_store)) -> Response:
        """The same reply as server-sent events, as it is written."""

        async def events() -> AsyncIterator[bytes]:
            try:
                async for item in home.converse(
                    s,
                    body.question,
                    body.subject,
                    [t.model_dump() for t in body.history],
                    body.tz,
                    body.focus,
                    [i.model_dump() for i in body.images],
                ):
                    yield f"data: {json.dumps(item)}\n\n".encode()
            except (GraphError, SummaryError) as exc:
                home._trace({"said": body.question, "selected": body.subject or body.focus, "error": str(exc)})
                yield f"data: {json.dumps({'type': 'error', 'text': str(exc)})}\n\n".encode()

        headers = NO_STORE | {"X-Accel-Buffering": "no"}
        return StreamingResponse(events(), media_type="text/event-stream", headers=headers)

    @data.get("/dream")
    async def dream_state(s: GraphStore = Depends(user_store)) -> Response:
        """Whether a dream is running, so a page that was reloaded can pick it up again."""
        return JSONResponse(home.dreaming(s.owner), headers=NO_STORE)

    @data.get("/dream/stream")
    async def dream_stream(s: GraphStore = Depends(user_store)) -> Response:
        """The running dream from its start: what it has done so far, then the rest as it happens."""

        async def events() -> AsyncIterator[bytes]:
            try:
                async for item in home.follow(s.owner):
                    yield f"data: {json.dumps(item)}\n\n".encode()
            except GraphError as exc:
                yield f"data: {json.dumps({'type': 'error', 'text': str(exc)})}\n\n".encode()

        return StreamingResponse(
            events(), media_type="text/event-stream", headers=NO_STORE | {"X-Accel-Buffering": "no"}
        )

    @data.post("/plan")
    async def plan_change(body: PlanRequest, s: GraphStore = Depends(user_store)) -> Response:
        """Tick a plan off, drop it, reopen it or move its date, straight from the list."""
        return await _home(home.plan(s, body.id, body.status, body.due))

    @data.post("/undo")
    async def undo_change(body: UndoRequest, s: GraphStore = Depends(user_store)) -> Response:
        return await _home(home.undo(s, body.model_dump()))

    @data.get("/search")
    async def search(q: str = "", mine: GraphStore = Depends(user_store)) -> dict:
        try:
            return await mine.search(q, limit=12, snippets=True, prefix=True)
        except GraphError:
            return {"nodes": []}

    app.include_router(data)

    #  Allowing an AI app (agent sign-in)

    if oauth is not None:

        @app.get("/api/connect/{request_id}", tags=["auth"])
        async def connect_request(request_id: str, profile: dict = Depends(signed_in_profile)) -> dict:
            """Which app is asking, for the consent screen."""
            found = await oauth.pending(request_id)
            if found is None:
                raise HTTPException(404, "This request has expired. Start connecting again from your AI app.")
            return found | {"account": profile["email"]}

        @app.post("/api/connect/{request_id}", tags=["auth"])
        async def connect_decision(
            request_id: str, request: Request, profile: dict = Depends(signed_in_profile)
        ) -> dict:
            body = await request.json()
            redirect = await oauth.decide(request_id, profile["uid"], allow=bool(body.get("allow")))
            if redirect is None:
                raise HTTPException(404, "This request has expired. Start connecting again from your AI app.")
            event("app_decision", user=profile["uid"], allowed=bool(body.get("allow")))
            return {"redirect": redirect}

        @app.get("/api/apps", tags=["auth"])
        async def connected_apps(profile: dict = Depends(signed_in_profile)) -> dict:
            """This person's connected AI apps."""
            return {"apps": await oauth.connected_apps(profile["uid"])}

        @app.patch("/api/apps/{grant_id}", tags=["auth"])
        async def rename_app(grant_id: str, body: dict, profile: dict = Depends(signed_in_profile)) -> dict:
            """Name one connection, or clear its name with an empty one."""
            name = body.get("name")
            if not isinstance(name, str):
                raise HTTPException(422, "name must be text.")
            if not await oauth.rename(profile["uid"], grant_id, name):
                raise HTTPException(404, "That app isn't connected.")
            return {"ok": True}

        @app.delete("/api/apps/{grant_id}", tags=["auth"])
        async def disconnect_app(grant_id: str, profile: dict = Depends(signed_in_profile)) -> dict:
            if not await oauth.disconnect(profile["uid"], grant_id):
                raise HTTPException(404, "That app isn't connected.")
            event("app_disconnected", user=profile["uid"])
            return {"ok": True}

    # Mount last so MCP does not shadow other routes.
    app.mount("/", mcp_app)
    return app


async def _sweep(auth: ViewerAuth, oauth: MemoryOAuthProvider | None) -> None:
    """Hourly: delete sign-ins and agent requests, codes and tokens that have
    expired, so these tables don't only ever grow."""
    while True:
        try:
            if auth.enabled:
                await auth.cleanup()
            if oauth is not None:
                await oauth.cleanup()
        except Exception as exc:  # never take the server down over cleanup
            log.warning("cleanup failed: %s", exc)
        await asyncio.sleep(3600)


def _load_json(value: str | None) -> dict | None:
    if not value:
        return None
    value = value.strip()
    return json.loads(value if value.startswith("{") else Path(value).expanduser().read_text())


def main() -> None:
    load_env_file()
    parser = argparse.ArgumentParser(description="Open Memory server: viewer, API and MCP")
    parser.add_argument(
        "--db", help="SQLite file or postgresql:// URL (default: OPEN_MEMORY_DATABASE_URL, OPEN_MEMORY_DB)"
    )
    # Cloud Run sets PORT and connects from outside the container.
    cloud_port = os.environ.get("PORT")
    every_interface = "0.0.0.0"  # noqa: S104 - Cloud Run reaches the container from outside it
    default_host = every_interface if cloud_port else "127.0.0.1"
    parser.add_argument("--host", default=os.environ.get("OPEN_MEMORY_HOST", default_host))
    parser.add_argument("--port", type=int, default=int(os.environ.get("OPEN_MEMORY_PORT", cloud_port or "8766")))
    parser.add_argument("--public-url", default=os.environ.get("OPEN_MEMORY_PUBLIC_URL"))
    parser.add_argument(
        "--firebase-config",
        default=os.environ.get("OPEN_MEMORY_FIREBASE_CONFIG"),
        help="Firebase web config: JSON, or a path to a JSON file",
    )
    args = parser.parse_args()

    setup_logging()
    firebase_config = _load_json(args.firebase_config)
    loopback = args.host in ("127.0.0.1", "localhost", "::1")
    if not loopback and not firebase_config and os.environ.get("OPEN_MEMORY_ALLOW_OPEN") != "1":
        raise SystemExit(
            f"Refusing to listen on {args.host} without sign-in: anyone on the network could read the memory. "
            "Use --host 127.0.0.1, set OPEN_MEMORY_FIREBASE_CONFIG, or set OPEN_MEMORY_ALLOW_OPEN=1 if you mean it."
        )
    db = open_database(database_target(args.db))
    auth = ViewerAuth(firebase_config, db)
    embedder = embedder_from_env()
    summarizer = summarizer_from_env()
    app = create_app(
        GraphStore(db, owner="local", embedder=embedder, summarizer=summarizer),
        auth,
        args.public_url,
        UserStores(db, embedder, summarizer),
        local_url=f"http://localhost:{args.port}",
    )
    mode = f"sign-in on ({auth.firebase_config['projectId']})" if auth.enabled else "local mode, no sign-in"
    meaning = "embeddings on" if embedder else "embeddings off"
    print(f"Open Memory: http://{args.host}:{args.port}  (viewer /, MCP /mcp; {mode}; {describe(db)}; {meaning})")
    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        log_level="warning",
        log_config=None,  # uvicorn's own lines go through setup_logging's handler too
        proxy_headers=True,
        timeout_graceful_shutdown=5,
    )


if __name__ == "__main__":
    main()
