import pytest

from toboggan.core.filemap import LsEntry, RemoteFileMap


class TestParseLsEntries:
    """parse_ls_entries must handle output from any ls variant the user runs."""

    def test_plain_ls_gives_no_detail(self):
        output = "bin\ndev\netc\n"
        entries = RemoteFileMap.parse_ls_entries(output)
        assert entries["bin"] == LsEntry(is_dir=None, detail="")

    def test_ls_la_long_format(self):
        output = (
            "total 64\n"
            "drwxr-xr-x   21 root root  4096 Dec 20  2026 .\n"
            "drwxr-xr-x   21 root root  4096 Dec 20  2026 ..\n"
            "drwxr-xr-x    2 root root  4096 Nov  5  2025 bin\n"
            "-rw-r--r--    1 root root   220 Jan  6  2022 .profile\n"
        )
        entries = RemoteFileMap.parse_ls_entries(output)
        assert "." not in entries
        assert ".." not in entries
        assert entries["bin"].is_dir is True
        assert "root root" in entries["bin"].detail
        assert entries[".profile"].is_dir is False
        assert entries[".profile"].detail != ""

    def test_ls_lath_human_readable_sizes(self):
        output = (
            "total 12K\n"
            "drwxr-xr-x  3 admin admin 4.0K Dec 20 14:30 .\n"
            "drwxr-xr-x 10 root  root  4.0K Dec 19 09:00 ..\n"
            "-rw-------  1 admin admin 1.2K Dec 20 14:30 .bash_history\n"
            "drwx------  2 admin admin 4.0K Dec 18 11:15 .ssh\n"
        )
        entries = RemoteFileMap.parse_ls_entries(output)
        assert ".bash_history" in entries
        assert entries[".bash_history"].is_dir is False
        assert "1.2K" in entries[".bash_history"].detail
        assert entries[".ssh"].is_dir is True

    def test_ls_l_symlinks_stay_unknown(self):
        output = "lrwxrwxrwx 1 root root 7 Jan 1 00:00 lib -> usr/lib\n"
        entries = RemoteFileMap.parse_ls_entries(output)
        assert entries["lib"].is_dir is None

    def test_detail_format_is_compact(self):
        output = "drwxr-xr-x    2 root     root         874 Dec 29  2025 sbin\n"
        entries = RemoteFileMap.parse_ls_entries(output)
        assert entries["sbin"].detail == "drwxr-xr-x root root 874 Dec 29  2025"

    def test_busybox_ls_l(self):
        output = (
            "drwxr-xr-x    7 root     root        3.1K Dec 16 19:57 dev\n"
            "-rwxr-xr-x    1 root     root         136 Dec 16 19:57 init\n"
        )
        entries = RemoteFileMap.parse_ls_entries(output)
        assert entries["dev"].is_dir is True
        assert entries["init"].is_dir is False
        assert "3.1K" in entries["dev"].detail


class TestParseLsOutput:
    def test_simple_listing(self):
        output = "bin\ndev\netc\nhome\n"
        entries = RemoteFileMap.parse_ls_output(output)
        assert "bin" in entries
        assert "dev" in entries
        assert entries["bin"] is None  # type unknown from bare ls

    def test_long_format(self):
        output = (
            "total 48\n"
            "drwxr-xr-x    2 root     root         874 Dec 29  2025 sbin\n"
            "-rw-r--r--    1 root     root        1234 Dec 29  2025 file.txt\n"
            "lrwxrwxrwx    1 root     root           8 Dec 29  2025 run -> /var/run\n"
        )
        entries = RemoteFileMap.parse_ls_output(output)
        assert entries["sbin"] is True
        assert entries["file.txt"] is False
        assert entries["run"] is None  # symlink, unknown target type

    def test_long_format_with_time(self):
        output = "drwxr-xr-x    7 root     root        3.1K Dec 16 19:57 dev\n"
        entries = RemoteFileMap.parse_ls_output(output)
        assert entries["dev"] is True

    def test_dot_entries_skipped(self):
        output = ".\n..\nbin\n"
        entries = RemoteFileMap.parse_ls_output(output)
        assert "." not in entries
        assert ".." not in entries
        assert "bin" in entries

    def test_long_format_dot_entries_skipped(self):
        output = (
            "drwxrwxr-x   18 root     root         290 Dec 29  2025 ..\n"
            "drwxrwxr-x   18 root     root         290 Dec 29  2025 .\n"
            "drwxr-xr-x    7 root     root        3.1K Dec 16 19:57 dev\n"
        )
        entries = RemoteFileMap.parse_ls_output(output)
        assert "." not in entries
        assert ".." not in entries
        assert entries["dev"] is True

    def test_trailing_slash_marks_directory(self):
        output = "bin/\nfile.txt\n"
        entries = RemoteFileMap.parse_ls_output(output)
        assert entries["bin"] is True
        assert entries["file.txt"] is None

    def test_empty_output(self):
        assert RemoteFileMap.parse_ls_output("") == {}
        assert RemoteFileMap.parse_ls_output("   \n  ") == {}


class TestUpdate:
    def test_basic_merge(self):
        fm = RemoteFileMap()
        fm.update("/", {"bin": True, "etc": True})
        fm.update("/", {"tmp": True, "var": None})
        result = fm.completions("", "/")
        names = [name for name, _ in result]
        assert "bin" in names
        assert "tmp" in names

    def test_known_type_not_downgraded(self):
        fm = RemoteFileMap()
        fm.update("/home", {"admin": True})
        fm.update("/home", {"admin": None})  # should not overwrite
        result = fm.completions("admin", "/home")
        assert result == [("admin", True)]

    def test_unknown_type_upgraded(self):
        fm = RemoteFileMap()
        fm.update("/home", {"admin": None})
        fm.update("/home", {"admin": True})
        result = fm.completions("admin", "/home")
        assert result == [("admin", True)]


class TestMarkDirectory:
    def test_marks_in_parent(self):
        fm = RemoteFileMap()
        fm.mark_directory("/home/admin")
        result = fm.completions("admin", "/home")
        assert result == [("admin", True)]

    def test_root_child(self):
        fm = RemoteFileMap()
        fm.mark_directory("/data")
        result = fm.completions("da", "/")
        assert result == [("data", True)]


class TestCompletions:
    @pytest.fixture()
    def fm(self):
        fm = RemoteFileMap()
        fm.update("/", {"bin": True, "data": True, "dev": True, "etc": True, "home": True, "tmp": True})
        fm.update("/home", {"admin": True, "root": True, "supervisor": True})
        fm.update("/data", {"CA": True, "cferam": False, "zcfg_config.json": False})
        return fm

    def test_absolute_prefix(self, fm):
        result = fm.completions("/ho", "/")
        assert [name for name, _ in result] == ["home"]

    def test_relative_prefix(self, fm):
        result = fm.completions("da", "/")
        assert [name for name, _ in result] == ["data"]

    def test_subdir_completions(self, fm):
        result = fm.completions("/home/ad", "/")
        assert [name for name, _ in result] == ["admin"]

    def test_empty_partial_lists_all(self, fm):
        result = fm.completions("", "/home")
        names = [name for name, _ in result]
        assert names == ["admin", "root", "supervisor"]

    def test_trailing_slash(self, fm):
        result = fm.completions("/home/", "/")
        names = [name for name, _ in result]
        assert names == ["admin", "root", "supervisor"]

    def test_dirs_only_skips_files(self, fm):
        result = fm.completions("", "/data", dirs_only=True)
        names = [name for name, _ in result]
        assert "CA" in names
        assert "cferam" not in names
        assert "zcfg_config.json" not in names

    def test_uncached_directory_returns_empty(self, fm):
        result = fm.completions("", "/nonexistent")
        assert result == []

    def test_relative_path_with_subdir(self, fm):
        result = fm.completions("home/ad", "/")
        assert [name for name, _ in result] == ["admin"]
