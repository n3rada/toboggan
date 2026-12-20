# toboggan/core/utils/table.py

# Built-in imports
from __future__ import annotations

import shutil
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

SEPARATOR = " | "


def format_table(
    headers: Sequence[object],
    rows: Iterable[Sequence[object]],
    title: str | None = None,
    max_width: int | None = None,
    empty_message: str = "No data.",
) -> str:
    """Render headers and rows as an ASCII table that fits the terminal width."""
    header_cells = [str(header) for header in headers]
    body = [[str(cell) for cell in row] for row in rows]

    prefix = f"{title}:\n" if title else ""

    if not body:
        return f"{prefix}{empty_message}"

    columns = max(len(header_cells), max(len(row) for row in body))
    header_cells += [""] * (columns - len(header_cells))
    for row in body:
        row += [""] * (columns - len(row))

    if max_width is None:
        max_width = shutil.get_terminal_size((80, 20)).columns

    widths = [max(len(header_cells[index]), *(len(row[index]) for row in body)) for index in range(columns)]
    budget = max(max_width - len(SEPARATOR) * (columns - 1), columns)
    widths = _fit_widths(widths, budget)

    rule = "-" * min(max_width, sum(widths) + len(SEPARATOR) * (columns - 1))

    lines = []
    if title:
        lines.append(f"{title}:")
    lines.append(rule)
    if any(header_cells):
        lines.append(_render_row(header_cells, widths))
        lines.append(rule)
    lines.extend(_render_row(row, widths) for row in body)
    lines.append(rule)

    return "\n".join(lines)


def _fit_widths(widths: list[int], budget: int) -> list[int]:
    """Shrink the widest columns until the total fits the budget."""
    if sum(widths) <= budget:
        return widths

    cap = min(max(widths), budget)
    while cap > 1 and sum(min(width, cap) for width in widths) > budget:
        cap -= 1

    return [min(width, cap) for width in widths]


def _render_row(cells: Sequence[str], widths: Sequence[int]) -> str:
    """Pad and truncate cells into a single separated line."""
    rendered = [_truncate(cell, width).ljust(width) for cell, width in zip(cells, widths, strict=True)]

    # Drop trailing empty cells so a short row does not end on a dangling separator.
    while rendered and not rendered[-1].strip():
        rendered.pop()

    return SEPARATOR.join(rendered).rstrip()


def _truncate(text: str, width: int) -> str:
    """Cut text to width, marking the cut with an ellipsis when there is room."""
    if len(text) <= width:
        return text
    if width <= 3:
        return text[:width]
    return text[: width - 3] + "..."
