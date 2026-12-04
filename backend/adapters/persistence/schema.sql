-- Step 3 prototype only: isolated in the dedicated cha_bagan_validation database.
-- These private tables are not the shared application schema or contract.
CREATE SCHEMA IF NOT EXISTS platform_step3_probe;

CREATE TABLE IF NOT EXISTS platform_step3_probe.streams (
    stream_id text PRIMARY KEY,
    version bigint NOT NULL DEFAULT 0 CHECK (version >= 0),
    snapshot jsonb NOT NULL DEFAULT '{}'::jsonb
);

CREATE TABLE IF NOT EXISTS platform_step3_probe.events (
    event_id uuid PRIMARY KEY,
    stream_id text NOT NULL REFERENCES platform_step3_probe.streams(stream_id),
    stream_version bigint NOT NULL CHECK (stream_version > 0),
    event_type text NOT NULL,
    payload jsonb NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (stream_id, stream_version)
);

CREATE TABLE IF NOT EXISTS platform_step3_probe.command_keys (
    scope text NOT NULL,
    idempotency_key text NOT NULL,
    payload_digest text NOT NULL,
    outcome jsonb,
    PRIMARY KEY (scope, idempotency_key)
);

CREATE TABLE IF NOT EXISTS platform_step3_probe.command_attempts (
    attempt_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    scope text NOT NULL,
    idempotency_key text NOT NULL,
    payload_digest text NOT NULL,
    disposition text NOT NULL CHECK (disposition IN ('replayed', 'conflict')),
    recorded_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS platform_step3_probe.outbox (
    outbox_id uuid PRIMARY KEY,
    event_id uuid NOT NULL REFERENCES platform_step3_probe.events(event_id),
    destination text NOT NULL,
    delivery_key text NOT NULL,
    payload jsonb NOT NULL,
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'delivered')),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (destination, delivery_key)
);

-- Canonical AuditStore tables. The Step 3 probe schema above is preserved.
CREATE SCHEMA IF NOT EXISTS platform_audit;

CREATE TABLE IF NOT EXISTS platform_audit.streams (
    stream_id text PRIMARY KEY,
    version bigint NOT NULL DEFAULT 0 CHECK (version >= 0)
);

CREATE TABLE IF NOT EXISTS platform_audit.events (
    event_id text PRIMARY KEY,
    stream_id text NOT NULL REFERENCES platform_audit.streams(stream_id),
    stream_version bigint NOT NULL CHECK (stream_version > 0),
    body jsonb NOT NULL,
    UNIQUE (stream_id, stream_version)
);

CREATE TABLE IF NOT EXISTS platform_audit.reservations (
    scope_key text NOT NULL,
    idempotency_key text NOT NULL,
    payload_digest text NOT NULL,
    command_id text NOT NULL,
    status text NOT NULL,
    outcome_payload jsonb,
    commit_stream_id text,
    commit_version bigint,
    commit_event_ids jsonb,
    PRIMARY KEY (scope_key, idempotency_key)
);

CREATE TABLE IF NOT EXISTS platform_audit.command_attempts (
    attempt_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    scope_key text NOT NULL,
    idempotency_key text NOT NULL,
    payload_digest text NOT NULL,
    disposition text NOT NULL CHECK (disposition IN ('replayed', 'conflict')),
    recorded_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS platform_audit.outbox (
    id text PRIMARY KEY,
    event_id text NOT NULL REFERENCES platform_audit.events(event_id),
    destination text NOT NULL,
    delivery_key text NOT NULL,
    payload jsonb NOT NULL,
    status text NOT NULL CHECK (status IN ('pending', 'leased', 'acked')),
    lease_until timestamptz,
    fence bigint NOT NULL DEFAULT 0 CHECK (fence >= 0),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_at timestamptz,
    worker_id text,
    UNIQUE (destination, delivery_key)
);
