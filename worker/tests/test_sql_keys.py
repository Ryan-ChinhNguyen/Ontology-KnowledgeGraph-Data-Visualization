"""Reading the keys a dump declares, and what they settle.

The parser skimmed past `PRIMARY KEY` and `UNIQUE` and threw them away, so
every link was named `has many` whether or not that was true, and nothing
downstream had a basis for a cardinality other than guessing.
"""

from pathlib import Path

import pytest

from app.parsers.base import MANY_TO_ONE, ONE_TO_ONE
from app.parsers.sql_parser import SqlParser


def parse(tmp_path: Path, sql: str):
    path = tmp_path / "dump.sql"
    path.write_text(sql, encoding="utf-8")
    return SqlParser().parse([str(path)])


def table(tmp_path: Path, sql: str, name: str = "t"):
    return next(t for t in parse(tmp_path, sql).tables if t.name == name)


def flags(parsed) -> dict[str, tuple[bool, bool]]:
    return {c.name: (c.is_primary_key, c.is_unique) for c in parsed.columns}


class TestEveryShapeADumpUses:
    """Five forms, all of which a dump can use, and one of which is the only
    form `pg_dump` actually writes."""

    def test_inline_on_the_column(self, tmp_path: Path) -> None:
        parsed = table(
            tmp_path, "CREATE TABLE t (id integer PRIMARY KEY, email text UNIQUE, note text);"
        )

        assert flags(parsed) == {
            "id": (True, True),
            "email": (False, True),
            "note": (False, False),
        }

    def test_listed_on_the_table(self, tmp_path: Path) -> None:
        parsed = table(
            tmp_path,
            "CREATE TABLE t (id integer, email text, PRIMARY KEY (id), UNIQUE (email));",
        )

        assert flags(parsed) == {"id": (True, True), "email": (False, True)}

    def test_wrapped_in_a_named_constraint(self, tmp_path: Path) -> None:
        parsed = table(
            tmp_path,
            "CREATE TABLE t (id integer, email text, "
            "CONSTRAINT t_pkey PRIMARY KEY (id), CONSTRAINT t_email_key UNIQUE (email));",
        )

        assert flags(parsed) == {"id": (True, True), "email": (False, True)}

    def test_added_by_alter_which_is_what_pg_dump_writes(self, tmp_path: Path) -> None:
        """`pg_dump` creates the tables first and adds their keys afterwards,
        so this is the form that decides whether a real dump works."""
        parsed = table(
            tmp_path,
            "CREATE TABLE t (id integer, email text);\n"
            "ALTER TABLE ONLY public.t ADD CONSTRAINT t_pkey PRIMARY KEY (id);\n"
            "ALTER TABLE ONLY public.t ADD CONSTRAINT t_email_key UNIQUE (email);\n",
        )

        assert flags(parsed) == {"id": (True, True), "email": (False, True)}

    def test_a_table_that_declares_nothing(self, tmp_path: Path) -> None:
        parsed = table(tmp_path, "CREATE TABLE t (id integer, name text);")

        assert flags(parsed) == {"id": (False, False), "name": (False, False)}

    def test_not_null_is_not_a_key(self, tmp_path: Path) -> None:
        parsed = table(tmp_path, "CREATE TABLE t (id integer NOT NULL);")

        assert flags(parsed) == {"id": (False, False)}


class TestACompositeKey:
    def test_each_column_takes_part_in_the_identity(self, tmp_path: Path) -> None:
        parsed = table(tmp_path, "CREATE TABLE t (a integer, b integer, PRIMARY KEY (a, b));")

        assert [c.name for c in parsed.columns if c.is_primary_key] == ["a", "b"]

    def test_but_neither_column_is_unique_on_its_own(self, tmp_path: Path) -> None:
        """`UNIQUE (a, b)` constrains the pair. Either column may repeat, so
        marking both unique would claim more than the dump says."""
        parsed = table(tmp_path, "CREATE TABLE t (a integer, b integer, UNIQUE (a, b));")

        assert [c.name for c in parsed.columns if c.is_unique] == []


class TestWhatTheKeysSettle:
    SOURCE = "CREATE TABLE people (id integer PRIMARY KEY);\n"

    def link(self, tmp_path: Path, sql: str):
        parsed = parse(tmp_path, self.SOURCE + sql)
        return next(link for t in parsed.tables for link in t.relationships)

    def test_a_key_on_a_unique_column_is_one_to_one(self, tmp_path: Path) -> None:
        """A profile's own primary key is the foreign key, so at most one
        profile can point at any person."""
        link = self.link(
            tmp_path,
            "CREATE TABLE profiles (person_id integer PRIMARY KEY REFERENCES people (id));",
        )

        assert link.cardinality == ONE_TO_ONE
        assert (link.name, link.inverse_name) == ("belongs to person", "has one person")

    def test_a_key_on_a_repeatable_column_is_many_to_one(self, tmp_path: Path) -> None:
        link = self.link(
            tmp_path,
            "CREATE TABLE orders (id integer PRIMARY KEY, "
            "person_id integer REFERENCES people (id));",
        )

        assert link.cardinality == MANY_TO_ONE
        assert (link.name, link.inverse_name) == ("belongs to person", "has many person")

    def test_a_table_with_no_keys_settles_nothing(self, tmp_path: Path) -> None:
        """Empty is a real answer. A table that declares no key says nothing
        about how many of its rows can share a value, and the point of reading
        the keys was to stop guessing there."""
        link = self.link(
            tmp_path, "CREATE TABLE orders (person_id integer REFERENCES people (id));"
        )

        assert link.cardinality == ""

    def test_a_composite_key_matching_the_whole_unique_set_is_one_to_one(
        self, tmp_path: Path
    ) -> None:
        link = self.link(
            tmp_path,
            "CREATE TABLE pairs (a integer, b integer, UNIQUE (a, b), "
            "FOREIGN KEY (a, b) REFERENCES people (id, id));",
        )

        assert link.cardinality == ONE_TO_ONE

    def test_a_composite_key_that_is_only_part_of_a_unique_set_is_not(
        self, tmp_path: Path
    ) -> None:
        """`UNIQUE (a, b, c)` does not make the pair `(a, b)` unique."""
        link = self.link(
            tmp_path,
            "CREATE TABLE pairs (a integer, b integer, c integer, UNIQUE (a, b, c), "
            "FOREIGN KEY (a, b) REFERENCES people (id, id));",
        )

        assert link.cardinality == MANY_TO_ONE


class TestOtherFormatsSayNothing:
    @pytest.mark.parametrize("filename,content", [("t.json", '[{"id": 1, "name": "a"}]')])
    def test_a_format_without_declared_keys_leaves_the_flags_false(
        self, tmp_path: Path, filename: str, content: str
    ) -> None:
        """False means "not stated", not "not a key". Inferring a key from the
        values is a different job from reading one that was declared."""
        from app.parsers.json_parser import JsonParser

        path = tmp_path / filename
        path.write_text(content, encoding="utf-8")

        parsed = JsonParser().parse([str(path)]).tables[0]

        assert all(not c.is_primary_key and not c.is_unique for c in parsed.columns)
