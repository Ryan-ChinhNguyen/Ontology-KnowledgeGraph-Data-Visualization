r"""Reads the rows ``pg_dump`` writes as ``COPY`` blocks.

By default ``pg_dump`` does not write rows as SQL. It writes

    COPY public.customers (id, name) FROM stdin;
    1\tAlice
    2\t\\N
    \\.

where the lines between the statement and ``\\.`` are tab-separated values in
PostgreSQL's text format — not SQL, and not something a SQL parser can be
handed. They have to be lifted out of the file first, which is what this
module does: it returns the dump with those blocks removed, ready to parse,
and the blocks themselves.

Only the text format is read. ``COPY`` can also carry CSV or binary data, and
can read from a file rather than stdin; those are reported rather than skipped,
because a dump quietly parsed into zero rows looks like an empty database.
"""

import re
import string
from dataclasses import dataclass

from app.errors import FileContentError

#: The statement that introduces a block of rows. The column list is optional
#: in ``COPY`` itself, though ``pg_dump`` always writes it. A quoted name may
#: hold spaces, so the table is read as quoted and unquoted parts rather than
#: as everything up to the next space.
COPY_HEADER = re.compile(
    r"^\s*COPY\s+(?P<table>(?:\"[^\"]*\"|[^\s(\";])+)\s*"
    r"(?:\(\s*(?P<columns>[^)]*?)\s*\))?\s+"
    r"FROM\s+(?P<source>[^\s;]+)\s*(?P<options>[^;]*);\s*$",
    re.IGNORECASE,
)

#: Any line that starts a ``COPY``, matched or not. One that does not match the
#: form above is refused rather than passed on to the SQL parser, which would
#: skip it as an unreadable statement and leave its rows out with no sign.
COPY_ANY = re.compile(r"^\s*COPY\s", re.IGNORECASE)

#: Ends a block of rows. No data line can be mistaken for it: a value that is
#: one backslash followed by a dot arrives escaped, as ``\\.``.
TERMINATOR = "\\."

#: What ``COPY`` writes where a value is null. Matched before escapes are
#: undone, since undoing them would turn it into the letter N.
NULL = "\\N"

SEPARATOR = "\t"

#: The escapes ``COPY`` writes in text format. Any other character after a
#: backslash stands for itself, which is how PostgreSQL reads one back.
ESCAPES = {
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
    "\\": "\\",
}

OCTAL_DIGITS = "01234567"
MAX_OCTAL = 3
MAX_HEX = 2

#: Lines a dump addresses to ``psql`` rather than to the server. PostgreSQL 18
#: brackets its dumps with ``\restrict``; older versions write ``\connect``.
#: None of them describe data, and none of them are SQL.
META_COMMAND_PREFIX = "\\"


@dataclass(frozen=True)
class CopyBlock:
    """One table's rows, as they were written in the dump."""

    table: str
    #: Empty when the statement listed no columns, in which case the table's
    #: declared order applies.
    columns: list[str]
    lines: list[str]


def split(text: str) -> tuple[str, list[CopyBlock]]:
    """Separate a dump into the SQL in it and the blocks of copied rows.

    The SQL comes back with each removed line blanked rather than deleted, so
    that a position in the result still corresponds to a position in the file —
    which is what makes a parse error point at the right line.
    """
    lines = _lines(text)
    kept: list[str] = []
    blocks: list[CopyBlock] = []

    index = 0
    while index < len(lines):
        line = lines[index]
        header = COPY_HEADER.match(line)
        if header is None:
            if COPY_ANY.match(line):
                raise FileContentError(
                    "This COPY is not in a form whose rows can be read, and reading "
                    f"the dump without them would lose data: {line.strip()}"
                )
            # A meta-command is for psql, not the server, and is not SQL.
            kept.append("" if line.lstrip().startswith(META_COMMAND_PREFIX) else line)
            index += 1
            continue

        _check_readable(header, line)
        header_at = index
        rows, index = _collect(lines, index + 1, header.group("table"))
        blocks.append(
            CopyBlock(
                table=_unqualified(header.group("table")),
                columns=_column_list(header.group("columns")),
                lines=rows,
            )
        )
        kept.extend([""] * (index - header_at))

    return "\n".join(kept), blocks


def _lines(text: str) -> list[str]:
    r"""The dump's lines, split only where a dump actually ends a line.

    ``str.splitlines`` would be wrong here. It also breaks on U+2028, U+2029,
    U+0085 and the ASCII separators, and ``COPY`` writes every one of those
    raw inside a value -- it escapes only tab, newline, carriage return and
    backslash. A value containing one would be cut in two, which turns into a
    rejected dump in a table of several columns and, worse, into two rows in a
    table of one.

    A trailing carriage return is dropped so a dump saved with Windows line
    endings reads the same. A carriage return inside a value cannot be
    confused with one: ``COPY`` writes it as ``\r``.
    """
    return [line[:-1] if line.endswith("\r") else line for line in text.split("\n")]


def _check_readable(header: re.Match[str], line: str) -> None:
    source = header.group("source").lower()
    options = (header.group("options") or "").strip()

    if source != "stdin":
        raise FileContentError(
            f"This dump copies rows from '{header.group('source')}' rather than from the "
            "dump itself, so the rows are not in the file: " + line.strip()
        )
    if options:
        raise FileContentError(
            "Only COPY in PostgreSQL's default text format is read, and this one "
            f"sets options: {line.strip()}"
        )


def _collect(lines: list[str], start: int, table: str) -> tuple[list[str], int]:
    """The data lines from ``start`` up to the terminator, and where to resume."""
    rows: list[str] = []
    index = start
    while index < len(lines):
        if lines[index] == TERMINATOR:
            return rows, index + 1
        rows.append(lines[index])
        index += 1

    raise FileContentError(
        f"The rows copied into '{table}' are not closed by a '{TERMINATOR}' line, "
        "so the dump is cut short"
    )


def _unqualified(table: str) -> str:
    """``public.customers`` is the table ``customers``.

    The schema is dropped because nothing downstream has a place for it, and
    because the ``CREATE TABLE`` these rows belong to is read the same way.
    """
    return table.rpartition(".")[2].strip('"')


def _column_list(listed: str | None) -> list[str]:
    if not listed:
        return []
    return [name.strip().strip('"') for name in listed.split(",") if name.strip()]


def fields(line: str) -> list[str | None]:
    """One data line's values, with escapes undone and nulls as ``None``."""
    return [None if raw == NULL else unescape(raw) for raw in line.split(SEPARATOR)]


def unescape(field: str) -> str:
    r"""Undo the escapes ``COPY`` writes in text format.

    An empty field is an empty string, not a null — ``COPY`` writes null as
    ``\\N`` precisely so the two stay distinguishable, which is the difference
    a CSV cannot express.
    """
    if "\\" not in field:
        return field

    out: list[str] = []
    index = 0
    while index < len(field):
        if field[index] != "\\":
            out.append(field[index])
            index += 1
            continue

        index += 1
        if index >= len(field):
            # A trailing backslash is not an escape; keep it as written.
            out.append("\\")
            break

        marker = field[index]
        if marker in ESCAPES:
            out.append(ESCAPES[marker])
            index += 1
        elif marker == "x":
            index = _append_digits(out, field, index + 1, string.hexdigits, MAX_HEX, 16, "x")
        elif marker in OCTAL_DIGITS:
            index = _append_digits(out, field, index, OCTAL_DIGITS, MAX_OCTAL, 8, "")
        else:
            out.append(marker)
            index += 1

    return "".join(out)


def _append_digits(
    out: list[str], field: str, start: int, allowed: str, limit: int, base: int, fallback: str
) -> int:
    r"""Read a numeric escape's digits and append the character they name.

    ``\\x`` with no hex digit after it is not an escape at all, so the marker
    is kept as written rather than turned into a character.
    """
    end = start
    while end < len(field) and end - start < limit and field[end] in allowed:
        end += 1

    if end == start:
        out.append(fallback)
        return start

    out.append(chr(int(field[start:end], base)))
    return end
