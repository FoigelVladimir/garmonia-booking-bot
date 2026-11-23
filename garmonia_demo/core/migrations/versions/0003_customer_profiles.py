"""Customer profiles and an index for tenant-scoped visit history."""
from alembic import op

revision = "0003_customer_profiles"
down_revision = "0002_admin_details"


def upgrade():
    op.execute("""
        ALTER TABLE customers
            ADD COLUMN status text NOT NULL DEFAULT 'regular'
                CHECK (status IN ('regular','vip','blacklisted')),
            ADD COLUMN admin_note text CHECK (length(admin_note) <= 500),
            ADD COLUMN name_locked_by_admin boolean NOT NULL DEFAULT false,
            ADD COLUMN updated_at timestamptz NOT NULL DEFAULT now()
    """)
    op.create_index("bookings_by_customer", "bookings", ["tenant_id", "customer_id"])


def downgrade():
    op.drop_index("bookings_by_customer", table_name="bookings")
    for field in ("updated_at", "name_locked_by_admin", "admin_note", "status"):
        op.drop_column("customers", field)
