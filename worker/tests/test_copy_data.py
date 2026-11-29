r"""Reading the rows an ordinary ``pg_dump`` writes.

``pg_dump`` writes rows as ``COPY`` plus tab-separated lines unless it is asked
for ``--inserts``. Only the second was read, so a real dump parsed into seven
tables and no rows at all -- and reported that as a success.
"""

from pathlib import Path

import pytest

from app.errors import FileContentError
from app.parsers import copy_data
from app.parsers.sql_parser import SqlParser
from tests.conftest import records

SCHEMA = (
    "CREATE TABLE public.customers (\n"
    "    id integer NOT NULL,\n"
    "    name text,\n"
    "    balance numeric(10,2),\n"
    "    active boolean\n"
    ");\n"
)


def dump(directory: Path, body: str, schema: str = SCHEMA) -> str:
    path = directory / "dump.sql"
    path.write_text(schema + body, encoding="utf-8")
    return str(path)


def block(rows: list[str], columns: str = "id, name, balance, active") -> str:
    return (
        f"COPY public.customers ({columns}) FROM stdin;\n" + "".join(f"{row}\n" for row in rows)
        + "\\.\n"
    )


class TestReadingCopiedRows:
    def test_reads_the_rows_a_default_dump_writes(self, tmp_path: Path) -> None:
        path = dump(tmp_path, block(["1\tAlice\t10.50\tt", "2\tBob\t0.00\tf"]))

        table = SqlParser().parse([path]).tables[0]

        assert records(table) == [
            {"id": 1, "name": "Alice", "balance": 10.50, "active": True},
            {"id": 2, "name": "Bob", "balance": 0.00, "active": False},
        ]

    def test_reads_a_null_as_missing_and_not_as_text(self, tmp_path: Path) -> None:
        r"""``\N`` is how ``COPY`` writes a null, and an empty field is an
        empty string -- the distinction a CSV cannot express."""
        path = dump(tmp_path, block(["1\t\\N\t\\N\t\\N", "2\t\t0\tt"]))

        assert records(SqlParser().parse([path]).tables[0]) == [
            {"id": 1, "name": None, "balance": None, "active": None},
            {"id": 2, "name": "", "balance": 0.0, "active": True},
        ]

    def test_a_declared_text_column_keeps_its_leading_zeros(self, tmp_path: Path) -> None:
        """The dump says what the column is, so nothing has to be guessed from
        the value's shape. This is the loss a CSV cannot avoid."""
        path = dump(
            tmp_path,
            block(["007\t42", "042\t7"], columns="code, counted"),
            schema="CREATE TABLE public.customers (code text, counted integer);\n",
        )

        assert records(SqlParser().parse([path]).tables[0]) == [
            {"code": "007", "counted": 42},
            {"code": "042", "counted": 7},
        ]

    def test_reads_rows_for_a_table_declared_in_another_file(self, tmp_path: Path) -> None:
        schema = tmp_path / "schema.sql"
        schema.write_text(SCHEMA, encoding="utf-8")
        rows = tmp_path / "rows.sql"
        rows.write_text(block(["1\tAlice\t1\tt"]), encoding="utf-8")

        parsed = SqlParser().parse([str(rows), str(schema)])

        assert len(parsed.tables[0].frame) == 1

    def test_a_dump_with_both_shapes_keeps_both_sets_of_rows(self, tmp_path: Path) -> None:
        path = dump(
            tmp_path,
            "INSERT INTO public.customers (id, name) VALUES (1, 'Alice');\n"
            + block(["2\tBob\t0\tf"]),
        )

        assert len(SqlParser().parse([path]).tables[0].frame) == 2

    def test_ignores_the_meta_commands_a_dump_is_wrapped_in(self, tmp_path: Path) -> None:
        """PostgreSQL 18 brackets its dumps with ``\\restrict``, which is an
        instruction to psql and not SQL."""
        path = dump(
            tmp_path,
            "\\restrict Gr62sIUVyMsF6rF5B6XwMrRkVtGzO88F3ICnIbNrL9a3VIrs\n"
            + block(["1\tAlice\t1\tt"])
            + "\\unrestrict Gr62sIUVyMsF6rF5B6XwMrRkVtGzO88F3ICnIbNrL9a3VIrs\n",
        )

        assert len(SqlParser().parse([path]).tables[0].frame) == 1

    def test_rows_outlive_the_statement_that_follows_them(self, tmp_path: Path) -> None:
        """The lines between the statement and its terminator are not SQL, so
        the SQL around them has to survive their removal."""
        path = dump(
            tmp_path,
            block(["1\tAlice\t1\tt"])
            + "ALTER TABLE ONLY public.orders\n"
            "    ADD CONSTRAINT fk FOREIGN KEY (customer_id) "
            "REFERENCES public.customers(id);\n",
            schema=SCHEMA + "CREATE TABLE public.orders (id integer, customer_id integer);\n",
        )

        parsed = SqlParser().parse([path])
        links = [link for table in parsed.tables for link in table.relationships]
        assert [(link.from_table, link.to_table) for link in links] == [("orders", "customers")]
        assert len(parsed.tables[0].frame) == 1


class TestWhereALineReallyEnds:
    r"""``COPY`` escapes tab, newline, carriage return and backslash, and
    nothing else. Every other character that Python's ``splitlines`` treats as
    a line break therefore arrives raw inside values."""

    @pytest.mark.parametrize(
        "character,name",
        [
            (" ", "line separator"),
            (" ", "paragraph separator"),
            ("\u0085", "next line"),
            ("\x1e", "record separator"),
        ],
    )
    def test_a_separator_inside_a_value_does_not_end_the_row(
        self, tmp_path: Path, character: str, name: str
    ) -> None:
        path = dump(tmp_path, block([f"1\tAl{character}ice\t1\tt"]))

        assert records(SqlParser().parse([path]).tables[0]) == [
            {"id": 1, "name": f"Al{character}ice", "balance": 1.0, "active": True}
        ]

    def test_a_separator_does_not_split_a_single_column_row(self, tmp_path: Path) -> None:
        """The quiet case: with one column there is no field count to catch
        it, so the row would simply have become two."""
        path = dump(
            tmp_path,
            block(["one two"], columns="note"),
            schema="CREATE TABLE public.customers (note text);\n",
        )

        assert records(SqlParser().parse([path]).tables[0]) == [{"note": "one two"}]

    def test_reads_a_dump_saved_with_windows_line_endings(self, tmp_path: Path) -> None:
        path = tmp_path / "dump.sql"
        path.write_bytes((SCHEMA + block(["1\tAlice\t1\tt"])).replace("\n", "\r\n").encode())

        assert records(SqlParser().parse([str(path)]).tables[0]) == [
            {"id": 1, "name": "Alice", "balance": 1.0, "active": True}
        ]


class TestWhatItRefusesToGuessAt:
    def test_refuses_a_copy_whose_rows_are_not_in_the_file(self, tmp_path: Path) -> None:
        path = dump(
            tmp_path,
            "COPY public.customers (id) FROM '/var/lib/rows.dat';\n",
        )

        with pytest.raises(FileContentError, match="not in the file"):
            SqlParser().parse([path])

    def test_refuses_a_format_it_does_not_read(self, tmp_path: Path) -> None:
        path = dump(
            tmp_path,
            "COPY public.customers (id) FROM stdin WITH (FORMAT csv);\n1\n\\.\n",
        )

        with pytest.raises(FileContentError, match="text format"):
            SqlParser().parse([path])

    def test_refuses_a_block_that_is_never_closed(self, tmp_path: Path) -> None:
        """A dump cut off mid-transfer would otherwise read as a short table."""
        path = dump(tmp_path, "COPY public.customers (id) FROM stdin;\n1\n2\n")

        with pytest.raises(FileContentError, match="cut short"):
            SqlParser().parse([path])

    def test_refuses_a_row_with_the_wrong_number_of_values(self, tmp_path: Path) -> None:
        path = dump(tmp_path, block(["1\tAlice\t1\tt", "2\tBob"]))

        with pytest.raises(FileContentError, match="Row 2"):
            SqlParser().parse([path])

    def test_refuses_a_copy_it_cannot_recognise(self, tmp_path: Path) -> None:
        """Passing it to the SQL parser would skip it as an unreadable
        statement, and its rows would be missing with nothing to say so."""
        path = dump(tmp_path, "COPY public.customers FROM;\n")

        with pytest.raises(FileContentError, match="not in a form"):
            SqlParser().parse([path])

    def test_reads_a_quoted_table_name_that_holds_a_space(self, tmp_path: Path) -> None:
        path = dump(
            tmp_path,
            'COPY public."my table" (id) FROM stdin;\n1\n\\.\n',
            schema='CREATE TABLE public."my table" (id integer);\n',
        )

        table = SqlParser().parse([path]).tables[0]
        assert table.name == "my table"
        assert records(table) == [{"id": 1}]

    def test_skips_rows_for_a_table_that_was_never_declared(self, tmp_path: Path) -> None:
        path = dump(
            tmp_path,
            "COPY public.unknown (id) FROM stdin;\n1\n\\.\n" + block(["1\tAlice\t1\tt"]),
        )

        parsed = SqlParser().parse([path])

        assert [table.name for table in parsed.tables] == ["customers"]


class TestUndoingTheEscapes:
    @pytest.mark.parametrize(
        "written,expected",
        [
            (r"plain", "plain"),
            ("tab\\there", "tab\there"),
            ("line\\nbreak", "line\nbreak"),
            ("back\\\\slash", "back\\slash"),
            ("carriage\\rreturn", "carriage\rreturn"),
            # A value of one backslash and a dot, which is why no data line can
            # be mistaken for the terminator.
            ("\\\\.", "\\."),
            (r"\101\102", "AB"),
            (r"\x41\x42", "AB"),
            # Not an escape: the character after the backslash stands for itself.
            (r"\q", "q"),
            (r"\x", "x"),
            ("ends\\", "ends\\"),
        ],
    )
    def test_reads_a_field_as_postgresql_wrote_it(self, written: str, expected: str) -> None:
        assert copy_data.unescape(written) == expected

    def test_a_tab_in_a_value_does_not_split_it(self) -> None:
        assert copy_data.fields("a\\tb\tc") == ["a\tb", "c"]
