"""Logs and usage events.

On Cloud Run each log line is one JSON object, which Cloud Logging reads as
structured fields (severity, message, the request's trace, and our own
fields); log-based metrics and dashboards are built on those fields. On a
laptop the same lines print as plain text.

What happens is logged as events: `event("tool_call", tool=..., ...)`. Events
carry names, ids, counts and timings, never what a memory says, a search
asks, or a token.
"""

import contextlib
import json
import logging
import os
import sys
import time
import urllib.request
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

log = logging.getLogger("open_memory")


def _process_age() -> float | None:
    """Seconds since this process started (Linux), so a cold start counts its imports too."""
    try:
        stat = Path("/proc/self/stat").read_text()
        start_ticks = int(stat.rsplit(")", 1)[1].split()[19])
        uptime = float(Path("/proc/uptime").read_text().split()[0])
    except OSError, ValueError, IndexError:
        return None
    return uptime - start_ticks / os.sysconf("SC_CLK_TCK")


STARTED = time.monotonic() - (_process_age() or 0)

trace_id: ContextVar[str | None] = ContextVar("open_memory_trace", default=None)
call_fields: ContextVar[dict | None] = ContextVar("open_memory_call", default=None)

_project: str | None = None


def on_cloud_run() -> bool:
    return bool(os.environ.get("K_SERVICE"))


def _gcp_project() -> str | None:
    """The project id, for trace links: from the environment, else Cloud Run's metadata server."""
    if project := os.environ.get("GOOGLE_CLOUD_PROJECT"):
        return project
    request = urllib.request.Request(
        "http://metadata.google.internal/computeMetadata/v1/project/project-id",
        headers={"Metadata-Flavor": "Google"},
    )
    try:
        with urllib.request.urlopen(request, timeout=1) as reply:  # noqa: S310 - a fixed internal URL
            return reply.read().decode() or None
    except OSError:
        return None


class CloudFormatter(logging.Formatter):
    """One JSON object per line, in the shape Cloud Logging reads."""

    def format(self, record: logging.LogRecord) -> str:
        out: dict[str, Any] = {
            "severity": record.levelname,
            "message": record.getMessage(),
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "logger": record.name,
        }
        if record.exc_info:
            out["message"] += "\n" + self.formatException(record.exc_info)
        fields = getattr(record, "fields", None)
        if fields:
            out |= fields
        if (trace := trace_id.get()) and _project:
            out["logging.googleapis.com/trace"] = f"projects/{_project}/traces/{trace}"
        return json.dumps(out, ensure_ascii=False, default=str)


class PlainFormatter(logging.Formatter):
    """Text for a terminal, with an event's fields after its message."""

    def __init__(self):
        super().__init__("%(asctime)s %(levelname)s %(name)s: %(message)s")

    def format(self, record: logging.LogRecord) -> str:
        line = super().format(record)
        fields = getattr(record, "fields", None)
        if fields:
            line += " " + " ".join(f"{k}={v}" for k, v in fields.items() if k != "event")
        return line


def setup_logging() -> None:
    """Our own lines from INFO up; other libraries' only from WARNING (httpx and
    the MCP SDK log every request at INFO)."""
    global _project
    cloud = on_cloud_run() or os.environ.get("OPEN_MEMORY_LOG_FORMAT") == "json"
    if on_cloud_run():
        _project = _gcp_project()
    handler = logging.StreamHandler(sys.stdout if cloud else sys.stderr)
    handler.setFormatter(CloudFormatter() if cloud else PlainFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.WARNING)
    log.setLevel(os.environ.get("OPEN_MEMORY_LOG_LEVEL", "INFO").upper())


def event(name: str, level: int = logging.INFO, **fields: Any) -> None:
    """Something worth counting: a tool call, a sign-in, an app connecting."""
    fields = {k: v for k, v in fields.items() if v is not None}
    log.log(level, name, extra={"fields": {"event": name, **fields}})


def note(**fields: Any) -> None:
    """Add fields to the tool call in progress, if there is one."""
    current = call_fields.get()
    if current is not None:
        current.update({k: v for k, v in fields.items() if v is not None})


# Group unverified app names to bound metric cardinality.
_FAMILIES = [
    ("claude code", "Claude Code"),
    ("claude", "Claude"),
    ("codex", "Codex"),
    ("chatgpt", "ChatGPT"),
    ("openai", "ChatGPT"),
    ("cursor", "Cursor"),
    ("grok", "Grok"),
    ("gemini", "Gemini"),
]


def app_family(name: str | None) -> str | None:
    """'Claude Code (open-memory)' → 'Claude Code'; an unknown name → 'other'."""
    if not name:
        return None
    lower = name.lower()
    return next((family for key, family in _FAMILIES if key in lower), "other")


def _counts(result: Any) -> dict[str, int] | None:
    """How many of each thing a tool returned (nodes, saved, ...): sizes only."""
    data = getattr(result, "structured_content", None) or getattr(result, "structuredContent", None)
    if isinstance(result, dict):
        data = result
    if not isinstance(data, dict):
        return None
    counts = {k: len(v) for k, v in data.items() if isinstance(v, list)}
    return counts or None


def _error_fields(exc: BaseException) -> dict[str, Any]:
    """What went wrong, without the message: error texts can quote what was
    sent (a memory, a name, a key). The type of the innermost cause says which
    kind of failure (NotFound, InvalidInput, Conflict, ValidationError, ...);
    for bad arguments, the fields that failed and how."""
    root = exc
    while root.__cause__ is not None:
        root = root.__cause__
    out: dict[str, Any] = {"error_type": type(root).__name__}
    if isinstance(root, ValidationError):
        out["invalid"] = [
            # A key the tool doesn't take is the caller's own text: shown as <extra>.
            "<extra>" if e["type"] == "extra_forbidden" else ".".join(str(part) for part in e["loc"]) + ":" + e["type"]
            for e in root.errors()
        ][:10]
    return out


def logged_tool_calls(
    call_tool: Callable[..., Awaitable[Any]], accepted: dict[str, set[str]]
) -> Callable[..., Awaitable[Any]]:
    """Wraps the MCP tool manager's call_tool: one `tool_call` event per call,
    with how long it took, its outcome, and which app and user it was for.
    `accepted` is each tool's argument names: only those are logged, since
    the caller chooses the keys and could put any text in one."""

    async def call(name: str, arguments: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        known = accepted.get(name, set())
        given = set(arguments or {})
        fields: dict[str, Any] = {"tool": name if name in accepted else "unknown", "args": sorted(given & known)}
        if given - known:
            fields["unknown_args"] = len(given - known)
        token = call_fields.set(fields)
        start = time.perf_counter()
        level = logging.INFO
        try:
            result = await call_tool(name, arguments, *args, **kwargs)
        except Exception as exc:
            fields["outcome"] = "error"
            fields.update(_error_fields(exc))
            level = logging.ERROR if type(exc).__name__ == "UnexpectedToolError" else logging.WARNING
            raise
        else:
            fields["outcome"] = "success"
            fields["counts"] = _counts(result)
            return result
        finally:
            fields["duration_ms"] = round((time.perf_counter() - start) * 1000, 1)
            call_fields.reset(token)
            event("tool_call", level, **fields)

    return call


def trace_from_header(value: str | None) -> str | None:
    """`X-Cloud-Trace-Context: TRACE_ID/SPAN_ID;o=1` → TRACE_ID."""
    if not value:
        return None
    trace = value.split("/", 1)[0].strip()
    return trace or None


@contextlib.contextmanager
def request_trace(header: str | None):
    token = trace_id.set(trace_from_header(header))
    try:
        yield
    finally:
        trace_id.reset(token)


def started(**fields: Any) -> None:
    """The server is ready: with how long that took, which shows what a cold start costs."""
    event(
        "startup",
        startup_s=round(time.monotonic() - STARTED, 2),
        revision=os.environ.get("K_REVISION"),
        **fields,
    )
