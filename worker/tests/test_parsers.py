import json
from pathlib import Path

import pandas as pd
import pytest
from ontology_shared.models import FileFormat

from app.errors import FileContentError
from app.parsers.csv_parser import CsvParser
from app.parsers.json_parser import JsonParser
from app.parsers.parquet_parser import ParquetParser
from app.parsers.registry import parser_for
from app.parsers.sql_parser import SqlParser
from tests.conftest import records


def write(directory: Path, name: str, text: str, encoding: str = "utf-8") -> str:
    path = directory / name
    path.write_text(text, encoding=encoding)
    return str(path)


class TestCsvParser:
    def test_reads_columns_and_rows(self, tmp_path: Path) -> None:
        path = write(tmp_path, "people.csv", "id,name\n1,alice\n2,bob\n")

        table = CsvParser().parse([path]).tables[0]

        assert table.name == "people"
        assert [column.name for column in table.columns] == ["id", "name"]
        assert records(table) == [{"id": 1, "name": "alice"}, {"id": 2, "name": "bob"}]

    def test_strips_the_excel_byte_order_mark(self, tmp_path: Path) -> None:
        path = write(tmp_path, "bom.csv", "id,name\n1,alice\n", encoding="utf-8-sig")

        table = CsvParser().parse([path]).tables[0]

        assert table.columns[0].name == "id"

    def test_honours_a_semicolon_delimiter(self, tmp_path: Path) -> None:
        path = write(tmp_path, "euro.csv", "id;name\n1;alice\n")

        table = CsvParser(delimiter=";").parse([path]).tables[0]

        assert [column.name for column in table.columns] == ["id", "name"]

    def test_turns_missing_values_into_none(self, tmp_path: Path) -> None:
        path = write(tmp_path, "gaps.csv", "id,name\n1,\n2,bob\n")

        table = CsvParser().parse([path]).tables[0]

        assert records(table)[0]["name"] is None

    def test_rejects_a_file_that_starts_with_data(self, tmp_path: Path) -> None:
        """Without this the first record is promoted to column names and its
        values are lost, with nothing to signal it."""
        path = write(tmp_path, "nohead.csv", "1,2\n3,4\n")

        with pytest.raises(FileContentError, match="header"):
            CsvParser().parse([path])

    def test_rejects_a_column_with_no_name(self, tmp_path: Path) -> None:
        path = write(tmp_path, "blank.csv", "id,,city\n1,2,3\n")

        with pytest.raises(FileContentError, match="no name"):
            CsvParser().parse([path])

    @pytest.mark.parametrize("instead", [";", "\t", "|"])
    def test_rejects_one_column_that_holds_another_delimiter(
        self, tmp_path: Path, instead: str
    ) -> None:
        """Read with the wrong delimiter every row becomes one long string and
        the file's structure is gone with nothing to signal it."""
        path = write(tmp_path, "other.csv", f"id{instead}name\n1{instead}alice\n")

        with pytest.raises(FileContentError, match="written with"):
            CsvParser().parse([path])

    def test_accepts_a_file_that_really_does_hold_one_column(
        self, tmp_path: Path
    ) -> None:
        """A list of codes is an ordinary thing to upload. Refusing every
        one-column file to catch the wrong delimiter would cost more than it
        saves."""
        path = write(tmp_path, "codes.csv", "sku\nA-1\nA-2\n")

        table = CsvParser().parse([path]).tables[0]

        assert [column.name for column in table.columns] == ["sku"]
        assert records(table) == [{"sku": "A-1"}, {"sku": "A-2"}]

    def test_accepts_the_other_delimiter_once_it_is_declared(
        self, tmp_path: Path
    ) -> None:
        path = write(tmp_path, "semi.csv", "id;name\n1;alice\n")

        table = CsvParser(delimiter=";").parse([path]).tables[0]

        assert [column.name for column in table.columns] == ["id", "name"]

    def test_rejects_a_comma_file_read_as_semicolons(self, tmp_path: Path) -> None:
        """The check is against whichever delimiter was asked for, not against
        the comma."""
        path = write(tmp_path, "comma.csv", "id,name\n1,alice\n")

        with pytest.raises(FileContentError, match="written with"):
            CsvParser(delimiter=";").parse([path])

    def test_rejects_repeated_column_names(self, tmp_path: Path) -> None:
        """pandas would silently rename the second to ``id.1``."""
        path = write(tmp_path, "dup.csv", "id,id\n1,2\n")

        with pytest.raises(FileContentError, match="repeats"):
            CsvParser().parse([path])

    def test_rejects_a_row_with_more_fields_than_the_header(self, tmp_path: Path) -> None:
        """pandas otherwise drops the surplus and only warns."""
        path = write(tmp_path, "ragged.csv", "a,b\n1,2,3\n")

        with pytest.raises(FileContentError, match="column count"):
            CsvParser().parse([path])

    def test_accepts_numeric_column_names_alongside_text(self, tmp_path: Path) -> None:
        """A header naming year columns is ordinary; only an all-numeric
        header means the row is data."""
        path = write(tmp_path, "years.csv", "region,2023,2024\nHanoi,10,20\n")

        table = CsvParser().parse([path]).tables[0]

        assert [column.name for column in table.columns] == ["region", "2023", "2024"]

    def test_accepts_a_row_missing_trailing_fields(self, tmp_path: Path) -> None:
        """A short row reads as missing values, which is the usual meaning."""
        path = write(tmp_path, "short.csv", "a,b,c\n1,2\n")

        table = CsvParser().parse([path]).tables[0]

        assert records(table) == [{"a": 1, "b": 2, "c": None}]

    def test_reads_every_file_into_its_own_table(self, tmp_path: Path) -> None:
        first = write(tmp_path, "customers.csv", "id\n1\n")
        second = write(tmp_path, "orders.csv", "id\n9\n")

        tables = CsvParser().parse([first, second]).tables

        assert [table.name for table in tables] == ["customers", "orders"]


class TestCsvValueTypes:
    """A CSV says nothing about types, so reading it has to decide.

    Letting pandas decide while reading was lossy in ways nothing afterwards
    could detect. A column is now read as numbers only when every value in it
    prints back the way the file wrote it.
    """

    def test_keeps_codes_whose_leading_zeros_carry_meaning(self, tmp_path: Path) -> None:
        """``007`` as the number 7 no longer matches another table's ``007``,
        which is the match a later stage exists to make."""
        path = write(tmp_path, "codes.csv", "code,zip\n007,00123\n042,00456\n")

        table = CsvParser().parse([path]).tables[0]

        assert records(table) == [
            {"code": "007", "zip": "00123"},
            {"code": "042", "zip": "00456"},
        ]

    def test_keeps_words_pandas_counts_as_missing(self, tmp_path: Path) -> None:
        """``NA``, ``NULL``, ``N/A`` and ``nan`` are pandas' default missing
        tokens and are also ordinary words. A whole column of them was read as
        empty."""
        path = write(tmp_path, "words.csv", "note\nNA\nNULL\nN/A\nnan\n")

        table = CsvParser().parse([path]).tables[0]

        assert records(table) == [
            {"note": "NA"},
            {"note": "NULL"},
            {"note": "N/A"},
            {"note": "nan"},
        ]

    def test_one_gap_does_not_turn_a_column_of_integers_into_floats(
        self, tmp_path: Path
    ) -> None:
        path = write(tmp_path, "gaps.csv", "id,count\n1,10\n2,\n3,30\n")

        table = CsvParser().parse([path]).tables[0]

        assert str(table.frame["count"].dtype) == "Int64"
        assert records(table) == [
            {"id": 1, "count": 10},
            {"id": 2, "count": None},
            {"id": 3, "count": 30},
        ]

    def test_still_reads_an_ordinary_column_of_counts_as_numbers(self, tmp_path: Path) -> None:
        path = write(tmp_path, "counts.csv", "id,total\n1,10\n2,20\n")

        table = CsvParser().parse([path]).tables[0]

        assert [column.inferred_type for column in table.columns] == ["Int64", "Int64"]

    def test_a_space_after_the_delimiter_is_formatting_not_data(self, tmp_path: Path) -> None:
        """Surrounding spaces may disappear where a leading zero may not: one
        is how the file was laid out, the other is part of the value."""
        path = write(tmp_path, "spaced.csv", "id,total\n1, 10\n2, 20\n")

        table = CsvParser().parse([path]).tables[0]

        assert records(table) == [{"id": 1, "total": 10}, {"id": 2, "total": 20}]

    def test_a_decimal_with_a_trailing_zero_stays_as_written(self, tmp_path: Path) -> None:
        """The cost of the rule, recorded on purpose. ``10.50`` prints back as
        ``10.5``, so the column keeps its text and loses its number type."""
        path = write(tmp_path, "prices.csv", "price,ratio\n10.50,0.5\n3.00,1.25\n")

        table = CsvParser().parse([path]).tables[0]

        assert records(table) == [
            {"price": "10.50", "ratio": 0.5},
            {"price": "3.00", "ratio": 1.25},
        ]

    @pytest.mark.parametrize(
        "written,expected",
        [
            # Python reads these as numbers; none of them prints back the same.
            ("1_0", "1_0"),
            ("+5", "+5"),
            ("1e3", "1e3"),
            # A number too long for a nullable Int64 column.
            ("123456789012345678901234567890", "123456789012345678901234567890"),
            # Words, in a file with no way to write either quantity.
            ("inf", "inf"),
        ],
    )
    def test_keeps_a_value_python_would_read_as_a_different_number(
        self, tmp_path: Path, written: str, expected: str
    ) -> None:
        path = write(tmp_path, "odd.csv", f"value\n{written}\n")

        assert records(CsvParser().parse([path]).tables[0]) == [{"value": expected}]

    def test_a_column_of_nothing_but_gaps_is_left_alone(self, tmp_path: Path) -> None:
        path = write(tmp_path, "empty.csv", "id,spare\n1,\n2,\n")

        table = CsvParser().parse([path]).tables[0]

        assert records(table) == [{"id": 1, "spare": None}, {"id": 2, "spare": None}]

    def test_a_field_of_only_spaces_is_a_gap(self, tmp_path: Path) -> None:
        """A CSV cannot say "empty string" rather than "nothing here", and
        keeping it as text would make every blank key join every other."""
        path = write(tmp_path, "blankish.csv", "id,note\n1,   \n2,x\n")

        table = CsvParser().parse([path]).tables[0]

        assert records(table)[0]["note"] is None

    def test_one_bad_value_keeps_the_whole_column_as_text(self, tmp_path: Path) -> None:
        """A column is numbers or it is text. Half-converted would be worse
        than either."""
        path = write(tmp_path, "mixed.csv", "id\n1\n2\n007\n")

        assert records(CsvParser().parse([path]).tables[0]) == [
            {"id": "1"},
            {"id": "2"},
            {"id": "007"},
        ]


class TestJsonParser:
    def test_reads_an_array_root(self, tmp_path: Path) -> None:
        path = write(tmp_path, "people.json", json.dumps([{"id": 1, "name": "alice"}]))

        table = JsonParser().parse([path]).tables[0]

        assert table.name == "people"
        assert records(table) == [{"id": 1, "name": "alice"}]

    def test_splits_an_object_root_into_one_table_per_array(self, tmp_path: Path) -> None:
        document = {"customers": [{"id": 1}], "orders": [{"id": 9}]}
        path = write(tmp_path, "export.json", json.dumps(document))

        tables = JsonParser().parse([path]).tables

        assert {table.name for table in tables} == {"customers", "orders"}

    def test_treats_an_object_without_arrays_as_a_single_row(self, tmp_path: Path) -> None:
        path = write(tmp_path, "config.json", json.dumps({"id": 1, "name": "alice"}))

        table = JsonParser().parse([path]).tables[0]

        assert table.name == "config"
        assert records(table) == [{"id": 1, "name": "alice"}]

    def test_flattens_nested_objects_into_dotted_columns(self, tmp_path: Path) -> None:
        document = [{"id": 1, "address": {"city": "Hanoi", "geo": {"lat": 21.0}}}]
        path = write(tmp_path, "nested.json", json.dumps(document))

        table = JsonParser().parse([path]).tables[0]

        assert records(table)[0] == {"id": 1, "address.city": "Hanoi", "address.geo.lat": 21.0}

    def test_unions_columns_across_records_with_different_keys(self, tmp_path: Path) -> None:
        path = write(tmp_path, "sparse.json", json.dumps([{"a": 1}, {"b": 2}]))

        table = JsonParser().parse([path]).tables[0]

        assert [column.name for column in table.columns] == ["a", "b"]

    @pytest.mark.parametrize(
        "value,expected",
        [(True, "boolean"), (1, "integer"), (1.5, "float"), (["x"], "array"), ("x", "string")],
    )
    def test_infers_column_types(self, tmp_path: Path, value: object, expected: str) -> None:
        path = write(tmp_path, "typed.json", json.dumps([{"field": value}]))

        table = JsonParser().parse([path]).tables[0]

        assert table.columns[0].inferred_type == expected

    def test_rejects_a_scalar_root(self, tmp_path: Path) -> None:
        path = write(tmp_path, "scalar.json", json.dumps(42))

        with pytest.raises(FileContentError, match="object or an array"):
            JsonParser().parse([path])


class TestParquetParser:
    def test_reads_columns_and_rows(self, tmp_path: Path) -> None:
        path = tmp_path / "events.parquet"
        pd.DataFrame({"id": [1, 2], "name": ["alice", "bob"]}).to_parquet(path)

        table = ParquetParser().parse([str(path)]).tables[0]

        assert table.name == "events"
        assert [column.name for column in table.columns] == ["id", "name"]
        assert records(table) == [{"id": 1, "name": "alice"}, {"id": 2, "name": "bob"}]


class TestSqlParser:
    def test_reads_columns_from_create_table(self, tmp_path: Path) -> None:
        path = write(
            tmp_path,
            "dump.sql",
            "CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT);",
        )

        table = SqlParser().parse([path]).tables[0]

        assert table.name == "customers"
        assert [column.name for column in table.columns] == ["id", "name"]

    def test_reads_rows_from_insert(self, tmp_path: Path) -> None:
        path = write(
            tmp_path,
            "dump.sql",
            "CREATE TABLE customers (id INTEGER, name TEXT);\n"
            "INSERT INTO customers (id, name) VALUES (1, 'alice'), (2, 'bob');",
        )

        table = SqlParser().parse([path]).tables[0]

        assert records(table) == [{"id": 1, "name": "alice"}, {"id": 2, "name": "bob"}]

    def test_falls_back_to_declared_columns_when_insert_omits_them(self, tmp_path: Path) -> None:
        path = write(
            tmp_path,
            "dump.sql",
            "CREATE TABLE customers (id INTEGER, name TEXT);\n"
            "INSERT INTO customers VALUES (1, 'alice');\n"
            "INSERT INTO customers VALUES (2, 'bob');",
        )

        table = SqlParser().parse([path]).tables[0]

        assert records(table) == [{"id": 1, "name": "alice"}, {"id": 2, "name": "bob"}]

    def test_records_a_foreign_key_as_a_relationship(self, tmp_path: Path) -> None:
        path = write(
            tmp_path,
            "dump.sql",
            "CREATE TABLE customers (id INTEGER PRIMARY KEY);\n"
            "CREATE TABLE orders (id INTEGER, customer_id INTEGER, "
            "FOREIGN KEY (customer_id) REFERENCES customers(id));",
        )

        tables = {table.name: table for table in SqlParser().parse([path]).tables}

        link = tables["orders"].relationships[0]
        assert link.to_table == "customers"
        assert link.type == "FOREIGN_KEY"
        assert (link.from_column, link.to_column) == ("customer_id", "id")
        # The column names the table it points at, so the plain phrasing fits.
        assert (link.name, link.inverse_name) == ("belongs to", "has many")

    def test_names_a_link_after_the_role_its_column_gives_it(self, tmp_path: Path) -> None:
        """``manager_id`` pointing at ``employees`` is not just "belongs to"."""
        path = write(
            tmp_path,
            "dump.sql",
            "CREATE TABLE employees (id INTEGER PRIMARY KEY, "
            "manager_id INTEGER REFERENCES employees(id));",
        )

        table = SqlParser().parse([path]).tables[0]

        assert table.relationships[0].name == "belongs to manager"
        assert table.relationships[0].inverse_name == "has many manager"

    def test_a_column_that_names_no_role_gets_the_plain_phrasing(self, tmp_path: Path) -> None:
        """``sku`` is a key, not a role, and ``paid`` only happens to end in id."""
        path = write(
            tmp_path,
            "dump.sql",
            "CREATE TABLE products (sku TEXT PRIMARY KEY);\n"
            "CREATE TABLE invoices (id INTEGER PRIMARY KEY, paid INTEGER);\n"
            "CREATE TABLE orders (sku TEXT REFERENCES products(sku), "
            "paid INTEGER REFERENCES invoices(paid));",
        )

        tables = {table.name: table for table in SqlParser().parse([path]).tables}

        assert [link.name for link in tables["orders"].relationships] == [
            "belongs to",
            "belongs to",
        ]

    def test_records_a_foreign_key_declared_on_the_column(self, tmp_path: Path) -> None:
        path = write(
            tmp_path,
            "dump.sql",
            "CREATE TABLE customers (id INTEGER PRIMARY KEY);\n"
            "CREATE TABLE orders (id INTEGER, customer_id INTEGER REFERENCES customers(id));",
        )

        tables = {table.name: table for table in SqlParser().parse([path]).tables}

        link = tables["orders"].relationships[0]
        assert (link.to_table, link.from_column, link.to_column) == ("customers", "customer_id", "id")

    def test_records_a_foreign_key_added_by_alter_table(self, tmp_path: Path) -> None:
        """The form pg_dump writes: tables first, constraints afterwards."""
        path = write(
            tmp_path,
            "dump.sql",
            "CREATE TABLE customers (id INTEGER PRIMARY KEY);\n"
            "CREATE TABLE orders (id INTEGER, customer_id INTEGER);\n"
            "ALTER TABLE ONLY orders ADD CONSTRAINT fk_customer "
            "FOREIGN KEY (customer_id) REFERENCES customers(id);",
        )

        tables = {table.name: table for table in SqlParser().parse([path]).tables}

        link = tables["orders"].relationships[0]
        assert (link.to_table, link.from_column, link.to_column) == ("customers", "customer_id", "id")

    def test_a_composite_foreign_key_stays_one_relationship(self, tmp_path: Path) -> None:
        path = write(
            tmp_path,
            "dump.sql",
            "CREATE TABLE parts (plant INTEGER, part INTEGER, PRIMARY KEY (plant, part));\n"
            "CREATE TABLE builds (plant INTEGER, part INTEGER, "
            "FOREIGN KEY (plant, part) REFERENCES parts(plant, part));",
        )

        tables = {table.name: table for table in SqlParser().parse([path]).tables}

        assert len(tables["builds"].relationships) == 1
        link = tables["builds"].relationships[0]
        assert (link.from_column, link.to_column) == ("plant,part", "plant,part")

    def test_an_alter_that_is_not_a_constraint_is_ignored(self, tmp_path: Path) -> None:
        """ALTER is read for foreign keys only; nothing in it is executed."""
        path = write(
            tmp_path,
            "dump.sql",
            "CREATE TABLE customers (id INTEGER PRIMARY KEY);\n"
            "ALTER TABLE customers OWNER TO postgres;",
        )

        tables = {table.name: table for table in SqlParser().parse([path]).tables}

        assert tables["customers"].relationships == []

    def test_keeps_a_table_that_has_no_rows(self, tmp_path: Path) -> None:
        path = write(tmp_path, "dump.sql", "CREATE TABLE empty_table (id INTEGER, label TEXT);")

        table = SqlParser().parse([path]).tables[0]

        assert records(table) == []
        assert len(table.columns) == 2

    def test_ignores_destructive_statements(self, tmp_path: Path) -> None:
        path = write(
            tmp_path,
            "dump.sql",
            "DROP TABLE IF EXISTS customers;\n"
            "CREATE TABLE customers (id INTEGER);\n"
            "TRUNCATE customers;",
        )

        tables = SqlParser().parse([path]).tables

        assert [table.name for table in tables] == ["customers"]

    def test_reads_null_as_none(self, tmp_path: Path) -> None:
        path = write(
            tmp_path,
            "dump.sql",
            "CREATE TABLE customers (id INTEGER, name TEXT);\n"
            "INSERT INTO customers (id, name) VALUES (1, NULL);",
        )

        table = SqlParser().parse([path]).tables[0]

        assert records(table) == [{"id": 1, "name": None}]

    def test_skips_rows_for_a_table_that_was_never_declared(self, tmp_path: Path) -> None:
        path = write(tmp_path, "dump.sql", "INSERT INTO ghost (id) VALUES (1);")

        assert SqlParser().parse([path]).tables == []


class TestAFileThatIsNotWhatItClaims:
    """A file whose bytes cannot be what the extension says cannot become it
    by being read again. Each of these came out of the library it was raised
    in, which is not a failure this service classifies, so the job went round
    the retry path three times before being parked."""

    def test_json_that_is_not_json(self, tmp_path: Path) -> None:
        path = write(tmp_path, "broken.json", '{"rows": [1, 2,')

        with pytest.raises(FileContentError, match="not valid JSON"):
            JsonParser().parse([path])

    def test_a_parquet_file_that_is_really_a_csv(self, tmp_path: Path) -> None:
        path = tmp_path / "really.parquet"
        path.write_bytes(b"id,name\n1,alice\n")

        with pytest.raises(FileContentError, match="not a Parquet file"):
            ParquetParser().parse([str(path)])

    def test_an_empty_parquet_file(self, tmp_path: Path) -> None:
        path = tmp_path / "empty.parquet"
        path.write_bytes(b"")

        with pytest.raises(FileContentError, match="not a Parquet file"):
            ParquetParser().parse([str(path)])


class TestAFileInAnotherEncoding:
    """A file that is not UTF-8 cannot be decoded on any attempt.

    It used to raise ``UnicodeDecodeError`` straight out of the decoding call,
    which is not a failure this service classifies, so it went round the retry
    path three times before being parked. The bytes do not change in between.
    """

    #: An acute e as cp1252 writes it, which is not valid UTF-8.
    LATIN1 = b"\xe9"

    def write_bytes(self, tmp_path: Path, name: str, content: bytes) -> str:
        path = tmp_path / name
        path.write_bytes(content)
        return str(path)

    def test_a_csv_whose_rows_are_not_utf8(self, tmp_path: Path) -> None:
        path = self.write_bytes(tmp_path, "latin.csv", b"id,name\n1,caf" + self.LATIN1 + b"\n")

        with pytest.raises(FileContentError, match="not utf-8-sig text"):
            CsvParser().parse([path])

    def test_a_csv_whose_header_is_not_utf8(self, tmp_path: Path) -> None:
        """The header is read before the rows, so this fails in a different
        call than the one above."""
        path = self.write_bytes(tmp_path, "latin.csv", b"id,caf" + self.LATIN1 + b"\n1,alice\n")

        with pytest.raises(FileContentError, match="not utf-8-sig text"):
            CsvParser().parse([path])

    def test_a_json_file_that_is_not_utf8(self, tmp_path: Path) -> None:
        path = self.write_bytes(
            tmp_path, "latin.json", b'[{"name": "caf' + self.LATIN1 + b'"}]'
        )

        with pytest.raises(FileContentError, match="not utf-8 text"):
            JsonParser().parse([path])

    def test_a_dump_that_is_not_utf8(self, tmp_path: Path) -> None:
        path = self.write_bytes(
            tmp_path,
            "latin.sql",
            b"CREATE TABLE t (name text);\n-- caf" + self.LATIN1 + b"\n",
        )

        with pytest.raises(FileContentError, match="not utf-8 text"):
            SqlParser().parse([path])


class TestRegistry:
    @pytest.mark.parametrize(
        "file_format,expected",
        [
            (FileFormat.csv, CsvParser),
            (FileFormat.json, JsonParser),
            (FileFormat.sql, SqlParser),
            (FileFormat.parquet, ParquetParser),
        ],
    )
    def test_returns_the_parser_for_each_format(self, file_format: FileFormat, expected: type) -> None:
        assert isinstance(parser_for(file_format), expected)
