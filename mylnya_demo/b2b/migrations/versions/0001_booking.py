"""Tenant-scoped reservations, consent and delivery."""
from alembic import op

revision = "0001_booking"
down_revision = None


def upgrade():
    op.execute("CREATE EXTENSION IF NOT EXISTS btree_gist")
    op.execute("""
        CREATE TABLE tenants (
            id text PRIMARY KEY,
            timezone text NOT NULL,
            legal_name text NOT NULL,
            inn text NOT NULL,
            privacy_policy_url text NOT NULL,
            rules_url text NOT NULL,
            policy_version text NOT NULL,
            config_version integer NOT NULL DEFAULT 1 CHECK (config_version > 0),
            config_json jsonb NOT NULL,
            webhook_url text,
            webhook_secret text,
            admin_chat_id bigint,
            next_public_number integer NOT NULL DEFAULT 1,
            CHECK ((webhook_url IS NULL) = (webhook_secret IS NULL))
        )
    """)
    op.execute("""
        CREATE TABLE customers (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id text NOT NULL REFERENCES tenants(id),
            phone text NOT NULL CHECK (phone ~ '^\\+7[0-9]{10}$'),
            name text NOT NULL,
            telegram_id bigint,
            admin_note text NOT NULL DEFAULT '',
            UNIQUE (tenant_id, phone),
            UNIQUE (tenant_id, id)
        )
    """)
    op.execute("""
        CREATE TABLE bookings (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id text NOT NULL REFERENCES tenants(id),
            public_number integer,
            revision integer NOT NULL DEFAULT 0,
            resource_id text NOT NULL,
            resource_name text NOT NULL DEFAULT '',
            format_name text NOT NULL DEFAULT '',
            customer_id uuid,
            telegram_id bigint NOT NULL,
            status text NOT NULL CHECK (status IN
                ('held','pending','confirmed','prepaid','completed','cancelled','blocked','expired')),
            start_at timestamptz NOT NULL,
            end_at timestamptz NOT NULL,
            buffer_end_at timestamptz NOT NULL,
            guests_count integer NOT NULL,
            options_json jsonb NOT NULL,
            applied_promos_json jsonb NOT NULL,
            total_amount integer NOT NULL CHECK (total_amount >= 0),
            prepay_amount integer NOT NULL CHECK (prepay_amount BETWEEN 0 AND total_amount),
            hold_expires_at timestamptz,
            confirm_token_hash text UNIQUE,
            confirm_token_expires_at timestamptz,
            consent_accepted_at timestamptz,
            rules_accepted_at timestamptz,
            policy_version text,
            policy_url text,
            rules_url text,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            FOREIGN KEY (tenant_id, customer_id) REFERENCES customers(tenant_id, id),
            UNIQUE (tenant_id, public_number),
            CHECK (start_at < end_at AND end_at <= buffer_end_at),
            CONSTRAINT bookings_no_overlap EXCLUDE USING gist (
                tenant_id WITH =, resource_id WITH =,
                tstzrange(start_at, buffer_end_at, '[)') WITH &&
            ) WHERE (status IN ('held','pending','confirmed','prepaid','blocked'))
        )
    """)
    op.execute("CREATE INDEX booking_expiry ON bookings (tenant_id, hold_expires_at) WHERE status = 'held'")
    op.execute("""
        CREATE TABLE webhook_outbox (
            id uuid PRIMARY KEY,
            tenant_id text NOT NULL REFERENCES tenants(id),
            booking_number integer NOT NULL,
            event_type text NOT NULL,
            payload_json jsonb NOT NULL,
            status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','sent','failed')),
            attempts integer NOT NULL DEFAULT 0,
            next_retry_at timestamptz NOT NULL DEFAULT now(),
            lease_id uuid,
            lease_until timestamptz,
            last_error text,
            alert_pending boolean NOT NULL DEFAULT false,
            created_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    op.execute("CREATE INDEX webhook_due ON webhook_outbox (tenant_id, next_retry_at) WHERE status = 'pending'")


def downgrade():
    for table in ("webhook_outbox", "bookings", "customers", "tenants"):
        op.drop_table(table)
