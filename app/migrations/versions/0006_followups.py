"""follow-ups: conversations.waiting_since and followup_count

Revision ID: 0006
Revises: 0005
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: Union[str, None] = "0005"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("conversations", schema=None) as batch_op:
        batch_op.add_column(sa.Column("waiting_since", sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column("followup_count", sa.Integer(), server_default="0", nullable=False))
    # Existing conversations: count silence from their last change.
    op.execute("UPDATE conversations SET waiting_since = updated_at WHERE waiting_since IS NULL")


def downgrade() -> None:
    with op.batch_alter_table("conversations", schema=None) as batch_op:
        batch_op.drop_column("followup_count")
        batch_op.drop_column("waiting_since")
