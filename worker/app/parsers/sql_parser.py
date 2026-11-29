"""Reads a PostgreSQL dump.

The dump is parsed, never executed: statements are turned into an AST and read
for structure, so ``DROP``, ``TRUNCATE``, and shell escapes in an uploaded file
have no effect beyond being skipped.

Rows arrive in either of the two shapes ``pg_dump`` writes. Its default is a
``COPY`` statement per table followed by tab-separated lines, which is not SQL
and is lifted out of the file before the rest is parsed; ``--inserts`` writes
one ``INSERT`` per row instead. Reading only the second meant accepting an
ordinary dump and finding no rows in it.
"""

import logging
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd
import sqlglot
from sqlglot import expressions as exp

from app.errors import FileContentError
from app.parsers import copy_data
from app.parsers.base import (
    BaseParser,
    Column,
    NormalizedData,
    Relationship,
    Table,
    foreign_key_names,
)

log = logging.getLogger(__name__)

DIALECT = "postgres"

#: Declared types whose copied text reads as a number or a boolean. The dump
#: states the type, so a value can be read as what the table says it is rather
#: than guessed from its shape -- which is why ``007`` in a text column stays
#: ``007`` here, where a CSV would lose it.
INTEGER_TYPES = frozenset(
    {
        "smallint",
        "integer",
        "int",
        "int2",
        "int4",
        "int8",
        "bigint",
        "smallserial",
        "serial",
        "bigserial",
    }
)
FLOAT_TYPES = frozenset(
    {"numeric", "decimal", "real", "double precision", "float", "float4", "float8"}
)
BOOLEAN_TYPES = frozenset({"boolean", "bool"})

#: What ``COPY`` writes for true.
COPY_TRUE = "t"


def _base_type(declared: str) -> str:
    """The type name without its parameters: ``numeric(10,2)`` is a numeric.

    An array is deliberately not reduced to its element type. ``integer[]``
    holds ``{1,2}``, which is not a number, so reading it as one would fail on
    every row.
    """
    base = declared.split("(")[0].strip().lower()
    return "" if base.endswith("]") else base


def _as_number(value: str | None, as_type: Callable[[str], object]) -> object:
    """Read a value the dump says is numeric.

    A value that will not convert is kept as text rather than dropped: the
    column's declared type turning out to be wrong about one value is no reason
    to lose it.
    """
    if value is None:
        return None
    try:
        return as_type(value)
    except ValueError:
        return value

#: Statement types carrying no schema or row information. Skipping them also
#: means a destructive statement is never interpreted.
IGNORED_STATEMENTS = (exp.Drop, exp.Command, exp.Use, exp.Set)

UNKNOWN_TYPE = "unknown"

#: Joins the parts of a composite foreign key into a single column reference.
COLUMN_SEPARATOR = ","


@dataclass
class _ParseState:
    """Accumulates the dump's contents across statements and files.

    ``declared_columns`` caches each table's column names so that an
    ``INSERT`` without a column list does not rebuild them every time — dumps
    written with ``pg_dump --inserts`` emit one such statement per row.
    """

    tables: dict[str, Table] = field(default_factory=dict)
    foreign_keys: list[Relationship] = field(default_factory=list)
    declared_columns: dict[str, list[str]] = field(default_factory=dict)
    #: Rows per table, gathered as the INSERTs are read and turned into frames
    #: once every statement has been seen.
    rows: dict[str, list[dict]] = field(default_factory=lambda: defaultdict(list))


class SqlParser(BaseParser):
    def parse(self, file_paths: list[str]) -> NormalizedData:
        state = _ParseState()
        copied: list[copy_data.CopyBlock] = []

        for path in file_paths:
            sql, blocks = copy_data.split(Path(path).read_text(encoding="utf-8"))
            copied.extend(blocks)
            statements = sqlglot.parse(
                sql,
                dialect=DIALECT,
                error_level=sqlglot.ErrorLevel.WARN,
            )
            for statement in statements:
                self._apply(statement, state)

        # Read after every CREATE has been seen, so a block of rows whose
        # table is declared later -- or in another of the uploaded files --
        # still finds the columns to key its values by.
        for block in copied:
            self._read_copy(block, state)

        # Applied after every CREATE has been seen, so a foreign key declared
        # before its target table still resolves.
        for relationship in state.foreign_keys:
            table = state.tables.get(relationship.from_table)
            if table is not None:
                table.relationships.append(relationship)

        for name, table in state.tables.items():
            # An explicit column list keeps a table that was declared but never
            # populated from becoming a frame with no columns at all.
            table.frame = pd.DataFrame(
                state.rows.get(name, []), columns=[column.name for column in table.columns]
            )

        return NormalizedData(tables=list(state.tables.values()))

    def _apply(self, statement: exp.Expression | None, state: _ParseState) -> None:
        if statement is None or isinstance(statement, IGNORED_STATEMENTS):
            return

        if isinstance(statement, exp.Create) and isinstance(statement.this, exp.Schema):
            table = self._read_create(statement, state.foreign_keys)
            state.tables[table.name] = table
            state.declared_columns[table.name] = [column.name for column in table.columns]
            return

        if isinstance(statement, exp.Alter):
            self._read_alter(statement, state.foreign_keys)
            return

        if isinstance(statement, exp.Insert):
            self._read_insert(statement, state)

    def _read_alter(self, statement: exp.Alter, foreign_keys: list[Relationship]) -> None:
        """Take the foreign keys out of ``ALTER TABLE ... ADD CONSTRAINT``.

        This is the form ``pg_dump`` writes: the tables are created first and
        their foreign keys added afterwards, so skipping ALTER outright would
        lose every relationship a real dump declares. Only the constraint is
        read — as everywhere else here, nothing is executed.
        """
        table = statement.this
        if not isinstance(table, exp.Table):
            return

        for constraint in statement.find_all(exp.ForeignKey):
            link = self._foreign_key(table.name, constraint)
            if link is not None:
                foreign_keys.append(link)

    def _read_create(self, statement: exp.Create, foreign_keys: list[Relationship]) -> Table:
        schema: exp.Schema = statement.this
        table_name = schema.this.name

        columns: list[Column] = []
        for definition in schema.expressions:
            if isinstance(definition, exp.ColumnDef):
                columns.append(Column(name=definition.name, inferred_type=self._type_of(definition)))
                inline = self._inline_foreign_key(table_name, definition)
                if inline is not None:
                    foreign_keys.append(inline)
            elif isinstance(definition, exp.ForeignKey):
                link = self._foreign_key(table_name, definition)
                if link is not None:
                    foreign_keys.append(link)

        return Table(name=table_name, columns=columns)

    def _type_of(self, definition: exp.ColumnDef) -> str:
        kind = definition.args.get("kind")
        return kind.sql(dialect=DIALECT) if kind else UNKNOWN_TYPE

    def _foreign_key(self, from_table: str, definition: exp.ForeignKey) -> Relationship | None:
        """Read ``FOREIGN KEY (a) REFERENCES t (b)``, declared on the table."""
        target = self._reference_target(definition.args.get("reference"))
        if target is None:
            return None

        to_table, to_column = target
        from_column = COLUMN_SEPARATOR.join(column.name for column in definition.expressions)
        name, inverse_name = foreign_key_names(from_column, to_table)
        return Relationship(
            from_table=from_table,
            to_table=to_table,
            type="FOREIGN_KEY",
            from_column=from_column,
            to_column=to_column,
            name=name,
            inverse_name=inverse_name,
        )

    def _inline_foreign_key(self, from_table: str, definition: exp.ColumnDef) -> Relationship | None:
        """Read ``a INT REFERENCES t (b)``, declared on the column itself.

        This form carries no ``FOREIGN KEY`` node, so it has to be found among
        the column's constraints rather than among the table's definitions.
        """
        for constraint in definition.constraints:
            target = self._reference_target(constraint.kind)
            if target is None:
                continue

            to_table, to_column = target
            name, inverse_name = foreign_key_names(definition.name, to_table)
            return Relationship(
                from_table=from_table,
                to_table=to_table,
                type="FOREIGN_KEY",
                from_column=definition.name,
                to_column=to_column,
                name=name,
                inverse_name=inverse_name,
            )
        return None

    def _reference_target(self, reference: exp.Expression | None) -> tuple[str, str] | None:
        """The table and columns a ``REFERENCES`` clause points at.

        The column list is optional in SQL — ``REFERENCES t`` means the target's
        primary key — so an empty string here is a valid answer, not a failure.
        """
        if not isinstance(reference, exp.Reference):
            return None

        target = reference.find(exp.Table)
        if target is None:
            return None

        schema = reference.find(exp.Schema)
        columns = [column.name for column in schema.expressions] if schema else []
        return target.name, COLUMN_SEPARATOR.join(columns)

    def _read_copy(self, block: copy_data.CopyBlock, state: _ParseState) -> None:
        """Attach a block of copied rows to an already-declared table.

        Rows for a table with no ``CREATE`` are dropped, as with ``INSERT``:
        without the column list there is nothing to key the values by.
        """
        target = state.tables.get(block.table)
        if target is None:
            log.warning("Skipping copied rows for undeclared table '%s'", block.table)
            return

        names = block.columns or state.declared_columns.get(block.table, [])
        readers = [self._value_reader(target, name) for name in names]

        for number, line in enumerate(block.lines, start=1):
            values = copy_data.fields(line)
            if len(values) != len(names):
                # Reading the row anyway would pair values with the wrong
                # columns, which is worse than refusing the file.
                raise FileContentError(
                    f"Row {number} copied into '{block.table}' has {len(values)} "
                    f"value(s) where {len(names)} column(s) were named"
                )
            state.rows[block.table].append(
                {name: read(value) for name, read, value in zip(names, readers, values)}
            )

    def _value_reader(self, table: Table, column: str) -> Callable[[str | None], object]:
        """How one column's copied text is read, per the type the dump declares.

        Everything copied arrives as text, so something has to decide what it
        means. The declared type is in the same file, which makes guessing from
        the value's shape unnecessary.
        """
        declared = next(
            (candidate.inferred_type for candidate in table.columns if candidate.name == column),
            UNKNOWN_TYPE,
        )
        base = _base_type(declared)

        if base in INTEGER_TYPES:
            return lambda value: _as_number(value, int)
        if base in FLOAT_TYPES:
            return lambda value: _as_number(value, float)
        if base in BOOLEAN_TYPES:
            return lambda value: None if value is None else value == COPY_TRUE
        return lambda value: value

    def _read_insert(self, statement: exp.Insert, state: _ParseState) -> None:
        """Attach rows to an already-declared table.

        Rows for a table with no CREATE are dropped: without the column list
        there is nothing meaningful to key the values by.
        """
        values = statement.args.get("expression")
        if not isinstance(values, exp.Values):
            return

        destination = self._insert_target(statement)
        if destination is None:
            return
        table_name, listed_columns = destination

        target = state.tables.get(table_name)
        if target is None:
            log.warning("Skipping INSERT for undeclared table '%s'", table_name)
            return

        column_names = listed_columns or state.declared_columns.get(table_name, [])
        for tuple_expression in values.expressions:
            literals = [self._literal(value) for value in tuple_expression.expressions]
            state.rows[table_name].append(dict(zip(column_names, literals)))

    def _insert_target(self, statement: exp.Insert) -> tuple[str, list[str]] | None:
        """Read the destination table and its column list off the statement.

        Both live directly under ``this``, so they are read in constant time
        rather than by searching the statement — whose ``VALUES`` subtree grows
        with the number of rows being inserted.
        """
        destination = statement.this

        if isinstance(destination, exp.Schema):
            table = destination.this
            columns = [column.name for column in destination.expressions]
        elif isinstance(destination, exp.Table):
            table, columns = destination, []
        else:
            return None

        return (table.name, columns) if isinstance(table, exp.Table) else None

    def _literal(self, value: exp.Expression) -> object:
        if isinstance(value, exp.Null):
            return None
        if isinstance(value, exp.Boolean):
            return value.this
        if isinstance(value, exp.Literal):
            return value.this if value.is_string else self._number(value.this)
        return value.sql(dialect=DIALECT)

    def _number(self, raw: str) -> object:
        try:
            return int(raw)
        except ValueError:
            try:
                return float(raw)
            except ValueError:
                return raw
