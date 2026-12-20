# toboggan/core/actions/ps/linux.py

from loguru import logger

from toboggan.core.action import BaseAction
from toboggan.core.utils.table import format_table

_RECORD_SEP = "@@TBG@@"
_FLAG_REJECTIONS = (
    "unrecognized option",
    "invalid option",
    "unknown option",
    "bad option",
    "usage:",
    "busybox",
)


class PsAction(BaseAction):
    """List running processes using ps or /proc fallback."""

    DESCRIPTION = "List running processes as a tree (falls back to /proc if ps is unavailable)."

    def run(self) -> str:
        """List processes with ps, falling back to /proc when ps is unusable."""
        ps = self._os_helper.get_command_location("ps")
        if not ps:
            logger.info("ps not found; reading from /proc.")
            return self._proc_fallback()

        for flags in ("auxww --forest", "-ef --forest", "auxww"):
            result = self._executor.remote_execute(f"{ps} {flags}", retry=False)
            if result and "PID" in result:
                return result.strip()
            if result and self._rejects_flags(result):
                logger.info("ps rejected its flags; retrying without them.")
                break

        result = self._executor.remote_execute(ps, retry=False)
        if result and "PID" in result:
            return result.strip()

        logger.info("ps unusable; reading from /proc.")
        return self._proc_fallback()

    @staticmethod
    def _rejects_flags(output: str) -> bool:
        lowered = output.lower()
        return any(marker in lowered for marker in _FLAG_REJECTIONS)

    @staticmethod
    def _split_proc_line(line: str) -> tuple[str, str, str] | None:
        """Split a filename-prefixed grep line into its PID, source file and payload."""
        path, separator, payload = line.partition(":")
        if not separator:
            return None
        parts = path.split("/")
        if len(parts) != 4 or parts[1] != "proc" or not parts[2].isdigit():
            return None
        return parts[2], parts[3], payload

    @classmethod
    def _parse_proc_dump(cls, raw: str) -> dict[str, dict[str, str]]:
        """Fold the stat, status and cmdline dumps into one record per PID."""
        records: dict[str, dict[str, str]] = {}
        arguments: dict[str, list[str]] = {}

        for line in raw.splitlines():
            split = cls._split_proc_line(line)
            if not split:
                continue
            pid, source, payload = split
            record = records.setdefault(pid, {"ppid": "0", "uid": "?", "comm": "?", "cmdline": ""})

            if source == "status":
                fields = payload.split()
                if len(fields) > 1 and fields[1].isdigit():
                    record["uid"] = fields[1]
            elif source == "stat":
                cls._apply_stat(record, payload)
            elif source == "cmdline" and payload.strip():
                arguments.setdefault(pid, []).append(payload.strip())

        for pid, argv in arguments.items():
            records[pid]["cmdline"] = " ".join(argv)

        return records

    @staticmethod
    def _apply_stat(record: dict[str, str], payload: str) -> None:
        """Pull comm and ppid out of a /proc/<pid>/stat line."""
        # Format is "<pid> (comm) <state> <ppid> ..." and comm may itself hold
        # spaces or parentheses, so anchor on the final ')'.
        open_paren = payload.find("(")
        close_paren = payload.rfind(")")
        if open_paren == -1 or close_paren < open_paren:
            return

        record["comm"] = payload[open_paren + 1 : close_paren]
        fields = payload[close_paren + 1 :].split()
        if len(fields) > 1 and fields[1].isdigit():
            record["ppid"] = fields[1]

    def _proc_fallback(self) -> str:
        grep = self._os_helper.get_command_location("grep")
        if not grep:
            return "Error: grep required for /proc fallback."

        # POSIX grep prefixes each line with its filename when given several
        # file operands, so one pass reads every PID instead of a round trip
        # per process. cmdline is NUL-separated, which grep treats as line
        # breaks, so its arguments arrive as separate lines and are rejoined.
        script = (
            f"{grep} '' /proc/[0-9]*/stat 2>/dev/null; "
            f"{grep} '^Uid:' /proc/[0-9]*/status 2>/dev/null; "
            f"{grep} '' /proc/[0-9]*/cmdline 2>/dev/null"
        )
        raw = self._executor.remote_execute(script, retry=False, debug=False)
        if not raw or not raw.strip():
            return "Error: cannot read /proc."

        records = self._parse_proc_dump(raw)
        if not records:
            return "No process information retrieved."

        # Build tree.
        children: dict[str, list[str]] = {}
        for pid, info in records.items():
            children.setdefault(info["ppid"], []).append(pid)

        roots = sorted(
            [pid for pid, info in records.items()
             if info["ppid"] not in records or info["ppid"] == "0"],
            key=int,
        )

        rows: list[tuple[str, str, str]] = []

        def render(pid: str, prefix: str, is_last: bool, is_root: bool) -> None:
            info = records[pid]
            display = info["cmdline"] if info["cmdline"] else f"[{info['comm']}]"
            tree = "" if is_root else (prefix + ("`- " if is_last else "|- "))
            rows.append((pid, info["uid"], f"{tree}{display}"))

            kids = sorted(children.get(pid, []), key=int)
            for i, child in enumerate(kids):
                child_prefix = "" if is_root else (prefix + ("   " if is_last else "|  "))
                render(child, child_prefix, i == len(kids) - 1, False)

        for root in roots:
            render(root, "", True, True)

        logger.success(f"Found {len(records)} process(es).")
        return format_table(("PID", "UID", "COMMAND"), rows, title="Processes")
