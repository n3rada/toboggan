# tests/test_ps.py

from toboggan.core.actions.ps.linux import PsAction


class TestSplitProcLine:
    def test_stat_line_is_routed_to_its_pid_and_file(self):
        assert PsAction._split_proc_line("/proc/42/stat:42 (sh) S 1 42") == ("42", "stat", "42 (sh) S 1 42")

    def test_payload_colons_are_kept(self):
        pid, source, payload = PsAction._split_proc_line("/proc/7/cmdline:a:b:c")
        assert (pid, source, payload) == ("7", "cmdline", "a:b:c")

    def test_unprefixed_line_is_rejected(self):
        assert PsAction._split_proc_line("42 (sh) S 1 42") is None

    def test_non_proc_path_is_rejected(self):
        assert PsAction._split_proc_line("/etc/passwd:root:x:0:0") is None

    def test_non_numeric_pid_is_rejected(self):
        assert PsAction._split_proc_line("/proc/self/stat:1 (sh) S 0 1") is None


class TestParseProcDump:
    def test_stat_status_and_cmdline_are_folded_per_pid(self):
        raw = "\n".join([
            "/proc/1/stat:1 (init) S 0 1 1 0 -1 4194560 590",
            "/proc/1/status:Uid:\t0\t0\t0\t0",
            "/proc/1/cmdline:/sbin/init",
        ])

        assert PsAction._parse_proc_dump(raw) == {
            "1": {"ppid": "0", "uid": "0", "comm": "init", "cmdline": "/sbin/init"},
        }

    def test_nul_split_arguments_are_rejoined(self):
        raw = "\n".join([
            "/proc/434/stat:434 (crond) S 1 434 434",
            "/proc/434/cmdline:/usr/sbin/crond",
            "/proc/434/cmdline:-c",
            "/proc/434/cmdline:/var/spool/cron/crontabs",
            "/proc/434/cmdline:-b",
        ])

        assert PsAction._parse_proc_dump(raw)["434"]["cmdline"] == (
            "/usr/sbin/crond -c /var/spool/cron/crontabs -b"
        )

    def test_comm_may_contain_spaces_and_parentheses(self):
        raw = "/proc/900/stat:900 (my (odd) proc) S 1 900 900"
        record = PsAction._parse_proc_dump(raw)["900"]

        assert record["comm"] == "my (odd) proc"
        assert record["ppid"] == "1"

    def test_missing_fields_keep_their_defaults(self):
        raw = "/proc/55/stat:55 (kworker) S 2 0 0"
        assert PsAction._parse_proc_dump(raw)["55"] == {
            "ppid": "2",
            "uid": "?",
            "comm": "kworker",
            "cmdline": "",
        }

    def test_empty_cmdline_lines_are_ignored(self):
        raw = "\n".join([
            "/proc/1/stat:1 (init) S 0 1 1",
            "/proc/1/cmdline:",
            "/proc/1/cmdline:",
        ])

        assert PsAction._parse_proc_dump(raw)["1"]["cmdline"] == ""

    def test_unparsable_lines_are_skipped(self):
        raw = "\n".join([
            "grep: /proc/1/stat: No such file or directory",
            "/proc/1/stat:1 (init) S 0 1 1",
        ])

        assert list(PsAction._parse_proc_dump(raw)) == ["1"]


class TestRejectsFlags:
    def test_busybox_usage_text_is_detected(self):
        assert PsAction._rejects_flags("ps: unrecognized option: forest") is True
        assert PsAction._rejects_flags("BusyBox v1.24.1 multi-call binary.") is True
        assert PsAction._rejects_flags("Usage: ps [-o COL1,COL2=HEADER]") is True

    def test_real_listing_is_not_mistaken_for_an_error(self):
        assert PsAction._rejects_flags("  PID USER       VSZ STAT COMMAND\n    1 root  6352 S init") is False
