import csv
import warnings
from pathlib import Path

import pandas as pd
from pandas.api.extensions import ExtensionArray
from pandas.errors import ParserWarning

from app.errors import FileContentError
from app.parsers.base import wrong_encoding
from app.parsers.dataframe import DataFrameParser

#: ``utf-8-sig`` strips the byte-order mark that Excel prepends when saving as
#: CSV on Windows, which would otherwise corrupt the first column's name.
CSV_ENCODING = "utf-8-sig"

#: pandas names a column with no header ``Unnamed: N``.
UNNAMED_PREFIX = "Unnamed:"

#: What a delimiter-separated file is usually separated by. Finding one of
#: these inside the single column a file produced is what tells a file written
#: with another delimiter from a file that really does hold one column.
DELIMITERS = ",;\t|"

DELIMITER_NAMES = {",": "a comma", ";": "a semicolon", "\t": "a tab", "|": "a pipe"}

#: Every value is held as an Arrow-backed string, which is what makes the type
#: decision affordable: the same checks run in Arrow rather than a value at a
#: time in Python, and a 20MB file of numbers takes about three seconds instead
#: of sixty-five -- on the one path that blocks the service's event loop.
TEXT_DTYPE = "string[pyarrow]"

#: Exactly the whole numbers that print back as they were written. It is the
#: round trip the type decision rests on, written as a pattern so a column can
#: be tested in one operation instead of a value at a time: no leading zero,
#: so ``007`` is kept as the code it is; no sign on zero; no leading ``+``; no
#: underscore, which Python would read as a digit separator; no exponent. The
#: digit count stops at what an ``int64`` can reach -- the conversion itself
#: refuses the few 19-digit numbers that are still too large.
#:
#: The group is load-bearing. Arrow anchors the pattern it is given, and
#: without it the anchors attach to the first and last branch only, which let
#: ``007``, ``+5`` and ``1e3`` through.
INTEGER_TEXT = r"(?:0|-?[1-9][0-9]{0,18})"

#: Values that parse as numbers and are not quantities a CSV can hold.
INFINITIES = (float("inf"), float("-inf"))


class CsvParser(DataFrameParser):
    """Reads delimiter-separated text.

    Column names come from the first row: the format carries no schema, so a
    file without a header would silently promote its first record into one.
    The checks below reject the header problems that can be recognised for
    certain; see ``_check_header`` for the one that cannot.

    Values are read in two steps, as written and then as types. Letting pandas
    choose the types while reading looks convenient and is lossy in ways
    nothing afterwards can detect: a column of codes like ``007`` comes back as
    the numbers 7 and 42, a column of the words ``NA`` and ``NULL`` comes back
    entirely missing, and one gap in a column of integers turns the whole
    column into floats. Those columns are the ones a later stage would match
    against another table's, so the loss matters most exactly where it is
    least visible.

    So every value is read as text first, and a column is given a number type
    only when every value in it prints back the way the file wrote it. That
    keeps ``007`` and still gives an ordinary column of counts a number type.
    """

    def __init__(self, delimiter: str = ",") -> None:
        self._delimiter = delimiter

    def read_frame(self, path: str) -> pd.DataFrame:
        # pandas decodes the file itself, so a file in another encoding fails
        # inside the read rather than before it.
        try:
            self._check_header(path, self._delimiter)
            frame = self._read_as_written(path)
        except UnicodeDecodeError as error:
            raise wrong_encoding(path, CSV_ENCODING) from error

        return _typed(frame)

    def _read_as_written(self, path: str) -> pd.DataFrame:
        try:
            # pandas reports a row whose field count disagrees with the header
            # as a warning and drops the surplus. Promoting it to an error is
            # what stops a malformed file from being read as a shorter, wrong
            # one; without this the loss is silent.
            with warnings.catch_warnings():
                warnings.simplefilter("error", ParserWarning)
                return pd.read_csv(
                    path,
                    sep=self._delimiter,
                    encoding=CSV_ENCODING,
                    # Without this, a first record holding more fields than the
                    # header makes pandas treat the surplus leading value as a
                    # row index, shifting every column along.
                    index_col=False,
                    # Every field as the file wrote it, and no token read as
                    # missing: pandas counts NA, NULL, None, N/A, nan and
                    # others as missing by default, and those are words a text
                    # column may hold as data.
                    dtype=TEXT_DTYPE,
                    na_filter=False,
                )
        except ParserWarning as mismatch:
            raise FileContentError(
                f"'{Path(path).name}' has rows whose column count differs from the header"
            ) from mismatch

    def _check_header(self, path: str, delimiter: str) -> None:
        """Reject header rows that cannot be valid.

        Reading only the first line keeps this cheap regardless of file size.

        What this cannot catch: a file whose first record simply looks like a
        header, such as ``1,alice``. Telling that from a header naming its
        columns "1" and "alice" is not decidable from the file alone — it
        needs the uploader to say whether a header is present, in the same way
        the delimiter will be declared.
        """
        with open(path, encoding=CSV_ENCODING, newline="") as handle:
            first_line = handle.readline()

        names = next(csv.reader([first_line], delimiter=delimiter), [])
        names = [name.strip() for name in names]

        if not names:
            raise FileContentError(f"'{Path(path).name}' has no header row")

        if any(not name or name.startswith(UNNAMED_PREFIX) for name in names):
            raise FileContentError(f"'{Path(path).name}' has a column with no name")

        # One column means the delimiter never appeared, which is either a file
        # written with a different one or a file that genuinely holds one
        # column. Refusing both would reject an ordinary list of codes; the
        # difference is whether the one name that came out holds a delimiter
        # of its own.
        if len(names) == 1:
            instead = _other_delimiter_in(names[0], delimiter)
            if instead is not None:
                raise FileContentError(
                    f"'{Path(path).name}' has one column, named {names[0]!r}. "
                    f"That name holds {_delimiter_name(instead)}, so the file was "
                    f"written with that rather than with {_delimiter_name(delimiter)}"
                )

        duplicates = {name for name in names if names.count(name) > 1}
        if duplicates:
            raise FileContentError(
                f"'{Path(path).name}' repeats the column name(s): {', '.join(sorted(duplicates))}"
            )

        # A header made entirely of numbers is a record, not a set of column
        # names. A header mixing text with numbers — "region,2023,2024" — is
        # ordinary, so only the all-numeric case is rejected.
        if all(_is_number(name) for name in names):
            raise FileContentError(
                f"'{Path(path).name}' starts with data rather than a header row"
            )


def _typed(frame: pd.DataFrame) -> pd.DataFrame:
    """Give each column a number type where that changes none of its values.

    Decided per column rather than per value: a column is numbers or it is
    text. One value that does not survive the change keeps the whole column as
    text, because a column half-converted would be worse than either.

    Every test here is a whole-column operation. Per-cell Python made a 20MB
    file of numbers take 12 seconds instead of a fifth of a second, on the one
    path that blocks the service's event loop while it runs.
    """
    for name in frame.columns:
        written = _or_missing(frame[name])
        numbers = _as_numbers(written)
        frame[name] = written if numbers is None else numbers
    return frame


def _or_missing(column: pd.Series) -> pd.Series:
    """Empty fields, and fields holding only spaces, read as missing values.

    A CSV has no way to say "empty string" rather than "nothing here", so
    there is nothing to preserve by keeping one as text — and keeping it would
    make every row with a blank key join every other row with a blank key.
    """
    blank = column.isna() | (column.str.strip() == "")
    return column.where(~blank, None).astype(TEXT_DTYPE)


def _as_numbers(written: pd.Series) -> ExtensionArray | None:
    """``written`` as numbers, or ``None`` if it should stay as it is.

    The result is a nullable array, so a gap in a column of integers leaves
    integers. Read into an ordinary column, that one gap would turn 1 into 1.0
    for every row.

    A column of whole numbers is converted from its text directly, never by
    way of a float, because a float cannot hold every integer an ``int64``
    can.
    """
    present = written.dropna()
    if present.empty:
        # A column of nothing but gaps says nothing about its type.
        return None

    stripped = present.str.strip()
    integral = stripped.str.fullmatch(INTEGER_TEXT)

    if integral.all():
        try:
            whole = stripped.astype("Int64")
        except (OverflowError, ValueError, TypeError):
            # More digits than an int64 holds. The float test below will refuse
            # it too, which leaves the column as the text it already was.
            pass
        else:
            return whole.reindex(written.index).array

    numbers = pd.to_numeric(stripped, errors="coerce")
    if numbers.isna().any():
        return None
    # ``inf`` parses as a float and is a word, not a quantity, in a file with
    # no way to write one. (``nan`` is caught above, as a value that failed to
    # parse.)
    if numbers.isin(INFINITIES).any():
        return None
    # A whole number need not print back as a float -- "1" alongside "2.5" is
    # still a number -- but anything else must print back exactly.
    if not (integral | (numbers.astype(TEXT_DTYPE) == stripped)).all():
        return None

    return numbers.reindex(written.index).astype("Float64").array


def _other_delimiter_in(name: str, delimiter: str) -> str | None:
    """A delimiter the file looks written with instead, if there is one."""
    return next(
        (
            candidate
            for candidate in DELIMITERS
            if candidate != delimiter and candidate in name
        ),
        None,
    )


def _delimiter_name(delimiter: str) -> str:
    """Readable in a message, which a raw tab is not."""
    return DELIMITER_NAMES.get(delimiter, f"'{delimiter}'")


def _is_number(value: str) -> bool:
    try:
        float(value)
    except ValueError:
        return False
    return True
