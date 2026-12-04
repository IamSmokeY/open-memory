"""Agent sign-in: OAuth for MCP, so each AI app reaches only its user's memory.

The MCP SDK serves the standard endpoints and calls this provider:

    AI app ──► /register     gets a client ID, or its ID is a URL on its own
                             domain (a client metadata document), fetched here
           ──► /authorize    request parked; the person is sent to /connect?request=…
    person ──► signs in with Google, presses Allow ──► back to the app with a code
    AI app ──► /token        code → access token (1 hour) + refresh token
           ──► /mcp          Bearer token → user ID → that user's memory

Codes and tokens are stored hashed. Refreshing rotates both tokens; a grant
(one row per connected app) is what "Connected apps" lists and Disconnect ends.
"""

import asyncio
import ipaddress
import json
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit

import httpx2
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import InvalidRedirectUriError, OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl, ValidationError

from .auth import hash_secret
from .db import Database
from .telemetry import app_family, event

SCOPE = "memory"
REQUEST_SECONDS = 15 * 60  # time to sign in and press Allow
CODE_SECONDS = 5 * 60
USE_RESOLUTION = 60  # how stale "last used" may get, to keep writes rare


ACCESS_SECONDS = 60 * 60
REFRESH_SECONDS = 90 * 86400


LOOPBACK = {"localhost", "127.0.0.1", "::1"}
# Reject executable and local-resource redirect schemes.
NEVER_REDIRECT = {"javascript", "data", "vbscript", "file", "blob", "about", "filesystem", "view-source"}
MAX_CLIENT_NAME = 60
MAX_CONNECTION_NAME = 40  # what the person calls one connection
DOCUMENT_SECONDS = 24 * 3600  # how long a fetched client document is used before fetching it again
STALE_SECONDS = 7 * 86400  # how long connected apps keep working while its site is down
RETRY_SECONDS = 15 * 60  # between fetches while they fail
FETCH_SECONDS = 10
MAX_DOCUMENT = 5 * 1024  # the limit the client metadata document draft recommends
MAX_REGISTRATION = 8 * 1024  # stored size of one /register call; real apps send well under 2 KB

log = logging.getLogger("open_memory")


def safe_redirect(uri: str) -> bool:
    """https anywhere; http only back to this computer; a native app's own
    scheme (cursor://, com.example.app:/...); never a script or file URL."""
    try:
        parts = urlsplit(str(uri))
    except ValueError:
        return False
    scheme = parts.scheme.lower()
    if scheme == "https":
        return bool(parts.hostname)
    if scheme == "http":
        return parts.hostname in LOOPBACK
    return bool(scheme) and scheme not in NEVER_REDIRECT and scheme not in ("ws", "wss", "ftp")


def is_document_client(client_id: str) -> bool:
    """A client ID that is an https URL names the app's metadata document."""
    try:
        parts = urlsplit(client_id)
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and bool(parts.hostname)
        and parts.path not in ("", "/")
        and not parts.fragment
        and parts.username is None
        and parts.password is None
        and "/." not in parts.path
    )


class DocumentClient(OAuthClientInformationFull):
    """An app identified by its document. Apps on this computer listen on any
    port, so a loopback redirect matches whatever its port (RFC 8252 §7.3)."""

    def validate_redirect_uri(self, redirect_uri: AnyUrl | None) -> AnyUrl:
        if redirect_uri is not None and self.redirect_uris:
            asked = urlsplit(str(redirect_uri))
            for uri in self.redirect_uris:
                known = urlsplit(str(uri))
                if str(uri) == str(redirect_uri) or (
                    asked.scheme == known.scheme == "http"
                    and asked.hostname == known.hostname
                    and asked.hostname in LOOPBACK
                    and asked.path == known.path
                    and asked.query == known.query
                ):
                    return redirect_uri
            raise InvalidRedirectUriError(f"Redirect URI '{redirect_uri}' not registered for client")
        return super().validate_redirect_uri(redirect_uri)


async def _public_host(host: str) -> bool:
    # Prevent client metadata URLs from reaching private networks.
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, 443)
    except OSError:
        return False
    return bool(infos) and all(ipaddress.ip_address(info[4][0]).is_global for info in infos)


class DocumentGone(Exception):
    """The app's site answered, but has no usable document there."""


async def fetch_client_document(url: str) -> DocumentClient | None:
    """The app's document, or None when it couldn't be fetched (try later).
    Raises DocumentGone when the site has no valid document."""
    if not await _public_host(urlsplit(url).hostname):
        raise DocumentGone(url)
    try:
        async with (
            asyncio.timeout(FETCH_SECONDS),  # the whole download, however slowly it drips
            httpx2.AsyncClient(timeout=5, follow_redirects=False) as http,
            http.stream("GET", url, headers={"Accept": "application/json", "Accept-Encoding": "identity"}) as res,
        ):
            if 300 <= res.status_code < 500:
                raise DocumentGone(f"{url}: HTTP {res.status_code}")
            if res.status_code != 200:
                return None
            body = b""
            async for chunk in res.aiter_bytes():
                body += chunk
                if len(body) > MAX_DOCUMENT:
                    raise DocumentGone(f"{url}: over {MAX_DOCUMENT} bytes")
    except (httpx2.HTTPError, TimeoutError) as exc:
        log.warning("client document %s: %s", url, exc)
        return None
    try:
        client = client_from_document(url, json.loads(body))
    except ValueError:
        client = None
    if client is None:
        raise DocumentGone(f"{url}: not a valid client document")
    return client


def _can_be_public(doc: dict) -> bool:
    """Whether the app can sign in with no client secret or key, the only way
    this server takes. ChatGPT prefers private_key_jwt but lists "none" among
    the methods it supports; we don't offer private_key_jwt and it has no
    secret, so it uses "none"."""
    supported = doc.get("token_endpoint_auth_methods_supported")
    return doc.get("token_endpoint_auth_method", "none") == "none" or (
        isinstance(supported, list) and "none" in supported
    )


def client_from_document(url: str, doc) -> DocumentClient | None:
    """The app a fetched document describes, or None if it doesn't hold up:
    it must name itself by this URL, be able to act as a public client, and
    send people back only to safe addresses."""
    if (
        not isinstance(doc, dict)
        or doc.get("client_id") != url
        or "client_secret" in doc
        or not _can_be_public(doc)
        or not doc.get("redirect_uris")
        or not all(isinstance(u, str) and safe_redirect(u) for u in doc["redirect_uris"])
    ):
        return None
    try:
        return DocumentClient(
            client_id=url,
            client_name=str(doc.get("client_name") or urlsplit(url).hostname)[:MAX_CLIENT_NAME],
            redirect_uris=doc["redirect_uris"],
            grant_types=doc.get("grant_types") or ["authorization_code", "refresh_token"],
            response_types=["code"],
            token_endpoint_auth_method="none",  # noqa: S106 (a method name, not a secret)
            scope=SCOPE,
        )
    except ValidationError:
        return None


def _new_secret() -> str:
    return secrets.token_urlsafe(32)  # 256 bits


class MemoryOAuthProvider:
    """OAuthAuthorizationServerProvider for the MCP SDK."""

    def __init__(self, db: Database, public_url: str):
        self.db = db
        self.public_url = public_url.rstrip("/")
        self.resource = f"{self.public_url}/mcp"
        self.on_apps_changed: Callable[[str], Awaitable[None]] | None = None
        self._retry_at: dict[str, float] = {}  # client document URL → next fetch allowed

    async def _apps_changed(self, uid: str) -> None:
        if self.on_apps_changed is not None:
            try:
                await self.on_apps_changed(uid)
            except Exception:  # the app is connected either way
                log.exception("couldn't update Root's connected apps")

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        async with self.db.tx(write=False) as db:
            row = await db.one("SELECT info, created_at FROM oauth_clients WHERE client_id = ?", (client_id,))
        if not is_document_client(client_id):
            return OAuthClientInformationFull.model_validate_json(row["info"]) if row else None
        now = time.time()
        age = now - row["created_at"] if row else None
        if age is not None and age < DOCUMENT_SECONDS:
            return DocumentClient.model_validate_json(row["info"])
        if self._retry_at.get(client_id, 0) <= now:
            if len(self._retry_at) > 1000:
                self._retry_at.clear()
            try:
                client = await fetch_client_document(client_id)
            except DocumentGone as exc:
                log.warning("client document gone: %s", exc)
                self._retry_at[client_id] = now + RETRY_SECONDS
                return None
            if client is not None:
                self._retry_at.pop(client_id, None)
                async with self.db.tx() as db:
                    await db.run(
                        "INSERT INTO oauth_clients (client_id, info, created_at) VALUES (?, ?, ?) "
                        "ON CONFLICT (client_id) DO UPDATE SET info = excluded.info, created_at = excluded.created_at",
                        (client_id, client.model_dump_json(), now),
                    )
                return client
            self._retry_at[client_id] = now + RETRY_SECONDS
        # Keep cached clients during outages; block new authorizations.
        return DocumentClient.model_validate_json(row["info"]) if age is not None and age < STALE_SECONDS else None

    async def _document_is_fresh(self, client_id: str) -> bool:
        async with self.db.tx(write=False) as db:
            row = await db.one("SELECT created_at FROM oauth_clients WHERE client_id = ?", (client_id,))
        return bool(row) and row["created_at"] > time.time() - DOCUMENT_SECONDS

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        # Raised before the transaction: the SDK's errors can't pass through one.
        for uri in client_info.redirect_uris or []:
            if not safe_redirect(str(uri)):
                raise RegistrationError(
                    "invalid_redirect_uri",
                    "redirect URIs must be https, http to localhost, or an app's own scheme.",
                )
        if client_info.client_name and len(client_info.client_name) > MAX_CLIENT_NAME:
            raise RegistrationError("invalid_client_metadata", f"client_name is over {MAX_CLIENT_NAME} characters.")
        # /register takes no sign-in, so bound what one call can store.
        info = client_info.model_dump_json()
        if len(info.encode()) > MAX_REGISTRATION:
            raise RegistrationError("invalid_client_metadata", "The registration is too large.")
        async with self.db.tx() as db:
            await db.run(
                "INSERT INTO oauth_clients (client_id, info, created_at) VALUES (?, ?, ?)",
                (client_info.client_id, info, time.time()),
            )
        event(
            "oauth_register",
            client_id=client_info.client_id,
            app=client_info.client_name,
            app_family=app_family(client_info.client_name),
        )

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        """Park the request; the viewer page asks the person to sign in and allow it."""
        if is_document_client(client.client_id) and not await self._document_is_fresh(client.client_id):
            raise AuthorizeError(
                "temporarily_unavailable", "Couldn't load this app's details from its website. Try again soon."
            )
        request_id = _new_secret()
        saved = params.model_dump(mode="json") | {"resource": params.resource or self.resource}
        async with self.db.tx() as db:
            await db.run(
                "INSERT INTO oauth_requests (id, client_id, params, expires_at) VALUES (?, ?, ?, ?)",
                (request_id, client.client_id, json.dumps(saved), time.time() + REQUEST_SECONDS),
            )
        return f"{self.public_url}/connect?request={request_id}"

    async def pending(self, request_id: str) -> dict | None:
        """What the consent screen shows: which app, and where it sends you back."""
        async with self.db.tx(write=False) as db:
            row = await db.one(
                "SELECT r.client_id, r.params, c.info FROM oauth_requests r "
                "JOIN oauth_clients c ON c.client_id = r.client_id WHERE r.id = ? AND r.expires_at > ?",
                (request_id, time.time()),
            )
        if not row:
            return None
        client = OAuthClientInformationFull.model_validate_json(row["info"])
        params = json.loads(row["params"])
        redirect = urlsplit(params["redirect_uri"])
        # Show the redirect host because client names are unverified.
        local = redirect.scheme == "http" and redirect.hostname in LOOPBACK
        return {
            "client_name": (client.client_name or "An AI app")[:MAX_CLIENT_NAME],
            "client_host": urlsplit(row["client_id"]).hostname if is_document_client(row["client_id"]) else None,
            "redirect_host": "this computer" if local else (redirect.hostname or f"the {redirect.scheme} app"),
            "redirect_local": local,
        }

    async def decide(self, request_id: str, uid: str, allow: bool) -> str | None:
        """Allow or deny a parked request for this user; returns where to send
        the browser (back to the app), or None if the request is gone."""
        now = time.time()
        async with self.db.tx() as db:
            row = await db.one(
                "SELECT client_id, params FROM oauth_requests WHERE id = ? AND expires_at > ?", (request_id, now)
            )
            await db.run("DELETE FROM oauth_requests WHERE id = ?", (request_id,))
            if not row:
                return None
            params = json.loads(row["params"])
            if not safe_redirect(params["redirect_uri"]):  # registered before the check existed
                return None
            if not allow:
                return construct_redirect_uri(params["redirect_uri"], error="access_denied", state=params.get("state"))
            code = _new_secret()
            await db.run(
                "INSERT INTO oauth_codes (code_hash, client_id, uid, params, expires_at) VALUES (?, ?, ?, ?, ?)",
                (hash_secret(code), row["client_id"], uid, row["params"], now + CODE_SECONDS),
            )
        return construct_redirect_uri(params["redirect_uri"], code=code, state=params.get("state"))

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        async with self.db.tx(write=False) as db:
            row = await db.one(
                "SELECT client_id, uid, params, expires_at FROM oauth_codes WHERE code_hash = ?",
                (hash_secret(authorization_code),),
            )
        if not row or row["client_id"] != client.client_id:
            return None
        p = json.loads(row["params"])
        return AuthorizationCode(
            code=authorization_code,
            scopes=p.get("scopes") or [SCOPE],
            expires_at=row["expires_at"],
            client_id=row["client_id"],
            code_challenge=p["code_challenge"],
            redirect_uri=p["redirect_uri"],
            redirect_uri_provided_explicitly=p["redirect_uri_provided_explicitly"],
            resource=p.get("resource"),
            subject=row["uid"],
        )

    async def _issue(
        self, db, client_id: str, uid: str, scopes: list[str], resource: str | None, grant_id: str, new_grant: bool
    ) -> OAuthToken:
        access, refresh, now = _new_secret(), _new_secret(), time.time()
        if new_grant:
            await db.run(
                "INSERT INTO oauth_grants (grant_id, client_id, uid, created_at) VALUES (?, ?, ?, ?)",
                (grant_id, client_id, uid, now),
            )
        for token, kind, ttl in ((access, "access", ACCESS_SECONDS), (refresh, "refresh", REFRESH_SECONDS)):
            await db.run(
                "INSERT INTO oauth_tokens (token_hash, kind, grant_id, client_id, uid, scopes, resource, "
                "created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (hash_secret(token), kind, grant_id, client_id, uid, " ".join(scopes), resource, now, now + ttl),
            )
        return OAuthToken(
            access_token=access,
            token_type="Bearer",  # noqa: S106 - the scheme's name, not a secret
            expires_in=ACCESS_SECONDS,
            refresh_token=refresh,
            scope=" ".join(scopes),
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        tokens = None
        async with self.db.tx() as db:
            gone = await db.run("DELETE FROM oauth_codes WHERE code_hash = ?", (hash_secret(authorization_code.code),))
            if gone == 1:  # else already used
                tokens = await self._issue(
                    db,
                    client.client_id,
                    authorization_code.subject,
                    authorization_code.scopes,
                    authorization_code.resource,
                    grant_id=_new_secret(),
                    new_grant=True,
                )
        # Raised outside the transaction: the SDK's errors can't pass through one.
        if tokens is None:
            event(
                "oauth_token", logging.WARNING, grant="authorization_code", outcome="error", client_id=client.client_id
            )
            raise TokenError("invalid_grant", "authorization code was already used")
        event(
            "oauth_token",
            grant="authorization_code",
            outcome="success",
            client_id=client.client_id,
            app=client.client_name,
            app_family=app_family(client.client_name),
            user=authorization_code.subject,
        )
        await self._apps_changed(authorization_code.subject)
        return tokens

    async def _token_row(self, token: str, kind: str):
        async with self.db.tx(write=False) as db:
            return await db.one(
                "SELECT t.*, g.last_used FROM oauth_tokens t "
                "LEFT JOIN oauth_grants g ON g.grant_id = t.grant_id "
                "WHERE t.token_hash = ? AND t.kind = ? AND t.expires_at > ?",
                (hash_secret(token), kind, time.time()),
            )

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        row = await self._token_row(refresh_token, "refresh")
        if not row or row["client_id"] != client.client_id:
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=row["client_id"],
            scopes=row["scopes"].split(),
            expires_at=int(row["expires_at"]),
            resource=row["resource"],
            subject=row["uid"],
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        tokens = None
        async with self.db.tx() as db:
            # Delete atomically so concurrent refreshes cannot reuse a token.
            row = await db.one(
                "DELETE FROM oauth_tokens WHERE token_hash = ? AND kind = 'refresh' RETURNING grant_id",
                (hash_secret(refresh_token.token),),
            )
            # Lock the grant to serialize refresh against disconnect (_end_grant).
            lock = " FOR UPDATE" if db.kind == "postgres" else ""
            if row and await db.one(f"SELECT grant_id FROM oauth_grants WHERE grant_id = ?{lock}", (row["grant_id"],)):
                await db.run("DELETE FROM oauth_tokens WHERE grant_id = ?", (row["grant_id"],))
                tokens = await self._issue(
                    db,
                    client.client_id,
                    refresh_token.subject,
                    scopes or refresh_token.scopes,
                    refresh_token.resource,
                    grant_id=row["grant_id"],
                    new_grant=False,
                )
        if tokens is None:
            event("oauth_token", logging.WARNING, grant="refresh_token", outcome="error", client_id=client.client_id)
            raise TokenError("invalid_grant", "refresh token was already used or revoked")
        event(
            "oauth_token",
            grant="refresh_token",
            outcome="success",
            client_id=client.client_id,
            app=client.client_name,
            app_family=app_family(client.client_name),
            user=refresh_token.subject,
        )
        return tokens

    async def load_access_token(self, token: str) -> AccessToken | None:
        row = await self._token_row(token, "access")
        if not row:
            return None
        if (row["last_used"] or 0) < time.time() - USE_RESOLUTION:
            await self._touch(row["grant_id"])
        return AccessToken(
            token=token,
            client_id=row["client_id"],
            scopes=row["scopes"].split(),
            expires_at=int(row["expires_at"]),
            resource=row["resource"],
            subject=row["uid"],
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        async with self.db.tx() as db:
            row = await db.one(
                "SELECT grant_id, uid FROM oauth_tokens WHERE token_hash = ?", (hash_secret(token.token),)
            )
            if row:
                await self._end_grant(db, row["grant_id"])
        if row:
            await self._apps_changed(row["uid"])

    async def _touch(self, grant_id: str) -> None:
        now = time.time()
        async with self.db.tx() as db:
            await db.run(
                "UPDATE oauth_grants SET last_used = ? WHERE grant_id = ? AND (last_used IS NULL OR last_used < ?)",
                (now, grant_id, now - USE_RESOLUTION),
            )

    @staticmethod
    async def _end_grant(db, grant_id: str) -> None:
        # Lock the grant first so disconnect also revokes concurrent refresh tokens.
        await db.run("DELETE FROM oauth_grants WHERE grant_id = ?", (grant_id,))
        await db.run("DELETE FROM oauth_tokens WHERE grant_id = ?", (grant_id,))
        await db.run("DELETE FROM oauth_grant_names WHERE grant_id = ?", (grant_id,))

    async def cleanup(self) -> None:
        """Drop what can never be used again: expired requests, codes and
        tokens, connections left with no tokens, and apps that registered
        but never got connected."""
        now = time.time()
        async with self.db.tx() as db:
            await db.run("DELETE FROM oauth_requests WHERE expires_at < ?", (now,))
            await db.run("DELETE FROM oauth_codes WHERE expires_at < ?", (now,))
            await db.run("DELETE FROM oauth_tokens WHERE expires_at < ?", (now,))
            await db.run(
                "DELETE FROM oauth_grants WHERE NOT EXISTS "
                "(SELECT 1 FROM oauth_tokens t WHERE t.grant_id = oauth_grants.grant_id)"
            )
            await db.run(
                "DELETE FROM oauth_grant_names WHERE NOT EXISTS "
                "(SELECT 1 FROM oauth_grants g WHERE g.grant_id = oauth_grant_names.grant_id)"
            )
            await db.run(
                "DELETE FROM oauth_clients WHERE created_at < ? "
                "AND NOT EXISTS (SELECT 1 FROM oauth_grants g WHERE g.client_id = oauth_clients.client_id) "
                "AND NOT EXISTS (SELECT 1 FROM oauth_requests r WHERE r.client_id = oauth_clients.client_id)",
                (now - 86400,),
            )

    async def connected_apps(self, uid: str) -> list[dict]:
        async with self.db.tx(write=False) as db:
            rows = await db.all(
                "SELECT g.grant_id, g.created_at, g.last_used, c.info, n.name AS label FROM oauth_grants g "
                "JOIN oauth_clients c ON c.client_id = g.client_id "
                "LEFT JOIN oauth_grant_names n ON n.grant_id = g.grant_id "
                "WHERE g.uid = ? AND EXISTS (SELECT 1 FROM oauth_tokens t "
                "  WHERE t.grant_id = g.grant_id AND t.expires_at > ?) "
                "ORDER BY g.created_at DESC",
                (uid, time.time()),
            )
        apps = []
        for r in rows:
            client = OAuthClientInformationFull.model_validate_json(r["info"])
            apps.append(
                {
                    "id": r["grant_id"],
                    "client_id": client.client_id,
                    "name": (client.client_name or "An AI app")[:MAX_CLIENT_NAME],
                    "connected_at": r["created_at"],
                    "last_used_at": r["last_used"],
                }
                | ({"label": r["label"]} if r["label"] else {})
            )
        return apps

    async def rename(self, uid: str, grant_id: str, name: str) -> bool:
        """Name one connection ("Work laptop"); an empty name clears it. Only
        its own person can."""
        name = " ".join(name.split())[:MAX_CONNECTION_NAME]
        async with self.db.tx() as db:
            row = await db.one("SELECT 1 FROM oauth_grants WHERE grant_id = ? AND uid = ?", (grant_id, uid))
            if row:
                await db.run("DELETE FROM oauth_grant_names WHERE grant_id = ?", (grant_id,))
                if name:
                    await db.run("INSERT INTO oauth_grant_names (grant_id, name) VALUES (?, ?)", (grant_id, name))
        if row:
            await self._apps_changed(uid)
        return bool(row)

    async def disconnect(self, uid: str, grant_id: str) -> bool:
        """End one app's access. Only its own person can."""
        async with self.db.tx() as db:
            row = await db.one("SELECT 1 FROM oauth_grants WHERE grant_id = ? AND uid = ?", (grant_id, uid))
            if row:
                await self._end_grant(db, grant_id)
        if row:
            await self._apps_changed(uid)
        return bool(row)
