import json
import logging

from open_memory import telemetry


def record(**fields):
    r = logging.LogRecord("open_memory", logging.INFO, __file__, 1, "tool_call", None, None)
    r.fields = fields
    return r


def test_cloud_lines_are_one_json_object_with_the_request_trace(monkeypatch):
    monkeypatch.setattr(telemetry, "_project", "proj")
    with telemetry.request_trace("abc123/456;o=1"):
        line = telemetry.CloudFormatter().format(record(event="tool_call", tool="remember", outcome="success"))
    out = json.loads(line)
    assert out["severity"] == "INFO" and out["message"] == "tool_call"
    assert out["tool"] == "remember" and out["outcome"] == "success"
    assert out["logging.googleapis.com/trace"] == "projects/proj/traces/abc123"


def test_without_a_request_there_is_no_trace(monkeypatch):
    monkeypatch.setattr(telemetry, "_project", "proj")
    assert "logging.googleapis.com/trace" not in json.loads(telemetry.CloudFormatter().format(record()))


def test_terminal_lines_show_the_fields():
    line = telemetry.PlainFormatter().format(record(event="tool_call", tool="remember", outcome="success"))
    assert line.endswith("tool_call tool=remember outcome=success")


def test_apps_are_grouped_into_a_few_families():
    assert telemetry.app_family("Claude Code (open-memory)") == "Claude Code"
    assert telemetry.app_family("Claude") == "Claude"
    assert telemetry.app_family("codex-mcp-client") == "Codex"
    assert telemetry.app_family("ChatGPT") == "ChatGPT"
    assert telemetry.app_family("x9f3 made up name") == "other"
    assert telemetry.app_family(None) is None
