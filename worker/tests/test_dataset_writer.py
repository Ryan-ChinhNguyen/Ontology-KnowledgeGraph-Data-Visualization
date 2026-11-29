"""What a parse leaves behind: rows in Parquet, a description in the database."""

import uuid
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pandas as pd
import pyarrow.parquet as pq
import pytest
from ontology_shared.messaging import JobMessage
from ontology_shared.models import (
    DatasetColumn,
    DatasetRelationship,
    DatasetTable,
    FileFormat,
    JobStatus,
    SessionStatus,
)
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.database import session_factory
from app.core.storage import storage
from app.errors import FileContentError
from app.parsers.csv_parser import CsvParser
from app.parsers.sql_parser import SqlParser
from app.parsers.base import Column, NormalizedData, Relationship, Table
from app.services import dataset_writer, job_processor
from app.services.job_processor import Outcome, process_job
from tests.conftest import job_row, session_status


def parsed_people() -> NormalizedData:
    frame = pd.DataFrame({"id": [1, 2], "name": ["alice", "bob"]})
    return NormalizedData(
        tables=[
            Table(
                name="people",
                columns=[Column("id", "int64"), Column("name", "object")],
                frame=frame,
            )
        ]
    )


@pytest.fixture
def parser(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    stub = MagicMock()
    stub.parse.return_value = parsed_people()
    monkeypatch.setattr(job_processor, "parser_for", lambda _format: stub)
    return stub


async def tables_of(session_id: uuid.UUID) -> list[DatasetTable]:
    async with session_factory() as db:
        result = await db.execute(
            select(DatasetTable)
            .where(DatasetTable.session_id == session_id)
            .order_by(DatasetTable.name)
        )
        return list(result.scalars())


async def columns_of(table_id: uuid.UUID) -> list[DatasetColumn]:
    async with session_factory() as db:
        result = await db.execute(
            select(DatasetColumn)
            .where(DatasetColumn.table_id == table_id)
            .order_by(DatasetColumn.position)
        )
        return list(result.scalars())


class TestRecordingWhatWasParsed:
    async def test_records_each_table_with_where_its_rows_went(
        self, stored_job: JobMessage, parser: MagicMock
    ) -> None:
        await process_job(stored_job, attempt=1, is_final_attempt=False)

        tables = await tables_of(stored_job.session_id)
        assert [table.name for table in tables] == ["people"]
        assert tables[0].row_count == 2
        # The file is named by position; the table's own name is what the
        # database row carries.
        assert tables[0].parquet_path.endswith("0000.parquet")

    async def test_records_columns_in_file_order(
        self, stored_job: JobMessage, parser: MagicMock
    ) -> None:
        await process_job(stored_job, attempt=1, is_final_attempt=False)

        table = (await tables_of(stored_job.session_id))[0]
        columns = await columns_of(table.table_id)
        assert [(c.position, c.name, c.inferred_type) for c in columns] == [
            (0, "id", "int64"),
            (1, "name", "object"),
        ]

    async def test_writes_the_rows_where_it_says_it_did(
        self, stored_job: JobMessage, parser: MagicMock
    ) -> None:
        await process_job(stored_job, attempt=1, is_final_attempt=False)

        table = (await tables_of(stored_job.session_id))[0]
        with storage.reader(table.parquet_path) as stream:
            written = pq.read_table(stream).to_pandas()

        assert written.to_dict(orient="records") == [
            {"id": 1, "name": "alice"},
            {"id": 2, "name": "bob"},
        ]

    async def test_a_column_of_integers_with_a_gap_survives_parquet(
        self, stored_job: JobMessage, parser: MagicMock
    ) -> None:
        """What the CSV reader now produces has to come back out intact.

        A gap in a column of integers is carried as a nullable column rather
        than as floats, so the trip through Parquet is where that would be
        undone -- and it is read back the way the API reads it, as Arrow
        rather than as pandas.
        """
        counts = pd.array([1, None, 3], dtype="Int64")
        parser.parse.return_value = NormalizedData(
            tables=[
                Table(
                    name="people",
                    columns=[Column("count", "Int64")],
                    frame=pd.DataFrame({"count": counts}),
                )
            ]
        )

        await process_job(stored_job, attempt=1, is_final_attempt=False)

        table = (await tables_of(stored_job.session_id))[0]
        with storage.reader(table.parquet_path) as stream:
            written = pq.read_table(stream)

        assert str(written.schema.field("count").type) == "int64"
        assert written.to_pylist() == [{"count": 1}, {"count": None}, {"count": 3}]

    async def test_parquet_is_smaller_than_the_rows_it_holds(
        self, stored_job: JobMessage, parser: MagicMock
    ) -> None:
        """Why the rows are not kept in the database: the file is compact and
        can be read a piece at a time."""
        parser.parse.return_value = NormalizedData(
            tables=[
                Table(
                    name="people",
                    columns=[Column("id", "int64"), Column("city", "object")],
                    frame=pd.DataFrame({"id": range(20000), "city": ["Hanoi"] * 20000}),
                )
            ]
        )

        await process_job(stored_job, attempt=1, is_final_attempt=False)

        table = (await tables_of(stored_job.session_id))[0]
        with storage.reader(table.parquet_path) as stream:
            written_bytes = len(stream.read())
        assert written_bytes < 20000 * len("0,Hanoi\n")

    async def test_records_declared_links_between_tables(
        self, stored_job: JobMessage, parser: MagicMock
    ) -> None:
        data = parsed_people()
        data.tables[0].relationships = [Relationship("people", "orders", "FOREIGN_KEY")]
        parser.parse.return_value = data

        await process_job(stored_job, attempt=1, is_final_attempt=False)

        async with session_factory() as db:
            links = list(
                (
                    await db.execute(
                        select(DatasetRelationship).where(
                            DatasetRelationship.session_id == stored_job.session_id
                        )
                    )
                ).scalars()
            )
        assert [(l.from_table, l.to_table, l.type) for l in links] == [
            ("people", "orders", "FOREIGN_KEY")
        ]

    async def test_the_same_link_declared_twice_is_recorded_once(
        self, stored_job: JobMessage, parser: MagicMock
    ) -> None:
        """A dump can carry a key inline on the column and again as a constraint."""
        data = parsed_people()
        data.tables[0].relationships = [
            Relationship("people", "orders", "FOREIGN_KEY", "id", "person_id"),
            Relationship("people", "orders", "FOREIGN_KEY", "id", "person_id"),
        ]
        parser.parse.return_value = data

        await process_job(stored_job, attempt=1, is_final_attempt=False)

        async with session_factory() as db:
            links = list(
                (
                    await db.execute(
                        select(DatasetRelationship).where(
                            DatasetRelationship.session_id == stored_job.session_id
                        )
                    )
                ).scalars()
            )
        assert len(links) == 1
        assert (links[0].from_column, links[0].to_column) == ("id", "person_id")

    async def test_running_again_replaces_rather_than_duplicates(
        self, stored_job: JobMessage, parser: MagicMock
    ) -> None:
        await process_job(stored_job, attempt=1, is_final_attempt=False)
        async with session_factory() as db:
            from ontology_shared.models import Job, JobStatus

            await db.execute(
                Job.__table__.update()
                .where(Job.job_id == stored_job.job_id)
                .values(status=JobStatus.queued)
            )
            await db.commit()

        result = await process_job(stored_job, attempt=2, is_final_attempt=False)

        assert result.outcome is Outcome.PROCESSED
        assert len(await tables_of(stored_job.session_id)) == 1

    async def test_records_nothing_when_the_parse_fails(
        self, stored_job: JobMessage, parser: MagicMock
    ) -> None:
        parser.parse.side_effect = ValueError("unreadable file")

        with pytest.raises(ValueError):
            await process_job(stored_job, attempt=1, is_final_attempt=False)

        assert await tables_of(stored_job.session_id) == []


def _work_from(file_format: FileFormat, paths: list[str]):
    """Stands in for the lookup that reads the session's files from the database,
    so a test can point the parse at a file it wrote itself."""

    async def load(_db, _session_id) -> tuple[FileFormat, list[str]]:
        return file_format, paths

    return load


def two_tables_named(name: str, other: str) -> NormalizedData:
    frame = pd.DataFrame({"id": [1]})
    return NormalizedData(
        tables=[
            Table(name=name, columns=[Column("id", "int64")], frame=frame),
            Table(name=other, columns=[Column("id", "int64")], frame=frame),
        ]
    )


class TestNamesTheDatabaseCannotTake:
    """A table name comes from the uploaded file, so it can be anything.

    What matters is that a name the database would reject ends the job as
    failed, with a message. Recorded outside the try, such a rejection left the
    job in ``processing`` for good: no later delivery could settle it, and the
    session could not be deleted or uploaded again.
    """

    async def test_two_tables_of_one_name_fail_the_job_permanently(
        self, stored_job: JobMessage, parser: MagicMock
    ) -> None:
        parser.parse.return_value = two_tables_named("people", "people")

        with pytest.raises(FileContentError, match="people"):
            await process_job(stored_job, attempt=1, is_final_attempt=False)

        job = await job_row(stored_job.job_id)
        assert job.status is JobStatus.failed
        assert "people" in job.error_message
        assert await session_status(stored_job.session_id) is SessionStatus.failed
        assert await tables_of(stored_job.session_id) == []

    async def test_a_name_longer_than_the_column_fails_the_job(
        self, stored_job: JobMessage, parser: MagicMock
    ) -> None:
        parser.parse.return_value = two_tables_named("a" * 300, "other")

        with pytest.raises(FileContentError, match="300 characters"):
            await process_job(stored_job, attempt=1, is_final_attempt=False)

        assert (await job_row(stored_job.job_id)).status is JobStatus.failed

    async def test_two_columns_of_one_name_fail_the_job(
        self, stored_job: JobMessage, parser: MagicMock
    ) -> None:
        parser.parse.return_value = NormalizedData(
            tables=[
                Table(
                    name="people",
                    columns=[Column("id", "int64"), Column("id", "int64")],
                    frame=pd.DataFrame({"id": [1]}),
                )
            ]
        )

        with pytest.raises(FileContentError, match="two columns named 'id'"):
            await process_job(stored_job, attempt=1, is_final_attempt=False)

        assert (await job_row(stored_job.job_id)).status is JobStatus.failed

    async def test_the_real_constraint_still_ends_the_job(
        self, stored_job: JobMessage, parser: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With the check above removed, PostgreSQL itself rejects the insert.

        This is the original defect, reached the original way: the database
        refuses two tables of one name in a session, and that refusal arrives
        while the job's success is being recorded. It must still end the job,
        because a job left ``processing`` is one nothing can settle later.
        """
        # Both, because the job processor checks the names before inference
        # as well as the writer checking them before it writes.
        for module in (dataset_writer, job_processor):
            monkeypatch.setattr(module, "reject_unusable_names", lambda _data: None)
        parser.parse.return_value = two_tables_named("people", "people")

        with pytest.raises(IntegrityError, match="uq_dataset_tables_session_name"):
            await process_job(stored_job, attempt=1, is_final_attempt=True)

        job = await job_row(stored_job.job_id)
        assert job.status is JobStatus.failed
        assert job.error_message
        assert await session_status(stored_job.session_id) is SessionStatus.failed
        assert await tables_of(stored_job.session_id) == []

    async def test_a_settling_failure_never_leaves_the_job_processing(
        self, stored_job: JobMessage, parser: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Whatever rejects the recording, the job must not stay claimed.

        Stands in for any constraint the parsed description could break, not
        just the ones checked before writing.
        """

        async def refuse(*_args: Any, **_kwargs: Any) -> None:
            raise IntegrityError("INSERT", {}, Exception("duplicate key value"))

        monkeypatch.setattr(job_processor, "record_tables", refuse)

        with pytest.raises(IntegrityError):
            await process_job(stored_job, attempt=1, is_final_attempt=True)

        job = await job_row(stored_job.job_id)
        assert job.status is JobStatus.failed
        assert job.error_message
        assert await session_status(stored_job.session_id) is SessionStatus.failed


class TestACsvAllTheWayThrough:
    """The real path, end to end: a CSV read, written, and read back.

    The tests above build frames by hand, so none of them shows what the CSV
    reader actually produces surviving the trip. The read back here is the
    API's: Arrow batches turned into dictionaries, not pandas.
    """

    async def test_what_the_csv_reader_produces_comes_back_unchanged(
        self, stored_job: JobMessage, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source = tmp_path / "people.csv"
        source.write_text(
            "code,count,spare,name\n007,1,,Alice\n042,,,Bob\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(job_processor, "parser_for", lambda _format: CsvParser())
        monkeypatch.setattr(
            job_processor, "_load_work", _work_from(FileFormat.csv, [str(source)])
        )

        await process_job(stored_job, attempt=1, is_final_attempt=False)

        table = (await tables_of(stored_job.session_id))[0]
        with storage.reader(table.parquet_path) as stream:
            batches = pq.ParquetFile(stream).iter_batches(batch_size=16)
            rows = [row for batch in batches for row in batch.to_pylist()]

        assert rows == [
            {"code": "007", "count": 1, "spare": None, "name": "Alice"},
            {"code": "042", "count": None, "spare": None, "name": "Bob"},
        ]

    async def test_the_column_types_it_records_are_the_ones_it_chose(
        self, stored_job: JobMessage, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source = tmp_path / "people.csv"
        source.write_text("code,count,spare\n007,1,\n042,2,\n", encoding="utf-8")
        monkeypatch.setattr(job_processor, "parser_for", lambda _format: CsvParser())
        monkeypatch.setattr(
            job_processor, "_load_work", _work_from(FileFormat.csv, [str(source)])
        )

        await process_job(stored_job, attempt=1, is_final_attempt=False)

        table = (await tables_of(stored_job.session_id))[0]
        recorded = [(column.name, column.inferred_type) for column in await columns_of(table.table_id)]
        # Text columns record `string` rather than pandas' old `object`, which
        # is what holding the values as Arrow-backed strings names them.
        assert recorded == [("code", "string"), ("count", "Int64"), ("spare", "string")]


class TestRecordingALinkNobodyDeclared:
    """A CSV declares no links, so they are proposed from the values. This is
    the whole way through: two real files, the real parser, the real job, and
    the row that lands in PostgreSQL."""

    FILES = {
        "customers.csv": "id,name\n007,Alice\n042,Bob\n100,Chi\n",
        "orders.csv": "order_id,customer_id\n10,007\n11,042\n12,007\n",
    }

    async def parse_the_files(
        self,
        stored_job: JobMessage,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        files: dict[str, str] | None = None,
    ) -> None:
        paths = []
        for name, text in (files or self.FILES).items():
            path = tmp_path / name
            path.write_text(text, encoding="utf-8")
            paths.append(str(path))
        monkeypatch.setattr(job_processor, "parser_for", lambda _format: CsvParser())
        monkeypatch.setattr(job_processor, "_load_work", _work_from(FileFormat.csv, paths))
        await process_job(stored_job, attempt=1, is_final_attempt=False)

    async def links_of(self, session_id) -> list:
        async with session_factory() as db:
            return list(
                (
                    await db.execute(
                        select(DatasetRelationship).where(
                            DatasetRelationship.session_id == session_id
                        )
                    )
                ).scalars()
            )

    async def test_the_proposed_link_reaches_the_database(
        self, stored_job: JobMessage, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self.parse_the_files(stored_job, tmp_path, monkeypatch)

        links = await self.links_of(stored_job.session_id)

        assert [
            (link.from_table, link.from_column, link.to_table, link.to_column, link.type)
            for link in links
        ] == [("orders", "customer_id", "customers", "id", "INFERRED")]

    async def test_the_link_is_recorded_as_proposed_not_declared(
        self, stored_job: JobMessage, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`cardinality` says what a source declared. Nothing here declared
        anything, so it stays empty even though the values happen to show it."""
        await self.parse_the_files(stored_job, tmp_path, monkeypatch)

        link = (await self.links_of(stored_job.session_id))[0]

        assert link.cardinality is None
        assert link.name == "belongs to"

    async def test_nothing_is_proposed_for_a_file_with_nothing_to_link(
        self, stored_job: JobMessage, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self.parse_the_files(
            stored_job,
            tmp_path,
            monkeypatch,
            files={
                "sales.csv": "year,amount\n2020,10\n2021,20\n2020,30\n",
                "targets.csv": "year,goal\n2019,5\n2020,10\n2021,15\n",
            },
        )

        assert await self.links_of(stored_job.session_id) == []


class TestRecordingWhatTheKeysSaid:
    """The keys are read so a later stage can use them, which means they have
    to survive the trip into the database."""

    DUMP = (
        "CREATE TABLE people (id integer PRIMARY KEY, email text UNIQUE, note text);\n"
        "CREATE TABLE orders (id integer PRIMARY KEY, person_id integer);\n"
        "ALTER TABLE ONLY public.orders\n"
        "    ADD CONSTRAINT orders_person_fk FOREIGN KEY (person_id) REFERENCES public.people(id);\n"
    )

    async def parse_the_dump(
        self, stored_job: JobMessage, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source = tmp_path / "dump.sql"
        source.write_text(self.DUMP, encoding="utf-8")
        monkeypatch.setattr(job_processor, "parser_for", lambda _format: SqlParser())
        monkeypatch.setattr(
            job_processor, "_load_work", _work_from(FileFormat.sql, [str(source)])
        )
        await process_job(stored_job, attempt=1, is_final_attempt=False)

    async def test_records_which_columns_the_dump_declared_as_keys(
        self, stored_job: JobMessage, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self.parse_the_dump(stored_job, tmp_path, monkeypatch)

        people = next(
            table for table in await tables_of(stored_job.session_id) if table.name == "people"
        )
        recorded = [
            (column.name, column.is_primary_key, column.is_unique)
            for column in await columns_of(people.table_id)
        ]
        assert recorded == [
            ("id", True, True),
            ("email", False, True),
            ("note", False, False),
        ]

    async def test_records_the_cardinality_the_keys_imply(
        self, stored_job: JobMessage, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self.parse_the_dump(stored_job, tmp_path, monkeypatch)

        async with session_factory() as db:
            links = list(
                (
                    await db.execute(
                        select(DatasetRelationship).where(
                            DatasetRelationship.session_id == stored_job.session_id
                        )
                    )
                ).scalars()
            )

        assert [(link.cardinality, link.inverse_name) for link in links] == [
            ("MANY_TO_ONE", "has many person")
        ]


class TestWhereTheRowsLand:
    async def test_a_table_named_like_a_path_stays_inside_the_session(
        self, stored_job: JobMessage, parser: MagicMock, tmp_path: Path
    ) -> None:
        """A JSON key naming an absolute path once decided where the file went.

        ``C:/Windows/Temp/pwned`` produced a real file outside the upload
        directory. Naming files by position is what stops that; the check in
        storage is the backstop if anything joins a name into a path again.
        """
        outside = tmp_path / "pwned"
        parser.parse.return_value = NormalizedData(
            tables=[
                Table(
                    name=f"{outside.as_posix()}",
                    columns=[Column("id", "int64")],
                    frame=pd.DataFrame({"id": [1]}),
                ),
                Table(
                    name="../../escaped",
                    columns=[Column("id", "int64")],
                    frame=pd.DataFrame({"id": [1]}),
                ),
            ]
        )

        await process_job(stored_job, attempt=1, is_final_attempt=False)

        session_root = Path(storage.location(stored_job.session_id))
        for table in await tables_of(stored_job.session_id):
            assert Path(table.parquet_path).resolve().is_relative_to(session_root.resolve())
        assert not outside.with_suffix(".parquet").exists()
        assert list(tmp_path.iterdir()) == []

    async def test_storage_refuses_a_part_that_is_not_one_level(self) -> None:
        back = chr(92)
        for part in ["../x", "a/b", f"a{back}b", "C:/x", "name:stream", "", ".", ".."]:
            with pytest.raises(ValueError, match="segment"):
                storage.location(uuid.uuid4(), "parsed", part)
