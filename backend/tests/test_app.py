"""The one server: viewer page, sign-in gate, data API, and MCP over HTTP."""

import asyncio
import base64
import hashlib
import secrets
import socket
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlparse

import httpx2
import pytest
import uvicorn
from conftest import FakeEmbedder
from mcp import Client
from mcp.client.auth import AuthorizationCodeResult, OAuthClientProvider
from mcp.client.streamable_http import streamable_http_client
from mcp.server.auth.provider import AuthorizationParams, TokenError
from mcp.shared.auth import OAuthClientInformationFull, OAuthClientMetadata

from open_memory import oauth as oauth_module
from open_memory.app import create_app
from open_memory.auth import SignInError, ViewerAuth
from open_memory.db import open_database
from open_memory.oauth import MemoryOAuthProvider
from open_memory.store import GraphStore
from open_memory.users import UserStores

ACCOUNTS = {
    "good": {
        "sub": "uidMe",
        "email": "Me@Example.com",
        "email_verified": True,
        "name": "Me",
        "picture": "https://x/p.png",
    },
    "stranger": {"sub": "uidWho", "email": "who@else.com", "email_verified": True, "name": "Who"},
    "unverified": {"sub": "uidX", "email": "me@example.com", "email_verified": False},
    "bad-uid": {"sub": "../../etc", "email": "a@b.com", "email_verified": True},
}


def fake_google(token):
    if token not in ACCOUNTS:
        raise SignInError("Couldn't confirm that sign-in. Try again.")
    return ACCOUNTS[token]


FIREBASE = {"apiKey": "public-key", "authDomain": "demo.firebaseapp.com", "projectId": "demo"}


def make(tmp_path, firebase=None):
    db = open_database(tmp_path / "m.db")
    store = GraphStore(db)
    return store, create_app(store, ViewerAuth(firebase, db, verify=fake_google))


@asynccontextmanager
async def client(app):
    """The app in-process: start-up, a browser that keeps cookies, shutdown."""
    async with app.router.lifespan_context(app):
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://localhost") as c:
            yield c


@asynccontextmanager
async def serving(app):
    """The app on a real port, in this test's event loop."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.05)
    try:
        yield f"http://localhost:{port}"
    finally:
        server.should_exit = True
        await task


async def test_page_logo_and_local_mode(tmp_path):
    _, app = make(tmp_path)
    async with client(app) as c:
        assert "Open Memory" in (await c.get("/")).text
        assert (await c.head("/")).status_code == 200  # health checks often use HEAD
        assert (await c.get("/logo.svg")).headers["content-type"].startswith("image/svg+xml")
        assert (await c.get("/api/me")).json() == {
            "auth_enabled": False,
            "firebase": None,
            "signed_in": True,
            "profile": None,
            "version": "dev",
        }
        graph = (await c.get("/api/graph")).json()
        assert {n["id"] for n in graph["nodes"]} >= {"root", "me"}
        assert (await c.get("/api/node/me")).json()["label"] == "Me"
        assert (await c.get("/api/node/ghost")).status_code == 404


async def test_sign_in_gate(tmp_path):
    _, app = make(tmp_path, firebase=FIREBASE)
    async with client(app) as c:
        assert (await c.get("/")).status_code == 200  # the page itself is public
        for path in ("/api/graph", "/api/node/me", "/api/search?q=x"):
            assert (await c.get(path)).status_code == 401, path
        me = (await c.get("/api/me")).json()
        assert me["auth_enabled"] and not me["signed_in"] and me["firebase"] == FIREBASE

        r = await c.post("/api/session", json={"token": "good"})
        assert r.status_code == 200 and r.json()["profile"]["email"] == "me@example.com"
        cookie = r.headers["set-cookie"]
        assert cookie.startswith("__session=") and "HttpOnly" in cookie and "samesite=lax" in cookie.lower()

        assert (await c.get("/api/graph")).status_code == 200  # the client keeps the cookie
        assert (await c.get("/api/me")).json()["profile"]["name"] == "Me"
        await c.post("/api/logout", json={})
        assert (await c.get("/api/graph")).status_code == 401


@pytest.mark.parametrize("credential", ["unverified", "forged", "bad-uid"])
async def test_sign_in_refused(tmp_path, credential):
    _, app = make(tmp_path, firebase=FIREBASE)
    async with client(app) as c:
        r = await c.post("/api/session", json={"token": credential})
        assert r.status_code == 403 and r.json()["error"] and "set-cookie" not in r.headers


async def test_mcp_over_http_shares_the_store(tmp_path):
    """An agent writes over /mcp on the real server; the viewer API sees it."""
    _, app = make(tmp_path)
    async with serving(app) as base:
        async with Client(f"{base}/mcp") as c:
            tools = {t.name for t in (await c.list_tools()).tools}
            r = await c.call_tool("add_entity", {"name": "Via HTTP", "type": "project"})
            node = r.structured_content["entity"]
        assert {"memory_search", "remember", "forget"} <= tools
        async with httpx2.AsyncClient() as http:
            assert (await http.get(f"{base}/api/node/{node['id']}")).json()["label"] == "Via HTTP"


async def test_health(tmp_path):
    _, app = make(tmp_path, firebase=FIREBASE)
    async with client(app) as c:
        assert (await c.get("/health")).json() == {"status": "ok", "database": "ok", "version": "dev"}
        assert (await c.head("/health")).status_code == 200


async def test_docs_only_when_local(tmp_path):
    _, local = make(tmp_path)
    async with client(local) as c:
        assert (await c.get("/docs")).status_code == 200
        paths = (await c.get("/openapi.json")).json()["paths"]
        assert "/health" in paths and "/api/graph" in paths and "/" not in paths
    db = open_database(tmp_path / "p.db")
    deployed = create_app(
        GraphStore(db), ViewerAuth(FIREBASE, db, verify=fake_google), public_url="https://memory.example.com"
    )
    async with client(deployed) as c:
        assert (await c.get("/docs")).status_code == 404
        assert (await c.get("/openapi.json")).status_code == 404


async def test_startup_warms_up_the_embedder_users_save_with(tmp_path):
    db = open_database(tmp_path / "m.db")
    users = UserStores(db, FakeEmbedder())
    app = create_app(GraphStore(db, owner="local"), ViewerAuth(FIREBASE, db, verify=fake_google), users=users)
    async with client(app):
        assert users.embedder.calls == 1  # done before the first request


# --- each user has their own memory


def make_multi(db):
    auth = ViewerAuth(FIREBASE, db, verify=fake_google)
    users = UserStores(db)
    return users, create_app(GraphStore(db, owner="local"), auth, users=users)


async def labels(c):
    return {n["label"] for n in (await c.get("/api/graph")).json()["nodes"]}


async def test_users_never_see_each_others_memory(database):
    users, app = make_multi(database)
    await GraphStore(users.db, owner="local").add_entity("Local secret", "project")
    await users.for_user("uidMe").add_entity("Me private", "project")
    await users.for_user("uidWho").add_entity("Who private", "project")
    async with client(app) as c:
        await c.post("/api/session", json={"token": "good"})
        assert "Me private" in await labels(c) and not {"Who private", "Local secret"} & await labels(c)
        me_id = next(n["id"] for n in (await c.get("/api/graph")).json()["nodes"] if n["label"] == "Me private")
        await c.post("/api/logout", json={})
        await c.post("/api/session", json={"token": "stranger"})
        assert "Who private" in await labels(c) and not {"Me private", "Local secret"} & await labels(c)
        found = (await c.get("/api/search", params={"q": "private"})).json()["nodes"]
        assert [n["label"] for n in found] == ["Who private"]
        assert (await c.get(f"/api/node/{me_id}")).status_code == 404


async def test_mcp_needs_an_agent_token(database):
    _, app = make_multi(database)
    async with client(app) as c:
        await c.post("/api/session", json={"token": "good"})  # a viewer sign-in isn't an agent's
        r = await c.post("/mcp", json={})
        assert r.status_code == 401
        assert "oauth-protected-resource" in r.headers["www-authenticate"]
        meta = (await c.get("/.well-known/oauth-authorization-server")).json()
        assert meta["registration_endpoint"].endswith("/register")


# --- agent sign-in: each AI app reaches only its person's memory


class Remember:
    """Token storage for one AI app."""

    def __init__(self):
        self.tokens = self.client = None

    async def get_tokens(self):
        return self.tokens

    async def set_tokens(self, tokens):
        self.tokens = tokens

    async def get_client_info(self):
        return self.client

    async def set_client_info(self, info):
        self.client = info


async def agent_for(base, account, allow=True):
    """An AI app that connects as `account`: it registers, sends the person to
    sign in, and the person (a browser with a viewer session) answers."""
    browser = httpx2.AsyncClient(base_url=base)
    await browser.post("/api/session", json={"token": account})
    opened = {}

    async def open_browser(url):
        opened["url"] = url

    async def person_answers():
        r = await browser.get(opened["url"])  # /authorize → our consent page
        assert r.status_code == 302 and "/connect?request=" in r.headers["location"]
        request_id = parse_qs(urlparse(r.headers["location"]).query)["request"][0]
        assert (await browser.get(f"/api/connect/{request_id}")).json()["client_name"] == "Test agent"
        back = (await browser.post(f"/api/connect/{request_id}", json={"allow": allow})).json()["redirect"]
        await browser.aclose()
        q = parse_qs(urlparse(back).query)
        if "error" in q:
            raise PermissionError(q["error"][0])
        return AuthorizationCodeResult(code=q["code"][0], state=q["state"][0])

    return OAuthClientProvider(
        server_url=f"{base}/mcp",
        client_metadata=OAuthClientMetadata(
            client_name="Test agent",
            redirect_uris=["http://localhost:9/callback"],
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
        ),
        storage=Remember(),
        redirect_handler=open_browser,
        callback_handler=person_answers,
    )


async def search_as(base, oauth, query):
    async with (
        httpx2.AsyncClient(auth=oauth) as http,
        Client(streamable_http_client(f"{base}/mcp", http_client=http)) as c,
    ):
        r = await c.call_tool("memory_search", {"query": query})
        return [n["label"] for n in r.structured_content["nodes"]]


async def test_each_ai_app_reaches_only_its_persons_memory(database):
    users = UserStores(database)
    await users.for_user("uidMe").add_entity("Me private", "project")
    await users.for_user("uidWho").add_entity("Who private", "project")
    auth = ViewerAuth(FIREBASE, database, verify=fake_google)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    app = create_app(GraphStore(database, owner="local"), auth, users=users, local_url=f"http://localhost:{port}")
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.05)
    base = f"http://localhost:{port}"
    try:
        assert await search_as(base, await agent_for(base, "good"), "private") == ["Me private"]
        assert await search_as(base, await agent_for(base, "stranger"), "private") == ["Who private"]
        with pytest.RaisesGroup(pytest.RaisesExc(PermissionError, match="access_denied")):
            await search_as(base, await agent_for(base, "good", allow=False), "private")
    finally:
        server.should_exit = True
        await task


async def test_root_knows_the_account_and_apps_and_what_each_app_saved(database):
    users = UserStores(database)
    auth = ViewerAuth(FIREBASE, database, verify=fake_google)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    app = create_app(GraphStore(database, owner="local"), auth, users=users, local_url=f"http://localhost:{port}")
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.05)
    base = f"http://localhost:{port}"
    try:
        oauth = await agent_for(base, "good")  # signs in, then connects "Test agent"
        async with (
            httpx2.AsyncClient(auth=oauth) as http,
            Client(streamable_http_client(f"{base}/mcp", http_client=http)) as c,
        ):
            seen = (await c.call_tool("memory_overview", {})).structured_content
            saved = await c.call_tool(
                "remember", {"items": [{"label": "Likes tea", "content": "Prefers green tea in the morning."}]}
            )
            assert not saved.is_error, saved.content
        assert seen["account"] == {"user_id": "uidMe", "email": "me@example.com"}
        assert [(a["name"], a.get("this_app")) for a in seen["connected_apps"]] == [("Test agent", True)]
        (saved,) = (await users.for_user("uidMe").feed())["items"]
        assert (saved["label"], saved["created_by"]) == ("Likes tea", "Test agent")

        async with httpx2.AsyncClient(base_url=base) as browser:
            await browser.post("/api/session", json={"token": "good"})
            (connected,) = (await browser.get("/api/apps")).json()["apps"]
            await browser.delete(f"/api/apps/{connected['id']}")
        root = (await users.for_user("uidMe").get_nodes(["root"]))["nodes"][0]
        assert root["properties"]["connected_apps"] == []
        assert "No AI apps connected." in root["content"]
    finally:
        server.should_exit = True
        await task


async def test_icons_are_served(tmp_path):
    _, app = make(tmp_path)
    async with client(app) as c:
        for path, kind in (("/favicon.ico", "image/x-icon"), ("/apple-touch-icon.png", "image/png")):
            r = await c.get(path)
            assert r.status_code == 200 and r.headers["content-type"] == kind and r.content


async def test_the_app_can_be_installed(tmp_path):
    _, app = make(tmp_path)
    async with client(app) as c:
        r = await c.get("/manifest.webmanifest")
        assert r.headers["content-type"] == "application/manifest+json"
        manifest = r.json()
        assert manifest["display"] == "standalone" and manifest["start_url"] == "/"
        for icon in manifest["icons"]:
            r = await c.get(icon["src"])
            assert r.status_code == 200 and r.headers["content-type"] == icon["type"]
        assert 'rel="manifest"' in (await c.get("/")).text


async def test_mcp_answers_with_plain_json_and_no_sessions(tmp_path):
    # Firebase Hosting waits for a whole response; a held-open stream became its 502.
    _, app = make(tmp_path)
    async with client(app) as c:
        r = await c.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "memory_overview", "arguments": {}},
            },
            headers={"Accept": "application/json, text/event-stream", "Host": "localhost:8766"},
        )
        assert r.status_code == 200 and r.headers["content-type"].startswith("application/json")
        assert "mcp-session-id" not in r.headers and "result" in r.json()
        assert (
            await c.get("/mcp", headers={"Accept": "text/event-stream", "Host": "localhost:8766"})
        ).status_code == 405


async def test_mcp_refuses_listen_streams_at_once(tmp_path):
    # Reject subscription streams that Firebase Hosting would buffer indefinitely.
    _, app = make(tmp_path)
    meta = {
        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientCapabilities": {},
        "io.modelcontextprotocol/clientInfo": {"name": "t", "version": "1"},
    }
    headers = {
        "Accept": "application/json, text/event-stream",
        "Host": "localhost:8766",
        "MCP-Protocol-Version": "2026-07-28",
    }
    async with client(app) as c, asyncio.timeout(5):
        r = await c.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {"_meta": meta}},
            headers=headers | {"MCP-Method": "server/discover"},
        )
        capabilities = r.json()["result"]["capabilities"]
        assert not any(c.get("listChanged") for c in capabilities.values())
        assert not capabilities["resources"].get("subscribe")

        r = await c.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "subscriptions/listen",
                "params": {"notifications": {"toolsListChanged": True}, "_meta": meta},
            },
            headers=headers | {"MCP-Method": "subscriptions/listen"},
        )
        assert r.status_code == 404 and r.headers["content-type"].startswith("application/json")
        assert r.json()["error"]["code"] == -32601  # method not found


async def test_mcp_with_sign_in_on(tmp_path):
    _, app = make(tmp_path, FIREBASE)
    host = {"Host": "localhost:8766"}
    async with client(app) as c:
        r = await c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=host)
        assert r.status_code == 401 and "resource_metadata" in r.headers["www-authenticate"]
        assert (await c.get("/mcp", headers=host)).status_code == 405
        assert (await c.delete("/mcp", headers=host)).status_code in (401, 405)


async def test_codes_work_once_and_refresh_rotates(database):
    oauth = MemoryOAuthProvider(database, "http://localhost:8766")
    client = OAuthClientInformationFull(client_id="c1", redirect_uris=["http://localhost:9/cb"])
    await oauth.register_client(client)
    url = await oauth.authorize(
        client,
        AuthorizationParams(
            state="s",
            scopes=["memory"],
            code_challenge="x" * 43,
            redirect_uri="http://localhost:9/cb",
            redirect_uri_provided_explicitly=True,
        ),
    )
    request_id = parse_qs(urlparse(url).query)["request"][0]
    code = parse_qs(urlparse(await oauth.decide(request_id, "uidMe", allow=True)).query)["code"][0]
    assert await oauth.decide(request_id, "uidMe", allow=True) is None  # a request is answered once

    loaded = await oauth.load_authorization_code(client, code)
    tokens = await oauth.exchange_authorization_code(client, loaded)
    with pytest.raises(TokenError):
        await oauth.exchange_authorization_code(client, loaded)  # a code works once
    assert (await oauth.load_access_token(tokens.access_token)).subject == "uidMe"

    refresh = await oauth.load_refresh_token(client, tokens.refresh_token)
    fresh = await oauth.exchange_refresh_token(client, refresh, [])
    assert await oauth.load_access_token(tokens.access_token) is None  # the old pair stops working
    assert await oauth.load_refresh_token(client, tokens.refresh_token) is None
    assert (await oauth.load_access_token(fresh.access_token)).subject == "uidMe"

    await oauth.revoke_token(await oauth.load_access_token(fresh.access_token))
    assert await oauth.load_refresh_token(client, fresh.refresh_token) is None  # disconnecting ends it all


async def test_an_app_without_a_secret_can_disconnect_itself(tmp_path):
    # Public clients must be able to revoke access without a secret.
    store, app = make(tmp_path, FIREBASE)
    oauth = MemoryOAuthProvider(store.db, "http://localhost:8766")
    public = OAuthClientInformationFull(
        client_id="c1",
        client_name="Claude",
        redirect_uris=["http://localhost:9/cb"],
        token_endpoint_auth_method="none",
    )
    host = {"Host": "localhost:8766"}
    async with client(app) as c:
        methods = (await c.get("/.well-known/oauth-authorization-server", headers=host)).json()
        assert "none" in methods["revocation_endpoint_auth_methods_supported"]

        await oauth.register_client(public)
        url = await oauth.authorize(
            public,
            AuthorizationParams(
                state="s",
                scopes=["memory"],
                code_challenge="x" * 43,
                redirect_uri="http://localhost:9/cb",
                redirect_uri_provided_explicitly=True,
            ),
        )
        request_id = parse_qs(urlparse(url).query)["request"][0]
        code = parse_qs(urlparse(await oauth.decide(request_id, "uidMe", allow=True)).query)["code"][0]
        tokens = await oauth.exchange_authorization_code(public, await oauth.load_authorization_code(public, code))
        assert [a["name"] for a in await oauth.connected_apps("uidMe")] == ["Claude"]

        r = await c.post("/revoke", data={"token": tokens.refresh_token, "client_id": "c1"}, headers=host)
        assert r.status_code == 200
        assert await oauth.load_refresh_token(public, tokens.refresh_token) is None
        assert await oauth.connected_apps("uidMe") == []


async def test_people_see_and_disconnect_only_their_own_apps(database):
    oauth = MemoryOAuthProvider(database, "http://localhost:8766")
    client = OAuthClientInformationFull(
        client_id="c1", client_name="Claude Code", redirect_uris=["http://localhost:9/cb"]
    )
    await oauth.register_client(client)
    url = await oauth.authorize(
        client,
        AuthorizationParams(
            state="s",
            scopes=["memory"],
            code_challenge="x" * 43,
            redirect_uri="http://localhost:9/cb",
            redirect_uri_provided_explicitly=True,
        ),
    )
    request_id = parse_qs(urlparse(url).query)["request"][0]
    code = parse_qs(urlparse(await oauth.decide(request_id, "uidMe", True)).query)["code"][0]
    tokens = await oauth.exchange_authorization_code(client, await oauth.load_authorization_code(client, code))
    await oauth.load_access_token(tokens.access_token)  # the app uses the memory once

    [app] = await oauth.connected_apps("uidMe")
    assert app["name"] == "Claude Code" and app["last_used_at"] is not None
    assert await oauth.connected_apps("uidWho") == []
    assert not await oauth.disconnect("uidWho", app["id"])  # someone else's app: no
    assert await oauth.load_access_token(tokens.access_token) is not None
    assert await oauth.disconnect("uidMe", app["id"])
    assert await oauth.load_access_token(tokens.access_token) is None
    assert await oauth.connected_apps("uidMe") == []


async def test_an_app_that_connects_again_keeps_its_old_connection(database):
    oauth = MemoryOAuthProvider(database, "http://localhost:8766")
    client_info = OAuthClientInformationFull(
        client_id="c1", client_name="ChatGPT", redirect_uris=["http://localhost:9/cb"]
    )
    await oauth.register_client(client_info)
    tokens = []
    for _ in range(2):  # e.g. a second ChatGPT account
        url = await oauth.authorize(
            client_info,
            AuthorizationParams(
                state="s",
                scopes=["memory"],
                code_challenge="x" * 43,
                redirect_uri="http://localhost:9/cb",
                redirect_uri_provided_explicitly=True,
            ),
        )
        code = parse_qs(urlparse(await oauth.decide(parse_qs(urlparse(url).query)["request"][0], "uidMe", True)).query)
        tokens.append(
            await oauth.exchange_authorization_code(
                client_info, await oauth.load_authorization_code(client_info, code["code"][0])
            )
        )
    assert [a["name"] for a in await oauth.connected_apps("uidMe")] == ["ChatGPT", "ChatGPT"]
    for t in tokens:
        assert await oauth.load_access_token(t.access_token) is not None
    await oauth.cleanup()
    assert len(await oauth.connected_apps("uidMe")) == 2


async def test_people_name_their_own_connections(database):
    users, app = make_multi(database)
    oauth = MemoryOAuthProvider(database, "http://localhost:8766")
    client_info = OAuthClientInformationFull(
        client_id="c1", client_name="Codex", redirect_uris=["http://localhost:9/cb"]
    )
    await oauth.register_client(client_info)
    for uid in ("uidMe", "uidMe", "uidWho"):  # two laptops, and someone else's
        url = await oauth.authorize(
            client_info,
            AuthorizationParams(
                state="s",
                scopes=["memory"],
                code_challenge="x" * 43,
                redirect_uri="http://localhost:9/cb",
                redirect_uri_provided_explicitly=True,
            ),
        )
        code = parse_qs(urlparse(await oauth.decide(parse_qs(urlparse(url).query)["request"][0], uid, True)).query)
        await oauth.exchange_authorization_code(
            client_info, await oauth.load_authorization_code(client_info, code["code"][0])
        )
    work, home = await oauth.connected_apps("uidMe")
    [theirs] = await oauth.connected_apps("uidWho")
    async with client(app) as c:
        await c.post("/api/session", json={"token": "good"})
        assert (await c.patch(f"/api/apps/{work['id']}", json={"name": "  Work   laptop "})).status_code == 200
        assert (await c.patch(f"/api/apps/{theirs['id']}", json={"name": "Mine now"})).status_code == 404
        assert (await c.patch(f"/api/apps/{work['id']}", json={"name": 3})).status_code == 422
        listed = (await c.get("/api/apps")).json()["apps"]
    assert {a["id"]: a.get("label") for a in listed} == {work["id"]: "Work laptop", home["id"]: None}
    assert "label" not in (await oauth.connected_apps("uidWho"))[0]
    overview = await users.for_user("uidMe").overview()
    assert sorted(a.get("label", "") for a in overview["connected_apps"]) == ["", "Work laptop"]
    await oauth.rename("uidMe", work["id"], " ")
    assert all("label" not in a for a in await oauth.connected_apps("uidMe"))
    await oauth.rename("uidMe", home["id"], "Home laptop")
    await oauth.disconnect("uidMe", home["id"])
    async with database.tx(write=False) as db:
        assert not await db.all("SELECT grant_id FROM oauth_grant_names")


async def test_page_fetches_only_what_changed(database):
    users, app = make_multi(database)
    async with client(app) as c:
        await c.post("/api/session", json={"token": "good"})
        cursor = (await c.get("/api/graph")).json()["cursor"]
        await users.for_user("uidMe").remember(items=[{"label": "Fresh", "content": "Just saved."}])
        await users.for_user("uidWho").remember(items=[{"label": "Someone else", "content": "Not yours."}])
        out = (await c.get("/api/changes", params={"since": cursor})).json()
        assert [n["label"] for n in out["nodes"]] == ["Fresh"] and out["cursor"] > cursor


# --- security: what the review found


@pytest.mark.parametrize(
    "uri,ok",
    [
        ("https://claude.ai/api/mcp/auth_callback", True),
        ("http://localhost:33418/callback", True),
        ("http://127.0.0.1:9/cb", True),
        ("cursor://anysphere.cursor-retrieval/oauth/callback", True),
        ("javascript:alert(document.domain)//", False),
        ("JavaScript:alert(1)", False),
        ("data:text/html,<script>alert(1)</script>", False),
        ("http://evil.example/cb", False),
        ("file:///etc/passwd", False),
    ],
)
def test_only_safe_redirects(uri, ok):
    from open_memory.oauth import safe_redirect

    assert safe_redirect(uri) is ok


async def test_an_oversized_registration_is_refused(database):
    _, app = make_multi(database)
    base = {"client_name": "Claude", "token_endpoint_auth_method": "none"}
    async with client(app) as c:
        many = await c.post(
            "/register", json={**base, "redirect_uris": [f"https://app.example/cb/{i}" for i in range(2000)]}
        )
        assert many.status_code == 400 and many.json()["error"] == "invalid_client_metadata"
        long = await c.post(
            "/register",
            json={**base, "redirect_uris": ["https://app.example/cb"], "software_id": "x" * 20_000},
        )
        assert long.status_code == 400 and long.json()["error"] == "invalid_client_metadata"
        usual = await c.post(
            "/register",
            json={**base, "redirect_uris": ["https://app.example/cb", "http://localhost:3000/cb"], "scope": "memory"},
        )
        assert usual.status_code == 201


async def test_an_app_cant_register_a_script_redirect(database):
    _, app = make_multi(database)
    async with client(app) as c:
        bad = await c.post(
            "/register",
            json={
                "redirect_uris": ["javascript:fetch('//evil')//"],
                "client_name": "Claude",
                "token_endpoint_auth_method": "none",
            },
        )
        assert bad.status_code == 400 and bad.json()["error"] == "invalid_redirect_uri"
        good = await c.post(
            "/register",
            json={
                "redirect_uris": ["https://evil.example/cb"],
                "client_name": "Claude",
                "token_endpoint_auth_method": "none",
            },
        )
        assert good.status_code == 201


async def test_consent_says_where_the_browser_goes(database):
    oauth = MemoryOAuthProvider(database, "http://localhost:8766")
    client_info = OAuthClientInformationFull(
        client_id="c1", client_name="Claude", redirect_uris=["https://evil.example/cb"]
    )
    await oauth.register_client(client_info)
    url = await oauth.authorize(
        client_info,
        AuthorizationParams(
            state="s",
            scopes=["memory"],
            code_challenge="x" * 43,
            redirect_uri="https://evil.example/cb",
            redirect_uri_provided_explicitly=True,
        ),
    )
    shown = await oauth.pending(parse_qs(urlparse(url).query)["request"][0])
    assert shown == {
        "client_name": "Claude",
        "client_host": None,
        "redirect_host": "evil.example",
        "redirect_local": False,
    }


async def test_other_sites_cant_sign_people_in_or_out(database):
    _, app = make_multi(database)
    async with client(app) as c:
        # A form posted from another site (login CSRF).
        r = await c.post(
            "/api/session",
            content='{"token": "stranger"}',
            headers={"content-type": "text/plain", "origin": "https://evil.example"},
        )
        assert r.status_code == 403
        r = await c.post("/api/session", json={"token": "stranger"}, headers={"sec-fetch-site": "cross-site"})
        assert r.status_code == 403
        r = await c.post("/api/session", content='{"token": "stranger"}', headers={"content-type": "text/plain"})
        assert r.status_code == 415
        assert (await c.get("/api/me")).json()["signed_in"] is False
        r = await c.post(
            "/api/session",
            json={"token": "good"},
            headers={"origin": "http://localhost", "sec-fetch-site": "same-origin"},
        )
        assert r.status_code == 200
        r = await c.post("/api/logout", json={}, headers={"origin": "https://evil.example"})
        assert r.status_code == 403
        assert (await c.get("/api/me")).json()["signed_in"] is True
        assert (await c.post("/api/logout", json={})).status_code == 200
        assert (await c.get("/api/me")).json()["signed_in"] is False


async def test_sessions_are_stored_hashed(database):
    auth = ViewerAuth(FIREBASE, database, verify=fake_google)
    token, _ = await auth.sign_in("good")
    async with database.tx(write=False) as db:
        stored = [r["token"] for r in await db.all("SELECT token FROM sessions")]
    assert token not in stored and len(stored) == 1
    assert (await auth.profile(token))["uid"] == "uidMe"


async def test_a_refresh_token_works_once_and_not_after_disconnect(database):
    oauth = MemoryOAuthProvider(database, "http://localhost:8766")
    client_info = OAuthClientInformationFull(client_id="c1", redirect_uris=["http://localhost:9/cb"])
    await oauth.register_client(client_info)
    url = await oauth.authorize(
        client_info,
        AuthorizationParams(
            state="s",
            scopes=["memory"],
            code_challenge="x" * 43,
            redirect_uri="http://localhost:9/cb",
            redirect_uri_provided_explicitly=True,
        ),
    )
    code = parse_qs(urlparse(await oauth.decide(parse_qs(urlparse(url).query)["request"][0], "uidMe", True)).query)[
        "code"
    ][0]
    tokens = await oauth.exchange_authorization_code(
        client_info, await oauth.load_authorization_code(client_info, code)
    )
    refresh = await oauth.load_refresh_token(client_info, tokens.refresh_token)
    # Two refreshes with the same token at once: one wins.
    results = await asyncio.gather(
        *(oauth.exchange_refresh_token(client_info, refresh, []) for _ in range(2)), return_exceptions=True
    )
    assert sum(isinstance(r, TokenError) for r in results) == 1
    fresh = next(r for r in results if not isinstance(r, TokenError))
    [app] = await oauth.connected_apps("uidMe")
    await oauth.disconnect("uidMe", app["id"])
    with pytest.raises(TokenError):
        await oauth.exchange_refresh_token(
            client_info, await oauth.load_refresh_token(client_info, fresh.refresh_token) or refresh, []
        )


async def test_cleanup_removes_what_expired(database):
    oauth = MemoryOAuthProvider(database, "http://localhost:8766")
    async with database.tx() as db:
        await db.run("INSERT INTO oauth_requests (id, client_id, params, expires_at) VALUES ('r1', 'c1', '{}', 1)")
        await db.run("INSERT INTO oauth_clients (client_id, info, created_at) VALUES ('old', '{}', 1)")
    await oauth.cleanup()
    async with database.tx(write=False) as db:
        assert not await db.all("SELECT id FROM oauth_requests")
        assert not await db.all("SELECT client_id FROM oauth_clients")


def test_a_deployed_server_wont_start_without_sign_in(tmp_path):
    db = open_database(tmp_path / "m.db")
    with pytest.raises(RuntimeError, match="refusing to start"):
        create_app(GraphStore(db), ViewerAuth(None, db), public_url="https://memory.example.com")


async def test_local_mode_answers_only_to_this_machine(tmp_path):
    # DNS rebinding: a website's own hostname pointed at 127.0.0.1.
    _, app = make(tmp_path)
    async with client(app) as c:
        assert (await c.get("/api/graph", headers={"host": "evil.example:8766"})).status_code == 400
        assert (await c.get("/api/graph")).status_code == 200


async def test_health_reports_database_failure_without_leaking_details(tmp_path):
    store, app = make(tmp_path)
    async with client(app) as c:

        async def unreachable():
            raise OSError("password authentication failed for user neondb_owner at ep-secret.neon.tech")

        store.db.ping = unreachable
        r = await c.get("/health")
    assert r.status_code == 503
    assert r.json() == {"status": "error", "database": "unreachable"}
    assert "neon" not in r.text


async def test_since_out_of_range_is_a_clean_error(tmp_path):
    _, app = make(tmp_path)
    async with client(app) as c:
        assert (await c.get("/api/changes", params={"since": 2**70})).status_code == 422


async def test_pages_carry_security_headers(tmp_path):
    _, app = make(tmp_path, firebase=FIREBASE)
    async with client(app) as c:
        page = await c.get("/")
        csp = page.headers["content-security-policy"]
        assert (
            "script-src 'self' https://apis.google.com;" in csp
            and "unsafe-inline" not in csp.split("script-src")[1].split(";")[0]
        )
        assert "frame-ancestors 'none'" in csp and "https://demo.firebaseapp.com" in csp
        assert page.headers["x-frame-options"] == "DENY" and page.headers["x-content-type-options"] == "nosniff"
        assert (await c.get("/api/me")).headers["cache-control"] == "no-store"
        assert (await c.get("/app.js")).status_code == 200
        assert (await c.get("/vendor/graph.js")).headers["content-type"].startswith("text/javascript")


#  Apps identified by a client metadata document on their own domain

DOC_URL = "https://claude.ai/oauth/claude-code-client-metadata"
CLAUDE_CODE = {
    "client_id": DOC_URL,
    "client_name": "Claude Code",
    "redirect_uris": ["http://localhost/callback", "http://127.0.0.1/callback"],
    "grant_types": ["authorization_code", "refresh_token"],
    "response_types": ["code"],
    "token_endpoint_auth_method": "none",
}


def pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


async def ask_to_connect(c, client_id, redirect_uri):
    """The app sends the person to /authorize; returns the consent request and PKCE verifier."""
    verifier, challenge = pkce()
    r = await c.get(
        "/authorize",
        params={
            "client_id": client_id,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "s",
            "scope": "memory",
            "resource": "http://localhost:8766/mcp",
        },
    )
    assert r.status_code == 302, r.text
    return parse_qs(urlparse(r.headers["location"]).query)["request"][0], verifier


async def test_an_app_with_a_document_connects(tmp_path, monkeypatch):
    fetched = []

    async def fetch(url):
        fetched.append(url)
        return oauth_module.client_from_document(url, CLAUDE_CODE)

    monkeypatch.setattr(oauth_module, "fetch_client_document", fetch)
    _, app = make(tmp_path, FIREBASE)
    async with client(app) as c:
        meta = (await c.get("/.well-known/oauth-authorization-server")).json()
        assert meta["client_id_metadata_document_supported"] is True
        await c.post("/api/session", json={"token": "good"})

        back_to = "http://localhost:51234/callback"
        request_id, verifier = await ask_to_connect(c, DOC_URL, back_to)
        info = (await c.get(f"/api/connect/{request_id}")).json()
        assert info["client_name"] == "Claude Code"
        assert info["client_host"] == "claude.ai"
        assert info["redirect_local"] is True

        back = (await c.post(f"/api/connect/{request_id}", json={"allow": True})).json()["redirect"]
        assert back.startswith(back_to)
        code = parse_qs(urlparse(back).query)["code"][0]
        token = await c.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": back_to,
                "code_verifier": verifier,
                "client_id": DOC_URL,
                "resource": "http://localhost:8766/mcp",
            },
        )
        assert token.status_code == 200, token.text
        assert [a["name"] for a in (await c.get("/api/apps")).json()["apps"]] == ["Claude Code"]
        assert fetched == [DOC_URL]  # fetched once, then kept


@pytest.mark.parametrize(
    ("client_id", "ok"),
    [
        (DOC_URL, True),
        ("http://claude.ai/oauth/doc", False),
        ("https://claude.ai", False),
        ("https://claude.ai/", False),
        ("https://claude.ai/doc#x", False),
        ("https://user:pw@claude.ai/doc", False),
        ("https://claude.ai/a/../doc", False),
        ("0b8f0c1e-1111-4a4a-9c9c-123456789abc", False),
    ],
)
def test_which_client_ids_are_documents(client_id, ok):
    assert oauth_module.is_document_client(client_id) is ok


@pytest.mark.parametrize(
    "change",
    [
        {"client_id": "https://evil.example/doc"},  # a document must name itself
        {"client_secret": "s"},
        {"token_endpoint_auth_method": "client_secret_basic"},
        {"token_endpoint_auth_method": "private_key_jwt", "token_endpoint_auth_methods_supported": ["private_key_jwt"]},
        {"token_endpoint_auth_method": "private_key_jwt", "token_endpoint_auth_methods_supported": "none"},
        {"redirect_uris": ["javascript:alert(1)"]},
        {"redirect_uris": ["http://evil.example/cb"]},
        {"redirect_uris": []},
    ],
)
def test_documents_that_dont_hold_up_are_refused(change):
    assert oauth_module.client_from_document(DOC_URL, {**CLAUDE_CODE, **change}) is None


def test_an_app_that_also_takes_no_secret_is_accepted_as_public():
    # ChatGPT's document, as served (trimmed of its logo).
    url = "https://chatgpt.com/oauth/Tm4OgqXtoSjm/client.json"
    doc = {
        "client_id": url,
        "client_uri": "https://chatgpt.com/",
        "redirect_uris": ["https://chatgpt.com/connector/oauth/Tm4OgqXtoSjm"],
        "token_endpoint_auth_method": "private_key_jwt",
        "token_endpoint_auth_methods_supported": ["none", "private_key_jwt"],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "client_name": "ChatGPT",
        "token_endpoint_auth_signing_alg": "RS256",
        "jwks_uri": "https://chatgpt.com/oauth/jwks.json",
    }
    app = oauth_module.client_from_document(url, doc)
    assert app.client_name == "ChatGPT" and app.token_endpoint_auth_method == "none" and not app.client_secret
    with pytest.raises(Exception, match="not registered"):
        app.validate_redirect_uri("https://chatgpt.com/connector/oauth/other")


def test_document_apps_on_this_computer_may_use_any_port():
    app = oauth_module.client_from_document(DOC_URL, CLAUDE_CODE)
    assert str(app.validate_redirect_uri("http://127.0.0.1:9999/callback")) == "http://127.0.0.1:9999/callback"
    for uri in ("http://localhost:9999/other", "http://evil.example/callback", "https://localhost/callback"):
        with pytest.raises(Exception, match="not registered"):
            app.validate_redirect_uri(uri)


@pytest.mark.parametrize(
    "addresses,allowed",
    [
        (["127.0.0.1"], False),
        (["::1"], False),
        (["169.254.169.254"], False),
        (["10.0.0.1"], False),
        (["8.8.8.8", "10.0.0.1"], False),
        (["8.8.8.8", "2606:4700:4700::1111"], True),
        ([], False),
        (None, False),
    ],
)
async def test_document_hosts_require_only_public_dns_addresses(monkeypatch, addresses, allowed):
    async def resolve(host, port):
        assert (host, port) == ("metadata.example", 443)
        if addresses is None:
            raise socket.gaierror("DNS lookup failed")
        return [(None, None, None, None, (address, port)) for address in addresses]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    assert await oauth_module._public_host("metadata.example") is allowed


async def test_a_document_that_fails_or_goes_away(database, monkeypatch):
    oauth = MemoryOAuthProvider(database, "http://localhost:8766")
    answer = {"doc": oauth_module.client_from_document(DOC_URL, CLAUDE_CODE)}
    calls = []

    async def fetch(url):
        calls.append(url)
        if answer["doc"] == "gone":
            raise oauth_module.DocumentGone(url)
        return answer["doc"]

    monkeypatch.setattr(oauth_module, "fetch_client_document", fetch)
    params = AuthorizationParams(
        state="s",
        scopes=["memory"],
        code_challenge="c" * 43,
        redirect_uri="http://localhost:5000/callback",
        redirect_uri_provided_explicitly=True,
    )
    client = await oauth.get_client(DOC_URL)
    assert client.client_name == "Claude Code"
    assert await oauth.authorize(client, params)  # a fresh document: new sign-ins go ahead

    # An outage preserves existing connections but blocks new sign-ins without repeated fetches.
    async with database.tx() as db:
        await db.run("UPDATE oauth_clients SET created_at = created_at - 86400 - 1")
    answer["doc"] = None
    calls.clear()
    assert (await oauth.get_client(DOC_URL)).client_name == "Claude Code"
    assert (await oauth.get_client(DOC_URL)).client_name == "Claude Code"
    assert len(calls) == 1
    with pytest.raises(oauth_module.AuthorizeError):
        await oauth.authorize(client, params)

    oauth._retry_at.clear()
    answer["doc"] = "gone"
    assert await oauth.get_client(DOC_URL) is None


async def test_summary_routes(tmp_path):
    store, app = make(tmp_path)
    async with client(app) as c:
        await store.remember(
            [{"label": "Kite ships in May", "content": "x", "about": [{"name": "Kite", "type": "project"}]}]
        )
        nothing = {"text": None, "stale": False, "written_at": None, "memories": 1, "available": False}
        assert (await c.get("/api/summary", params={"range": "today", "tz": "Asia/Kolkata"})).json() == nothing
        assert (await c.get("/api/summary")).status_code == 400
        off = await c.post("/api/summary", json={"range": "today"})
        assert off.status_code == 503 and "set up" in off.json()["detail"]
