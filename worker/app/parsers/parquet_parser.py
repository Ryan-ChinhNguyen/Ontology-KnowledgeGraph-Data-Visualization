"""Reads a Parquet file.

Unlike the text formats there is nothing to decode or infer: the file carries
its own schema. What it can be is not a Parquet file at all, which the
extension does not rule out.
"""

from pathlib import Path

import pandas as pd
from pyarrow.lib import ArrowInvalid

from app.errors import FileContentError
from app.parsers.dataframe import DataFrameParser


class ParquetParser(DataFrameParser):
    def read_frame(self, path: str) -> pd.DataFrame:
        try:
            return pd.read_parquet(path)
        except ArrowInvalid as error:
            # The footer's magic bytes are missing or the file is empty. Either
            # way the bytes are the same on the next attempt, so retrying only
            # reads a file that cannot be read three more times.
            raise FileContentError(
                f"'{Path(path).name}' is not a Parquet file: {error}"
            ) from error
