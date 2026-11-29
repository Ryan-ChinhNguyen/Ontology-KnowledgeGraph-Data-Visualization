"""Writes what a parse produced: rows to storage, description to the database.

Rows go to Parquet because they are read whole exactly once, when the graph is
built, and a page at a time in between. Parquet is smaller than the file the
rows came from, can be read a piece at a time, and keeps column types — none
of which a database column of rows would give.

What the database keeps is the description: which tables a session produced,
their columns, and where the rows were written.
"""

import logging
import uuid
from dataclasses import dataclass

import pyarrow as pa
import pyarrow.parquet as pq
from ontology_shared.models import DatasetColumn, DatasetRelationship, DatasetTable
from ontology_shared.storage import FileStorage
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import FileContentError
from app.parsers.base import NormalizedData, Table

log = logging.getLogger(__name__)

PARSED_FOLDER = "parsed"
PARQUET_COMPRESSION = "snappy"

#: What ``dataset_tables.name`` and ``dataset_columns.name`` hold. Checked here
#: rather than left to the database, because the insert happens in the same
#: transaction that completes the job: a name too long to store would abort
#: that transaction after the rows were already written.
NAME_LIMIT = 255


@dataclass(frozen=True)
class StoredColumn:
    """A column as it will be recorded, with what the source said about it."""

    name: str
    inferred_type: str
    is_primary_key: bool
    is_unique: bool


@dataclass(frozen=True)
class StoredTable:
    """A table whose rows are written and which is ready to be recorded."""

    name: str
    row_count: int
    parquet_path: str
    columns: list[StoredColumn]


def write_tables(
    storage: FileStorage, session_id: uuid.UUID, data: NormalizedData
) -> list[StoredTable]:
    """Write every parsed table to storage.

    Names are checked before anything is written, so a parse the database
    cannot accept fails here — with a message naming the table — instead of
    part-way through recording a job that has already done its work.

    Paths are derived from the session and the table's position, so a job that
    runs again over the same files overwrites its previous output instead of
    leaving a second copy.
    """
    reject_unusable_names(data)
    return [
        _write_table(storage, session_id, position, table)
        for position, table in enumerate(data.tables)
    ]


def reject_unusable_names(data: NormalizedData) -> None:
    """Refuse a parse whose table or column names cannot be recorded.

    Two tables of one name is the case that matters: two uploaded files can
    each contribute a table called ``users``, and nothing before this point
    stops them. The names are what identify a table within a session, so there
    is no way to keep both — and re-reading the same files would produce the
    same clash, which makes this permanent rather than worth retrying.
    """
    seen: set[str] = set()
    for table in data.tables:
        _check_name(table.name, "table")
        if table.name in seen:
            raise FileContentError(
                f"Two tables are named '{table.name}'; a name identifies a table "
                "within one upload, so it can only belong to one of them"
            )
        seen.add(table.name)

        columns: set[str] = set()
        for column in table.columns:
            _check_name(column.name, f"column of table '{table.name}'")
            if column.name in columns:
                raise FileContentError(
                    f"Table '{table.name}' has two columns named '{column.name}'"
                )
            columns.add(column.name)


def _check_name(name: str, what: str) -> None:
    if not name or not name.strip():
        raise FileContentError(f"A {what} has no name")
    if len(name) > NAME_LIMIT:
        raise FileContentError(
            f"The name of a {what} is {len(name)} characters, "
            f"more than the {NAME_LIMIT} that can be recorded: '{name[:60]}...'"
        )


def _write_table(
    storage: FileStorage, session_id: uuid.UUID, position: int, table: Table
) -> StoredTable:
    # Named by position, not by the table's name: that name comes from the
    # uploaded file -- a JSON key or a SQL identifier -- and joining it into a
    # path let it decide where the write landed. The real name is kept in the
    # database, which is the only place that has to show it.
    location = storage.location(session_id, PARSED_FOLDER, f"{position:04d}.parquet")

    with storage.writer(location) as stream:
        pq.write_table(pa.Table.from_pandas(table.frame), stream, compression=PARQUET_COMPRESSION)

    log.info("Wrote table '%s' (%d rows) to %s", table.name, table.row_count, location)
    return StoredTable(
        name=table.name,
        row_count=table.row_count,
        parquet_path=location,
        columns=[
            StoredColumn(
                name=column.name,
                inferred_type=column.inferred_type,
                is_primary_key=column.is_primary_key,
                is_unique=column.is_unique,
            )
            for column in table.columns
        ],
    )


async def record_tables(
    db: AsyncSession,
    session_id: uuid.UUID,
    stored: list[StoredTable],
    data: NormalizedData,
) -> None:
    """Replace what the database says this session parsed into.

    Adding the statements to the caller's transaction is what keeps the job's
    completion and its results from disagreeing: either both are committed or
    neither is.

    Previous rows are removed first so that re-running a job leaves one
    description rather than two.
    """
    await db.execute(delete(DatasetTable).where(DatasetTable.session_id == session_id))
    await db.execute(
        delete(DatasetRelationship).where(DatasetRelationship.session_id == session_id)
    )

    for table in stored:
        record = DatasetTable(
            session_id=session_id,
            name=table.name,
            row_count=table.row_count,
            parquet_path=table.parquet_path,
        )
        record.columns = [
            DatasetColumn(
                name=column.name,
                position=position,
                inferred_type=column.inferred_type,
                is_primary_key=column.is_primary_key,
                is_unique=column.is_unique,
            )
            for position, column in enumerate(table.columns)
        ]
        db.add(record)

    # A dump may declare the same foreign key twice — inline on the column and
    # again as a constraint — and storing it twice would draw the same edge
    # twice later on.
    written: set[tuple[str, str, str, str, str]] = set()
    for parsed in data.tables:
        for link in parsed.relationships:
            identity = (
                link.from_table,
                link.to_table,
                link.from_column,
                link.to_column,
                link.type,
            )
            if identity in written:
                continue
            written.add(identity)

            db.add(
                DatasetRelationship(
                    session_id=session_id,
                    from_table=link.from_table,
                    to_table=link.to_table,
                    type=link.type,
                    from_column=link.from_column or None,
                    to_column=link.to_column or None,
                    cardinality=link.cardinality or None,
                    name=link.name or None,
                    inverse_name=link.inverse_name or None,
                )
            )
