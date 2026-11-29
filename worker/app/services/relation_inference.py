"""Proposes links for an upload whose format declares none.

Only a SQL dump carries its own foreign keys. A CSV or a JSON export arrives
as a set of tables with nothing saying how they relate, and until now the
graph for one was a row of unconnected circles.

What can be recovered is an *inclusion dependency*: every value of one column
appears in another column that holds each of its values once. That is what a
foreign key looks like from the outside. It is also what a coincidence looks
like from the outside -- two files that both happen to carry a `year` column
satisfy it perfectly -- so containment alone is not enough to propose a link.

The rule here is therefore name-led and data-checked. A column has to look
like it names a key, by one of two readings, *and* its values have to hold up.
A link proposed wrongly is worse than one missed: the graph would assert a
relationship nobody has, and the ontology stage would then reason from it. The
guards below are chosen accordingly, and each one exists because a plausible
upload would otherwise have produced a false link.
"""

import logging
import math
import re
from dataclasses import dataclass
from typing import Any

import pandas as pd

from app.parsers.base import NormalizedData, Relationship, Table, foreign_key_names

log = logging.getLogger(__name__)

#: What this writes into a relationship's ``type``. A link read from a dump and
#: a link proposed from values are different claims, and whatever reads them
#: afterwards -- the graph, the ontology stage -- has to be able to tell.
INFERRED = "INFERRED"

#: Names that read as an identifier rather than as a measurement. Required for
#: the shared-name reading, which is otherwise satisfied by any two files that
#: share a vocabulary: `year`, `position`, `quantity` and `level` all contain
#: one another across files without naming anything.
IDENTIFIER_NAMES = frozenset({"id", "sku", "code", "uuid", "guid", "ref"})
IDENTIFIER_SUFFIXES = ("_id", "_sku", "_code", "_uuid", "_guid", "_ref", "_key")

#: A child column needs this many distinct values before its containment in
#: another column means anything. Below it, the match is arithmetic rather than
#: evidence -- and an empty column is contained in everything.
MIN_CHILD_VALUES = 2

#: Splits `customer_id` and `customer.id` the same way. Nested JSON flattens to
#: the dotted form, which names the same role.
ROLE_SEPARATOR = re.compile(r"[._]")


@dataclass(frozen=True)
class _Candidate:
    table: str
    column: str


def infer_relationships(data: NormalizedData) -> None:
    """Add proposed links to ``data``, in place.

    Does nothing to an upload that already declares links. A dump's foreign
    keys are what its author wrote down; proposals belong where there is
    nothing to compete with.
    """
    if any(table.relationships for table in data.tables):
        return

    keys = _usable_keys(data)
    if not keys:
        return

    proposed = 0
    for table in data.tables:
        for column in table.columns:
            link = _propose(table, column.name, keys)
            if link is not None:
                table.relationships.append(link)
                proposed += 1

    if proposed:
        log.info("Proposed %d link(s) from the data", proposed)


def _usable_keys(data: NormalizedData) -> dict[_Candidate, set[str]]:
    """Every column that could be pointed at, with the values it holds.

    A column qualifies when each of its values appears once and none is
    missing -- pointing at a column with a gap or a repeat would name no row,
    or more than one. The values are kept because every check below is a set
    membership, and reading each column once is cheaper than reading it per
    candidate pair.

    There is deliberately no floor on how many rows a table needs to be
    pointed at. A two-row lookup of open and closed is a real table, and a
    floor set to exclude it would exclude that as readily as a coincidence. A
    one-row table cannot receive a link anyway: a child needs more distinct
    values than it has to offer.
    """
    keys: dict[_Candidate, set[str]] = {}
    for table in data.tables:
        for column in table.columns:
            values = _values(table.frame, column.name)
            if values is None or len(values) != table.row_count:
                continue
            keys[_Candidate(table.name, column.name)] = values
    return keys


def _propose(
    table: Table, column: str, keys: dict[_Candidate, set[str]]
) -> Relationship | None:
    """The one link this column supports, or None if it supports none.

    More than one surviving candidate is not a weaker answer, it is no answer:
    with nothing to choose between two parents, choosing is guessing.
    """
    held = _values(table.frame, column)
    if held is None or len(held) < MIN_CHILD_VALUES:
        return None

    fits = [
        candidate
        for candidate, parent_values in keys.items()
        if candidate.table != table.name
        and _names_match(column, candidate, table)
        and held <= parent_values
    ]
    if len(fits) != 1:
        if len(fits) > 1:
            log.info(
                "Not proposing a link for '%s.%s': %d tables would fit",
                table.name,
                column,
                len(fits),
            )
        return None

    target = fits[0]
    name, inverse_name = foreign_key_names(column, target.table)
    return Relationship(
        from_table=table.name,
        to_table=target.table,
        type=INFERRED,
        from_column=column,
        to_column=target.column,
        name=name,
        inverse_name=inverse_name,
    )


def _names_match(column: str, candidate: _Candidate, table: Table) -> bool:
    """Whether the column's name says it points at this candidate.

    Two readings, and a column needs one of them:

    *By role.* ``customer_id`` splits into the role ``customer`` and the key
    ``id``; the candidate fits when its table is a plural of that role and its
    column is that key. Pluralising forward rather than singularising back is
    what makes ``categories`` reachable from ``category`` -- dropping a
    trailing ``s`` gives ``categorie``, which matches nothing.

    *By shared name.* An export that names its files by timestamp leaves the
    table name saying nothing, so the only reading left is that both sides call
    the column the same thing. That reading is far weaker, and carries two
    conditions: the name has to read as an identifier, and the column must not
    be a key of its own table. Two files that each number their rows from 1
    both contain the other's ``id``, and neither points at anything.
    """
    role, _, key = _split_role(column)
    if role and key == candidate.column and candidate.table.lower() in _plurals(role):
        return True

    return (
        column == candidate.column
        and _is_identifier(column)
        and not _is_own_key(table, column)
    )


def _is_own_key(table: Table, column: str) -> bool:
    """Whether the column already identifies the rows of its own table.

    Asked directly rather than by looking the column up among the candidates
    above, which are also filtered by table size. A two-row file's ``id`` is
    not offered as something to point *at*, but it is still that file's key,
    and a key does not point anywhere -- a short file would otherwise be given
    a link into the longer file it was numbered alongside.
    """
    values = _values(table.frame, column)
    return values is not None and len(values) == table.row_count


def _split_role(column: str) -> tuple[str, str, str]:
    """``customer_id`` and ``customer.id`` both read as the role and the key."""
    parts = ROLE_SEPARATOR.split(column.lower())
    if len(parts) < 2:
        return "", "", column.lower()
    return "_".join(parts[:-1]), "", parts[-1]


def _plurals(word: str) -> set[str]:
    """The table names a role could be written as.

    Pluralising a known word beats guessing the singular of an unknown one:
    ``address`` and ``status`` lose a letter to the usual rule, while
    ``address`` -> ``addresses`` and ``category`` -> ``categories`` are
    regular. Irregulars such as ``person`` / ``people`` are missed, which
    costs a link rather than inventing one.
    """
    forms = {word, f"{word}s", f"{word}es"}
    if word.endswith("y"):
        forms.add(f"{word[:-1]}ies")
    return forms


def _is_identifier(column: str) -> bool:
    lowered = column.lower()
    return lowered in IDENTIFIER_NAMES or lowered.endswith(IDENTIFIER_SUFFIXES)


def _values(frame: pd.DataFrame, column: str) -> set[str] | None:
    """A column's values in the form both sides of a link compare in.

    The same normalisation the graph uses when it follows an edge: a missing
    value joins nothing, and a whole number narrows so that 1 read from one
    file meets 1.0 read from another. If this disagreed with the graph's, a
    link would be drawn between two tables and then no rows would connect
    under it.
    """
    if column not in frame.columns:
        return None
    return {key for key in (_key(value) for value in frame[column]) if key is not None}


def _key(value: Any) -> str | None:
    if value is None or value is pd.NA or (isinstance(value, float) and math.isnan(value)):
        return None
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        if value.is_integer():
            return str(int(value))
    return str(value)
