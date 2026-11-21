"""Standalone cleaning intervals share the booking exclusion constraint."""
from alembic import op

revision = "0004_manual_cleaning"
down_revision = "0003_customer_profiles"


def upgrade():
    op.execute("""
        ALTER TABLE resource_allocations
          ALTER COLUMN booking_id DROP NOT NULL,
          ADD COLUMN allocation_kind text NOT NULL DEFAULT 'booking',
          ADD COLUMN note text CHECK (length(note) <= 200),
          ADD CONSTRAINT allocations_tenant FOREIGN KEY (tenant_id) REFERENCES tenants(id),
          ADD CONSTRAINT allocations_kind CHECK (
            (allocation_kind='booking' AND booking_id IS NOT NULL AND note IS NULL)
            OR (allocation_kind='cleaning' AND booking_id IS NULL AND end_at=buffer_end_at)
          )
    """)


def downgrade():
    op.execute("""
        ALTER TABLE resource_allocations
          ALTER COLUMN booking_id SET NOT NULL,
          DROP CONSTRAINT allocations_kind,
          DROP CONSTRAINT allocations_tenant,
          DROP COLUMN allocation_kind,
          DROP COLUMN note
    """)
