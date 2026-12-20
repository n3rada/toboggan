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

    def _proc_fallback(self) -> str:
        cat = self._os_helper.get_command_location("cat")
        ls = self._os_helper.get_command_location("ls")
        if not cat or not ls:
            return "Error: cat and ls required for /proc fallback."

        raw = self._executor.remote_execute(f"{ls} -d /proc/[0-9]*", retry=False)
        if not raw or not raw.strip():
            return "Error: cannot list /proc."

        pids = sorted(
            {entry.rsplit("/", 1)[-1] for entry in raw.strip().split()
             if entry.rsplit("/", 1)[-1].isdigit()},
            key=int,
        )
        if not pids:
            return "No processes found."

        # One line per pid: PID@@TBG@@PPID@@TBG@@UID@@TBG@@COMM@@TBG@@CMDLINE
        # All fields are read and joined with printf to avoid newline issues.
        sep = _RECORD_SEP
        record_cmds = []
        for pid in pids:
            record_cmds.append(
                f"pp=$(cat /proc/{pid}/status 2>/dev/null|grep -m1 PPid|cut -f2|tr -cd 0-9);"
                f"u=$(cat /proc/{pid}/status 2>/dev/null|grep -m1 Uid|cut -f2|tr -cd 0-9);"
                f"n=$(cat /proc/{pid}/comm 2>/dev/null|tr -d '\\n');"
                f"c=$(cat /proc/{pid}/cmdline 2>/dev/null|tr '\\0' ' '|tr -d '\\n');"
                f"echo \"{pid}{sep}${{pp:-0}}{sep}${{u:-?}}{sep}${{n:-?}}{sep}$c\""
            )

        batch_size = 10
        records = {}
        for i in range(0, len(record_cmds), batch_size):
            batch = "; ".join(record_cmds[i : i + batch_size])
            result = self._executor.remote_execute(batch, retry=False, debug=False)
            if not result:
                continue
            for line in result.strip().splitlines():
                parts = line.split(sep, 4)
                if len(parts) < 4 or not parts[0].isdigit():
                    continue
                records[parts[0]] = {
                    "ppid": parts[1] if parts[1].isdigit() else "0",
                    "uid": parts[2],
                    "comm": parts[3],
                    "cmdline": parts[4].strip() if len(parts) > 4 else "",
                }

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
