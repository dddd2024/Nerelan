"""Optional display data for tables in an already redacted, bounded answer."""

from __future__ import annotations


def _cell_text(parser, cell: str) -> str:
    if "`" not in cell:
        return cell
    children = parser.parseInline(cell)[0].children or []
    if children and all(item.type in ("text", "code_inline") for item in children):
        return "".join(item.content for item in children)
    return cell


def answer_tables(summary: str) -> list[dict]:
    # Ordinary progress polls do not need a parser. Limit cell expansion
    # from sparse Markdown (many delimiters followed by short rows).
    if "|" not in summary or "\n" not in summary or "-" not in summary or summary.count("|") > 256:
        return []
    try:
        from markdown_it import MarkdownIt
        from markdown_it.rules_block.table import escapedSplit

        parser = MarkdownIt("commonmark", {"html": False}).enable("table")
        lines = summary.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        tables = []
        for token in parser.parse(summary):
            if token.type != "table_open" or token.level != 0 or not token.map:
                continue
            start, end = token.map
            # Leave complex, incomplete or ragged tables as original prose.
            # GFM can otherwise silently discard surplus cells in a row.
            if end - start < 3 or end - start > 42:
                continue
            rows = []
            for line in lines[start:end]:
                cells = escapedSplit(line.strip())
                if cells and not cells[0]:
                    cells.pop(0)
                if cells and not cells[-1]:
                    cells.pop()
                if not 1 <= len(cells) <= 12 or (rows and len(cells) != len(rows[0])):
                    break
                rows.append([_cell_text(parser, cell.strip()) for cell in cells])
            else:
                tables.append({"start": start, "end": end, "rows": [rows[0], *rows[2:]]})
        return tables
    except (ImportError, ValueError, IndexError, RecursionError):
        # Formatting must never prevent reading the execution record.
        return []
