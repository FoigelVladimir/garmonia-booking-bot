"""Record payment status and preserve customer creation order."""
from alembic import op

revision = "0005_booking_payment"
down_revision = "0004_manual_cleaning"


def upgrade():
    op.execute("""
        ALTER TABLE bookings ADD COLUMN payment_status varchar(16) NOT NULL DEFAULT 'unpaid'
            CHECK (payment_status IN ('unpaid','deposit','paid'));
        ALTER TABLE customers ADD COLUMN created_at timestamptz;
        UPDATE customers c SET created_at=least(c.updated_at, (
            SELECT min(b.created_at) FROM bookings b
            WHERE b.tenant_id=c.tenant_id AND b.customer_id=c.id
        ));
        ALTER TABLE customers ALTER COLUMN created_at SET DEFAULT now(),
                              ALTER COLUMN created_at SET NOT NULL;
    """)


def downgrade():
    op.drop_column("customers", "created_at")
    op.drop_column("bookings", "payment_status")
