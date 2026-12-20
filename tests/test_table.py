from toboggan.core.utils.table import format_table


class TestBasicTable:
    def test_title_and_rules(self):
        output = format_table(
            ("User", "Shell"),
            [("root (0)", "/bin/sh")],
            title="System users",
            max_width=80,
        )
        lines = output.splitlines()
        assert lines[0] == "System users:"
        assert set(lines[1]) == {"-"}
        assert lines[2] == "User     | Shell"
        assert lines[3] == lines[1]
        assert lines[4] == "root (0) | /bin/sh"
        assert lines[5] == lines[1]
        assert len(lines) == 6

    def test_without_title(self):
        output = format_table(("A",), [("1",)], max_width=80)
        assert not output.startswith("\n")
        assert output.splitlines() == ["-", "A", "-", "1", "-"]

    def test_no_unicode_box_drawing(self):
        output = format_table(("A", "B"), [("1", "2")], title="T", max_width=80)
        assert output.isascii()


class TestColumnWidths:
    def test_widths_follow_longest_cell(self):
        output = format_table(
            ("User", "Shell"),
            [("a", "/bin/sh"), ("averylongusername", "/bin/bash")],
            max_width=120,
        )
        lines = output.splitlines()
        assert "averylongusername | /bin/bash" in lines
        # Short cells are padded to the same column width.
        assert "a                 | /bin/sh" in lines

    def test_header_longer_than_cells(self):
        output = format_table(("Primary Group",), [("x",)], max_width=80)
        lines = output.splitlines()
        assert lines[0] == "-" * len("Primary Group")
        assert lines[1] == "Primary Group"
        assert lines[3] == "x"

    def test_rule_matches_table_width(self):
        output = format_table(("AA", "BB"), [("1", "2")], max_width=80)
        lines = output.splitlines()
        assert len(lines[0]) == len("AA | BB")

    def test_non_string_cells_are_coerced(self):
        output = format_table(("Uid",), [(1000,), (None,)], max_width=80)
        assert "1000" in output
        assert "None" in output


class TestEmptyData:
    def test_empty_rows_with_title(self):
        assert format_table(("User",), [], title="System users") == "System users:\nNo data."

    def test_empty_rows_without_title(self):
        assert format_table(("User",), []) == "No data."

    def test_custom_empty_message(self):
        output = format_table((), [], title="System users", empty_message="No system users found.")
        assert output == "System users:\nNo system users found."

    def test_no_headers_skips_header_row(self):
        output = format_table((), [("value",)], max_width=80)
        assert output.splitlines() == ["-----", "value", "-----"]


class TestTruncation:
    def test_long_cell_is_truncated_to_max_width(self):
        output = format_table(
            ("Groups",),
            [("g" * 200,)],
            max_width=40,
        )
        for line in output.splitlines():
            assert len(line) <= 40
        assert output.splitlines()[3].endswith("...")

    def test_truncation_shrinks_the_widest_column_first(self):
        output = format_table(
            ("User", "Groups"),
            [("root", "x" * 100)],
            max_width=30,
        )
        row = output.splitlines()[3]
        assert row.startswith("root | ")
        assert len(row) <= 30

    def test_narrow_width_has_no_room_for_ellipsis(self):
        output = format_table(("A", "B"), [("abcdef", "ghijkl")], max_width=8)
        assert "..." not in output

    def test_short_cells_are_untouched(self):
        output = format_table(("User",), [("root",)], max_width=200)
        assert "root" in output
        assert "..." not in output


class TestColumnCounts:
    def test_single_column(self):
        output = format_table(("Only",), [("a",), ("bb",)], max_width=80)
        assert output.splitlines()[3:5] == ["a", "bb"]

    def test_five_columns(self):
        output = format_table(
            ("A", "B", "C", "D", "E"),
            [("1", "2", "3", "4", "5")],
            max_width=80,
        )
        assert output.splitlines()[1] == "A | B | C | D | E"
        assert output.splitlines()[3] == "1 | 2 | 3 | 4 | 5"

    def test_ragged_rows_are_padded(self):
        output = format_table(("A", "B", "C"), [("1",), ("1", "2", "3")], max_width=80)
        lines = output.splitlines()
        assert lines[3] == "1"
        assert lines[4] == "1 | 2 | 3"

    def test_row_longer_than_headers_widens_the_table(self):
        output = format_table(("A",), [("1", "2")], max_width=80)
        assert output.splitlines()[3] == "1 | 2"
