import pytest

from toboggan.core.filemap import RemoteFileMap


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
