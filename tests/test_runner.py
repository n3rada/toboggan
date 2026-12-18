# tests/test_runner.py

import json
from unittest.mock import MagicMock

import pytest

from toboggan.core.runner import CommandRunner, Result, parse_action_args


class TestParseActionArgs:
    def test_positional_only(self):
        pos, kw = parse_action_args(["/etc/passwd", "/tmp"])
        assert pos == ["/etc/passwd", "/tmp"]
        assert kw == {}

    def test_key_value(self):
        pos, kw = parse_action_args(["--remote-path", "/tmp/file"])
        assert pos == []
        assert kw == {"remote_path": "/tmp/file"}

    def test_key_equals_value(self):
        pos, kw = parse_action_args(["--port=8080"])
        assert pos == []
        assert kw == {"port": "8080"}

    def test_boolean_flag(self):
        pos, kw = parse_action_args(["--verbose", "--force"])
        assert kw == {"verbose": True, "force": True}
        assert pos == []

    def test_mixed(self):
        pos, kw = parse_action_args(["/etc/passwd", "--local-path", "/tmp", "--force"])
        assert pos == ["/etc/passwd"]
        assert kw == {"local_path": "/tmp", "force": True}

    def test_executor_stripped(self):
        _, kw = parse_action_args(["--executor", "something"])
        assert "executor" not in kw

    def test_short_help(self):
        _, kw = parse_action_args(["-h"])
        assert kw == {"h": True}

    def test_empty(self):
        pos, kw = parse_action_args([])
        assert pos == []
        assert kw == {}


class TestResult:
    def test_to_json_command_success(self):
        r = Result(kind="command", input="id", ok=True, output="uid=0(root)\n", duration=0.5)
        d = json.loads(r.to_json())
        assert d["kind"] == "command"
        assert d["ok"] is True
        assert d["output"] == "uid=0(root)\n"
        assert d["duration"] == 0.5
        assert "error" not in d

    def test_to_json_action_failure(self):
        r = Result(kind="action", input="!download /x", ok=False, error="not found")
        d = json.loads(r.to_json())
        assert d["ok"] is False
        assert d["error"] == "not found"
        assert "output" not in d
        assert "duration" not in d

    def test_to_json_minimal(self):
        r = Result(kind="command", input="", ok=True)
        d = json.loads(r.to_json())
        assert set(d.keys()) == {"kind", "input", "ok"}


def _make_executor():
    ex = MagicMock()
    ex.action_manager.get_actions.return_value = {}
    return ex


def _stub_action(executor, return_value):
    """Wire a fake action class into the executor mock.

    Returns a real class so ``issubclass()`` works in the runner.
    """
    call_log = MagicMock()

    class FakeAction:
        def __init__(self, _executor):
            pass

        def run(self, *args, **kwargs):
            call_log(*args, **kwargs)
            return return_value

    executor.action_manager.load_action_from_path.return_value = FakeAction
    return call_log


class TestCommandRunner:
    def test_empty_line(self):
        result = CommandRunner(_make_executor()).run_line("")
        assert result.ok is True
        assert result.output == ""

    def test_raw_command(self):
        ex = _make_executor()
        ex.remote_execute.return_value = "uid=0(root)"
        result = CommandRunner(ex).run_line("id")
        assert result.ok is True
        assert result.kind == "command"
        assert result.output == "uid=0(root)"
        ex.remote_execute.assert_called_once_with(command="id")

    def test_raw_command_failure(self):
        ex = _make_executor()
        ex.remote_execute.side_effect = RuntimeError("timeout")
        result = CommandRunner(ex).run_line("id")
        assert result.ok is False
        assert "timeout" in result.error

    def test_unknown_action(self):
        result = CommandRunner(_make_executor()).run_line("!nonexistent")
        assert result.ok is False
        assert "Unknown action" in result.error

    def test_action_returns_string(self):
        ex = _make_executor()
        ex.action_manager.get_actions.return_value = {"ip": {"path": "/fake"}}
        _stub_action(ex, "eth0: 10.0.0.1")
        result = CommandRunner(ex).run_line("!ip")
        assert result.ok is True
        assert result.output == "eth0: 10.0.0.1"

    def test_action_returns_bool_false(self):
        ex = _make_executor()
        ex.action_manager.get_actions.return_value = {"download": {"path": "/fake"}}
        _stub_action(ex, False)
        result = CommandRunner(ex).run_line("!download /etc/shadow")
        assert result.ok is False
        assert result.output == "false"

    def test_action_returns_none(self):
        ex = _make_executor()
        ex.action_manager.get_actions.return_value = {"privbins": {"path": "/fake"}}
        _stub_action(ex, None)
        result = CommandRunner(ex).run_line("!privbins")
        assert result.ok is True
        assert result.output is None

    def test_action_with_args(self):
        ex = _make_executor()
        ex.action_manager.get_actions.return_value = {"download": {"path": "/fake"}}
        call_log = _stub_action(ex, True)
        result = CommandRunner(ex).run_line("!download /etc/passwd --local-path /tmp")
        assert result.ok is True
        call_log.assert_called_once_with("/etc/passwd", local_path="/tmp")

    def test_named_pipe_rejected(self):
        from toboggan.core.action import NamedPipe

        class FakeFifo(NamedPipe):
            pass

        ex = _make_executor()
        ex.action_manager.get_actions.return_value = {"fifo": {"path": "/fake"}}
        ex.action_manager.load_action_from_path.return_value = FakeFifo
        result = CommandRunner(ex).run_line("!fifo")
        assert result.ok is False
        assert "interactive" in result.error.lower()

    def test_custom_prefix(self):
        ex = _make_executor()
        ex.remote_execute.return_value = "ok"
        result = CommandRunner(ex, prefix="@").run_line("!not_an_action")
        assert result.kind == "command"
        ex.remote_execute.assert_called_once()
