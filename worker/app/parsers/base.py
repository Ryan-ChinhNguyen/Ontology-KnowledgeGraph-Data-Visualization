"""The shape every parser produces, and the parser interface itself.

Downstream stages (ontology proposal, graph building) read only
``NormalizedData``, so they are unaffected by which format the data arrived in.

Rows are carried as a DataFrame rather than as a list of dictionaries. A
dictionary per row costs about nine times the size of the file it came from,
where a DataFrame costs about four, and the DataFrame is what gets written to
Parquet — so the dictionaries would be built only to be thrown away.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

from app.errors import FileContentError


def read_source_text(path: str, encoding: str = "utf-8") -> str:
    """The file's text, or a permanent failure if it is not in that encoding.

    Decoding is where a file saved in another encoding fails, and retrying
    does not change a file's bytes -- so it is reported as permanent instead
    of going round the retry path three times before being parked.
    """
    try:
        return Path(path).read_text(encoding=encoding)
    except UnicodeDecodeError as error:
        raise wrong_encoding(path, encoding) from error


def wrong_encoding(path: str, encoding: str) -> FileContentError:
    """The failure to raise where the decoding is not done here.

    pandas reads the file itself, so the error surfaces there rather than from
    ``read_source_text`` -- but it says the same thing and has to be reported
    the same way.
    """
    return FileContentError(
        f"'{Path(path).name}' is not {encoding} text; save it as {encoding} and upload it again"
    )


@dataclass(frozen=True)
class Column:
    name: str
    inferred_type: str
    #: Whether the source declared this column as a key. Only a SQL dump says
    #: so; for the other formats both stay false, which means "not stated"
    #: rather than "not a key".
    is_primary_key: bool = False
    #: True only where the column is unique *on its own*. A column that is one
    #: part of a composite key is not, because the guarantee belongs to the
    #: combination and says nothing about this column's values.
    is_unique: bool = False


#: What a foreign key's own columns say about how many rows can point at one
#: target row. ``MANY_TO_ONE`` is the ordinary case; ``ONE_TO_ONE`` is where
#: the source declares those columns unique, so at most one row can.
ONE_TO_ONE = "ONE_TO_ONE"
MANY_TO_ONE = "MANY_TO_ONE"


@dataclass(frozen=True)
class Relationship:
    """A link between two tables. Populated from foreign keys where the source
    declares them; inferred later for formats that do not.

    The columns are what make the link usable: without them a relationship says
    two tables are connected but not how, which is not enough to follow an edge
    from one row to another. A composite key is joined into one string rather
    than becoming several relationships, because it is one link, not many.
    """

    from_table: str
    to_table: str
    type: str
    from_column: str = ""
    to_column: str = ""
    #: How the link reads, in each direction. Stored rather than derived at
    #: display time because a link proposed later will be *named* by whatever
    #: proposes it, and that name has to survive.
    name: str = ""
    inverse_name: str = ""
    #: ``ONE_TO_ONE`` or ``MANY_TO_ONE`` where the source's keys settle it,
    #: empty where they do not. Empty is a real answer: a table that declares
    #: no key at all says nothing about how many of its rows can share a value,
    #: and guessing there is what this field exists to stop.
    cardinality: str = ""


def _singular(word: str) -> str:
    return word[:-1] if len(word) > 2 and word.endswith("s") else word


def foreign_key_names(
    from_column: str, to_table: str, *, one_to_one: bool = False
) -> tuple[str, str]:
    """Read a foreign key as a phrase, forwards and backwards.

    A foreign key always means the same thing — the row holding it belongs to
    the row it points at — so the plain phrasing is right for every one of
    them. Where the column names a role the target table does not, such as
    ``manager_id`` pointing at ``employees``, that role is worth keeping.

    The backwards phrase is the one the keys change. ``has many`` was written
    for every link because nothing here knew any better; where the dump
    declares the key's own columns unique, at most one row can point back, and
    the phrase says ``has one``.

    This is deliberately mechanical. Naming a relation well is a question about
    meaning, and that is the ontology stage's job; these are the names it will
    replace, not compete with.
    """
    has = "has one" if one_to_one else "has many"
    lowered = from_column.lower()

    # Only a ``_id`` suffix, or the bare word, marks a column as naming a role.
    # Matching a plain ``id`` ending would read ``paid`` as the role ``pa``, and
    # a column like ``sku`` names no role at all.
    if lowered == "id":
        role = ""
    elif lowered.endswith("_id"):
        role = lowered[: -len("_id")]
    else:
        return "belongs to", has

    if not role or _singular(role) == _singular(to_table.lower()):
        return "belongs to", has
    return f"belongs to {role}", f"{has} {role}"


@dataclass
class Table:
    """A parsed table.

    ``columns`` is kept alongside the frame rather than derived from it: a SQL
    dump declares its own types, which say more than the types pandas infers
    from the values.
    """

    name: str
    columns: list[Column] = field(default_factory=list)
    frame: pd.DataFrame = field(default_factory=pd.DataFrame)
    relationships: list[Relationship] = field(default_factory=list)

    @property
    def row_count(self) -> int:
        return len(self.frame)


@dataclass
class NormalizedData:
    tables: list[Table] = field(default_factory=list)


class BaseParser(ABC):
    @abstractmethod
    def parse(self, file_paths: list[str]) -> NormalizedData:
        """Read the given files into tables.

        Raises on unreadable input; the caller records the error against the
        job and decides whether to retry.
        """
