"""Internal details for manual bookings."""
from alembic import op

revision = "0002_admin_details"
down_revision = "0001_booking"


def upgrade():
    op.execute("""
        ALTER TABLE bookings
            ADD COLUMN guest_count smallint CHECK (guest_count BETWEEN 1 AND 99),
            ADD COLUMN admin_note text CHECK (length(admin_note) <= 500)
    """)


def downgrade():
    op.drop_column("bookings", "admin_note")
    op.drop_column("bookings", "guest_count")
