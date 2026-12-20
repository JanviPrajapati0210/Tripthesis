"""Create authentication tables and add nullable ownership to legacy trips.

Revision ID: 0001_users_trips
Revises:
"""
from alembic import op
import sqlalchemy as sa

revision = "0001_users_trips"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "users" not in tables:
        op.create_table(
            "users",
            sa.Column("id", sa.String(length=36), nullable=False),
            sa.Column("email", sa.String(length=254), nullable=False),
            sa.Column("display_name", sa.String(length=80), nullable=False),
            sa.Column("password_hash", sa.String(length=255), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_users_email", "users", ["email"], unique=True)

    if "trips" not in tables:
        op.create_table(
            "trips",
            sa.Column("id", sa.String(length=36), nullable=False),
            sa.Column("request_key", sa.String(length=64), nullable=True),
            sa.Column("user_id", sa.String(length=36), nullable=True),
            sa.Column("destination", sa.String(length=100), nullable=False),
            sa.Column("origin", sa.String(length=100), nullable=False),
            sa.Column("duration_days", sa.Integer(), nullable=False),
            sa.Column("num_travelers", sa.Integer(), nullable=False),
            sa.Column("budget_level", sa.String(length=32), nullable=False),
            sa.Column("travel_style", sa.String(length=32), nullable=False),
            sa.Column("results", sa.JSON(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("request_key"),
        )
        op.create_index("ix_trips_request_key", "trips", ["request_key"], unique=True)
        op.create_index("ix_trips_user_id", "trips", ["user_id"], unique=False)
        return

    trip_columns = {column["name"] for column in inspector.get_columns("trips")}
    if "user_id" not in trip_columns:
        # NULL preserves all Phase 7 records without assigning them to an account.
        ownership_column = sa.Column(
            "user_id", sa.String(length=36),
            sa.ForeignKey("users.id", name="fk_trips_user_id_users"), nullable=True
        )
        if bind.dialect.name == "sqlite":
            # SQLite needs Alembic's copy-and-move path to add a foreign key.
            with op.batch_alter_table("trips", recreate="always") as batch_op:
                batch_op.add_column(ownership_column)
        else:
            op.add_column("trips", ownership_column)
    indexes = {index["name"] for index in inspector.get_indexes("trips")}
    if "ix_trips_user_id" not in indexes:
        op.create_index("ix_trips_user_id", "trips", ["user_id"], unique=False)


def downgrade():
    # Deliberately preserve user and trip records. A destructive downgrade must
    # be an explicit, separately backed-up operator procedure.
    raise RuntimeError("This data-preserving migration cannot be downgraded automatically.")
