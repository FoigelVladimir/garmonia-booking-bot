"""Tenant booking, resource occupancy and transactional webhook outbox."""
from alembic import op

revision = "0001_booking"
down_revision = None


def upgrade():
    op.execute("CREATE EXTENSION IF NOT EXISTS btree_gist")
    op.execute("""
        CREATE TABLE tenants (
            id text PRIMARY KEY, timezone text NOT NULL, legal_name text NOT NULL, inn text NOT NULL,
            policy_version text NOT NULL, privacy_policy_url text NOT NULL, rules_url text NOT NULL,
            config_json jsonb NOT NULL DEFAULT '{}', admin_chat_id bigint, webhook_url text, webhook_secret text,
            next_public_number integer NOT NULL DEFAULT 1,
            CHECK ((webhook_url IS NULL) = (webhook_secret IS NULL))
        );
        CREATE TABLE customers (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(), tenant_id text NOT NULL REFERENCES tenants(id),
            phone text NOT NULL CHECK(length(phone) BETWEEN 9 AND 16), name text NOT NULL, telegram_id bigint,
            UNIQUE(tenant_id,phone), UNIQUE(tenant_id,id)
        );
        CREATE TABLE bookings (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(), tenant_id text NOT NULL REFERENCES tenants(id),
            public_number integer, revision integer NOT NULL DEFAULT 0, source_key text,
            customer_id uuid, telegram_id bigint, replaces_booking_id uuid,
            status text NOT NULL CHECK (status IN
                ('held','draft','pending','confirmed','manual','rejected','expired','cancelled','completed')),
            visit_day date NOT NULL, service text NOT NULL, summary text NOT NULL, total_amount integer, prepay_amount integer,
            start_at timestamptz, end_at timestamptz, resources jsonb NOT NULL DEFAULT '[]',
            hold_expires_at timestamptz, confirm_token_hash text UNIQUE, confirm_token_expires_at timestamptz,
            consent_accepted_at timestamptz, rules_accepted_at timestamptz, policy_version text,
            policy_url text, rules_url text, pending_at timestamptz,
            created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE(tenant_id,id), UNIQUE(tenant_id,public_number), UNIQUE(tenant_id,source_key),
            FOREIGN KEY (tenant_id,customer_id) REFERENCES customers(tenant_id,id),
            FOREIGN KEY (tenant_id,replaces_booking_id) REFERENCES bookings(tenant_id,id)
        );
        CREATE UNIQUE INDEX one_unfinished_booking ON bookings (tenant_id,telegram_id)
            WHERE status IN ('held','draft');
        CREATE INDEX actor_bookings ON bookings (tenant_id,telegram_id,visit_day,status);
        CREATE TABLE resource_allocations (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(), tenant_id text NOT NULL, booking_id uuid NOT NULL,
            resource_id text NOT NULL, start_at timestamptz NOT NULL, end_at timestamptz NOT NULL,
            buffer_end_at timestamptz NOT NULL, is_active boolean NOT NULL DEFAULT true,
            FOREIGN KEY (tenant_id,booking_id) REFERENCES bookings(tenant_id,id),
            CHECK (start_at < end_at AND end_at <= buffer_end_at),
            CONSTRAINT allocations_no_overlap EXCLUDE USING gist (
                tenant_id WITH =, resource_id WITH =, tstzrange(start_at,buffer_end_at,'[)') WITH &&
            ) WHERE (is_active)
        );
        CREATE TABLE webhook_outbox (
            id uuid PRIMARY KEY, tenant_id text NOT NULL REFERENCES tenants(id), booking_number integer NOT NULL,
            event_type text NOT NULL, payload_json jsonb NOT NULL,
            status text NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','sent','failed')),
            attempts integer NOT NULL DEFAULT 0, next_retry_at timestamptz NOT NULL DEFAULT now(),
            lease_id uuid, lease_until timestamptz, last_error text, alert_pending boolean NOT NULL DEFAULT false,
            created_at timestamptz NOT NULL DEFAULT now()
        );
        CREATE INDEX webhook_due ON webhook_outbox (tenant_id,next_retry_at) WHERE status='pending';
        CREATE TABLE booking_notices (
            tenant_id text NOT NULL, booking_id uuid NOT NULL, kind text NOT NULL,
            delivered_at timestamptz, lease_until timestamptz NOT NULL DEFAULT (now()+interval '40 seconds'),
            PRIMARY KEY(tenant_id,booking_id,kind),
            FOREIGN KEY(tenant_id,booking_id) REFERENCES bookings(tenant_id,id)
        );
    """)


def downgrade():
    for name in ("booking_notices","webhook_outbox","resource_allocations","bookings","customers","tenants"):
        op.drop_table(name)
