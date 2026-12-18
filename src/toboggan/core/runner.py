# toboggan/core/runner.py

# Built-in imports
from __future__ import annotations

import json
import shlex
import time
from dataclasses import asdict, dataclass

# External library imports
from loguru import logger

# Local library imports
from .action import NamedPipe
from .executor import Executor


@dataclass(slots=True)
class Result:
    """Outcome of a single command or action execution."""

    kind: str  # "command" or "action"
    input: str
    ok: bool
    output: str | None = None
    error: str | None = None
    duration: float | None = None

    def to_json(self) -> str:
        d = {k: v for k, v in asdict(self).items() if v is not None}
        return json.dumps(d, ensure_ascii=False)


def parse_action_args(raw_args: list[str]) -> tuple[list[str], dict[str, str | bool]]:
    """Parse action arguments into positional and keyword args.

    Mirrors the terminal's ad-hoc parser: ``--key=value``, ``--key value``,
    ``--flag`` (boolean), ``-h``, and bare positionals.
    """
    keyword_args: dict[str, str | bool] = {}
    positional_args: list[str] = []

    i = 0
    while i < len(raw_args):
        arg = raw_args[i]

        if arg.startswith("--") and "=" in arg:
            key, value = arg[2:].split("=", 1)
            keyword_args[key.replace("-", "_")] = value
            i += 1
        elif arg.startswith("--"):
            key = arg[2:].replace("-", "_")
            if i + 1 < len(raw_args) and not raw_args[i + 1].startswith("--"):
                keyword_args[key] = raw_args[i + 1]
                i += 2
            else:
                keyword_args[key] = True
                i += 1
        elif arg == "-h":
            keyword_args["h"] = True
            i += 1
        else:
            positional_args.append(arg)
            i += 1

    keyword_args.pop("executor", None)
    return positional_args, keyword_args


class CommandRunner:
    """Non-interactive command and action runner.

    Accepts the same input syntax as the interactive terminal: bare commands
    go through ``remote_execute``; lines prefixed with ``!`` dispatch the
    matching action.
    """

    def __init__(self, executor: Executor, prefix: str = "!"):
        self._executor = executor
        self._prefix = prefix

    def run_line(self, line: str) -> Result:
        """Execute a single line and return a structured result."""
        line = line.strip()
        if not line:
            return Result(kind="command", input=line, ok=True, output="")

        if line.startswith(self._prefix):
            return self._run_action(line)
        return self._run_command(line)

    def _run_command(self, line: str) -> Result:
        start = time.monotonic()
        try:
            output = self._executor.remote_execute(command=line)
            elapsed = time.monotonic() - start
            return Result(
                kind="command",
                input=line,
                ok=True,
                output=output or "",
                duration=round(elapsed, 3),
            )
        except Exception as exc:
            elapsed = time.monotonic() - start
            return Result(
                kind="command",
                input=line,
                ok=False,
                error=str(exc),
                duration=round(elapsed, 3),
            )

    def _run_action(self, line: str) -> Result:
        start = time.monotonic()
        body = line[len(self._prefix) :].strip()

        try:
            parts = shlex.split(body)
        except ValueError as exc:
            return Result(kind="action", input=line, ok=False, error=f"Parse error: {exc}")

        if not parts:
            return Result(kind="action", input=line, ok=False, error="Empty action")

        command = parts[0]
        raw_args = parts[1:]

        try:
            actions_dict = self._executor.action_manager.get_actions()
        except Exception as exc:
            return Result(kind="action", input=line, ok=False, error=str(exc))

        if command not in actions_dict:
            return Result(kind="action", input=line, ok=False, error=f"Unknown action: {command}")

        targeted_action = actions_dict[command]

        try:
            action_class = self._executor.action_manager.load_action_from_path(targeted_action["path"])
        except Exception as exc:
            return Result(kind="action", input=line, ok=False, error=f"Failed to load action: {exc}")

        if not action_class:
            return Result(kind="action", input=line, ok=False, error=f"Action '{command}' failed to load")

        if issubclass(action_class, NamedPipe):
            return Result(kind="action", input=line, ok=False, error="Named pipe actions require interactive mode")

        positional_args, keyword_args = parse_action_args(raw_args)

        try:
            action = action_class(self._executor)
            if positional_args or keyword_args:
                action_output = action.run(*positional_args, **keyword_args)
            else:
                action_output = action.run()
        except TypeError as exc:
            elapsed = time.monotonic() - start
            return Result(kind="action", input=line, ok=False, error=f"Bad arguments: {exc}", duration=round(elapsed, 3))
        except Exception as exc:
            elapsed = time.monotonic() - start
            return Result(kind="action", input=line, ok=False, error=str(exc), duration=round(elapsed, 3))

        elapsed = time.monotonic() - start

        if action_output is None or isinstance(action_output, bool):
            output_str = None if action_output is None else str(action_output).lower()
            return Result(kind="action", input=line, ok=action_output is not False, output=output_str, duration=round(elapsed, 3))

        return Result(kind="action", input=line, ok=True, output=str(action_output), duration=round(elapsed, 3))
