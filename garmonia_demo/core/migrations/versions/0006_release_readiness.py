"""Add booking history, reminder claims and revocable admin sessions."""
from alembic import op

revision = "0006_release_readiness"
down_revision = "0005_booking_payment"


def upgrade():
    op.execute("""
        ALTER TABLE bookings ADD COLUMN reminder_24h_sent_at timestamptz;
        ALTER TABLE booking_notices ADD COLUMN visit jsonb;
        UPDATE bookings b SET reminder_24h_sent_at=old.delivered_at
        FROM (
            SELECT tenant_id,booking_id,min(delivered_at) AS delivered_at FROM booking_notices
            WHERE kind LIKE 'guest:24:%' AND delivered_at IS NOT NULL GROUP BY tenant_id,booking_id
        ) old
        WHERE b.tenant_id=old.tenant_id AND b.id=old.booking_id;
        CREATE TABLE booking_events (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            tenant_id text NOT NULL REFERENCES tenants(id),
            booking_id uuid NOT NULL,
            actor varchar(64) NOT NULL,
            event_type varchar(32) NOT NULL,
            summary text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            FOREIGN KEY (tenant_id, booking_id) REFERENCES bookings(tenant_id,id) ON DELETE CASCADE
        );
        CREATE INDEX booking_events_recent ON booking_events (tenant_id,booking_id,created_at DESC,id DESC);
        CREATE INDEX bookings_reminder_due ON bookings (tenant_id,start_at)
            WHERE status='confirmed' AND telegram_id IS NOT NULL AND reminder_24h_sent_at IS NULL;
        CREATE TABLE admin_sessions (
            tenant_id text NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
            token_hash text NOT NULL,
            expires_at timestamptz NOT NULL,
            PRIMARY KEY (tenant_id,token_hash)
        );
    """)


def downgrade():
    op.drop_table("admin_sessions")
    op.drop_index("bookings_reminder_due", table_name="bookings")
    op.drop_table("booking_events")
    op.drop_column("booking_notices", "visit")
    op.drop_column("bookings", "reminder_24h_sent_at")
