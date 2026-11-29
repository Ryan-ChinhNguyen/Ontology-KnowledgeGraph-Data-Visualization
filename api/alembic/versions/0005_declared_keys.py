"""Record the keys a dump declares, and what they say about a link's cardinality

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-29

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Not nullable, with a default, because "no key declared" and "key not
    # recorded" are the same thing for every row that already exists and for
    # every format other than SQL. A null would suggest a third state.
    for column in ("is_primary_key", "is_unique"):
        op.add_column(
            "dataset_columns",
            sa.Column(
                column, sa.Boolean(), nullable=False, server_default=sa.text("false")
            ),
        )

    # Nullable, because here the third state is real: a table that declared no
    # keys says nothing about how many of its rows can share a value, and that
    # is different from saying they can.
    op.add_column(
        "dataset_relationships",
        sa.Column("cardinality", sa.String(length=32), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("dataset_relationships", "cardinality")
    op.drop_column("dataset_columns", "is_unique")
    op.drop_column("dataset_columns", "is_primary_key")
