"""scope lock: acceptances table; proposal versions share one reference

Revision ID: 0005
Revises: 0004
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0005"
down_revision: Union[str, None] = "0004"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_JSON = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")


def _proposals_table(ref_unique: bool) -> sa.Table:
    """The proposals table as SQLite should rebuild it (SQLite cannot drop a constraint in place)."""
    unique = (
        [sa.UniqueConstraint("ref")]
        if ref_unique
        else [sa.UniqueConstraint("ref", "version", name="uq_proposals_ref_version")]
    )
    return sa.Table(
        "proposals",
        sa.MetaData(),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("conversation_id", sa.Uuid(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("token", sa.String(length=64), nullable=False),
        sa.Column("ref", sa.String(length=32), nullable=False),
        sa.Column("business_name", sa.String(length=160), nullable=False),
        sa.Column("requests", _JSON, nullable=False),
        sa.Column("draft", _JSON, nullable=False),
        sa.Column("pricing", _JSON, nullable=False),
        sa.Column("audit", _JSON, nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("whatsapp_message_id", sa.String(length=128), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["conversation_id"], ["conversations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("conversation_id", "version", name="uq_proposals_conversation_version"),
        sa.UniqueConstraint("job_id"),
        *unique,
        sa.Index("ix_proposals_conversation_id", "conversation_id"),
        sa.Index("ix_proposals_tenant_id", "tenant_id"),
        sa.Index("ix_proposals_token", "token", unique=True),
    )


def _ref_only_constraint(bind: sa.engine.Connection) -> Union[str, None]:
    for uc in sa.inspect(bind).get_unique_constraints("proposals"):
        if uc["column_names"] == ["ref"]:
            return uc["name"]
    return None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        with op.batch_alter_table("proposals", recreate="always", copy_from=_proposals_table(ref_unique=False)):
            pass
    else:
        name = _ref_only_constraint(bind)
        if name:
            op.drop_constraint(name, "proposals", type_="unique")
        op.create_unique_constraint("uq_proposals_ref_version", "proposals", ["ref", "version"])

    op.create_table(
        "acceptances",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("conversation_id", sa.Uuid(), nullable=False),
        sa.Column("proposal_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("confirm_message_sid", sa.String(length=128), nullable=False),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["conversation_id"], ["conversations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["proposal_id"], ["proposals.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("proposal_id"),
    )
    with op.batch_alter_table("acceptances", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_acceptances_conversation_id"), ["conversation_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_acceptances_tenant_id"), ["tenant_id"], unique=False)


def downgrade() -> None:
    bind = op.get_bind()
    revised = bind.execute(
        sa.text("SELECT ref FROM proposals GROUP BY ref HAVING COUNT(*) > 1 LIMIT 1")
    ).scalar()
    if revised is not None:
        # Before 0005 a ref could only have one version; revised proposals cannot fit back in.
        raise RuntimeError(
            f"Cannot downgrade below 0005: proposal {revised} has several versions. "
            "Delete the revised versions first if you really need the old schema."
        )

    with op.batch_alter_table("acceptances", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_acceptances_tenant_id"))
        batch_op.drop_index(batch_op.f("ix_acceptances_conversation_id"))
    op.drop_table("acceptances")

    if bind.dialect.name == "sqlite":
        with op.batch_alter_table("proposals", recreate="always", copy_from=_proposals_table(ref_unique=True)):
            pass
    else:
        op.drop_constraint("uq_proposals_ref_version", "proposals", type_="unique")
        op.create_unique_constraint("proposals_ref_key", "proposals", ["ref"])
