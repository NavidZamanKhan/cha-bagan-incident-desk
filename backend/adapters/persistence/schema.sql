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
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (destination, delivery_key)
);
ALTER TABLE platform_audit.outbox
    ADD COLUMN IF NOT EXISTS created_at timestamptz NOT NULL DEFAULT now();

-- Step 8 safety state. The singleton row serializes kill changes and admissions.
CREATE TABLE IF NOT EXISTS platform_audit.safety_control (
    id boolean PRIMARY KEY DEFAULT true CHECK (id),
    kill_enabled boolean NOT NULL DEFAULT true,
    version bigint NOT NULL DEFAULT 0
);
INSERT INTO platform_audit.safety_control (id) VALUES (true) ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS platform_audit.safety_decisions (
    incident_id text NOT NULL,
    action_digest text NOT NULL,
    plan_version bigint NOT NULL,
    approved_incident_version bigint NOT NULL,
    decision text NOT NULL,
    actor_subject text NOT NULL,
    expires_at timestamptz,
    PRIMARY KEY (incident_id, action_digest)
);

CREATE TABLE IF NOT EXISTS platform_audit.action_admissions (
    incident_id text NOT NULL,
    idempotency_key text NOT NULL,
    payload_digest text NOT NULL,
    admitted_at timestamptz NOT NULL DEFAULT now(),
    status text NOT NULL CHECK (status IN ('reserved', 'refused')),
    reason text,
    PRIMARY KEY (incident_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS action_admissions_hour_idx
    ON platform_audit.action_admissions (admitted_at) WHERE status = 'reserved';

CREATE TABLE IF NOT EXISTS platform_audit.refusal_audit (
    attempt_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    incident_id text,
    command_type text NOT NULL,
    actor_subject text NOT NULL,
    idempotency_key text,
    reason text NOT NULL,
    detail text,
    recorded_at timestamptz NOT NULL DEFAULT now()
);

-- Step 9 worker execution ledger and heartbeats.
CREATE TABLE IF NOT EXISTS platform_audit.outbox_executions (
    outbox_id text PRIMARY KEY REFERENCES platform_audit.outbox(id) ON DELETE CASCADE,
    incident_id text NOT NULL,
    effect_key text NOT NULL UNIQUE,
    execution_mode text NOT NULL CHECK (execution_mode IN ('simulated')),
    status text NOT NULL CHECK (
        status IN ('queued', 'admitted', 'applied', 'reconciled', 'compensated',
                   'retry_scheduled', 'refused', 'failed', 'ambiguous')
    ),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_fence bigint NOT NULL DEFAULT 0 CHECK (last_fence >= 0),
    admitted_at timestamptz,
    provider_ref text,
    failure_reason text,
    reconciled_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS platform_audit.worker_heartbeats (
    worker_id text PRIMARY KEY,
    started_at timestamptz NOT NULL DEFAULT now(),
    last_heartbeat_at timestamptz NOT NULL DEFAULT now(),
    status text NOT NULL CHECK (status IN ('running', 'stopped')),
    processed_count bigint NOT NULL DEFAULT 0 CHECK (processed_count >= 0),
    failed_count bigint NOT NULL DEFAULT 0 CHECK (failed_count >= 0),
    last_error text
);

-- Step 11 durable remediation Saga and step receipts.
CREATE TABLE IF NOT EXISTS platform_audit.sagas (
    saga_id text PRIMARY KEY,
    incident_id text NOT NULL,
    run_id text NOT NULL,
    action_digest text NOT NULL,
    execution_mode text NOT NULL CHECK (execution_mode IN ('simulated', 'gitops_test')),
    status text NOT NULL CHECK (
        status IN ('running', 'waiting_approval', 'waiting_checks', 'waiting_sync',
                   'verifying', 'completed', 'compensating', 'compensated',
                   'compensation_pending', 'escalated', 'failed')
    ),
    current_step text NOT NULL DEFAULT 'preview',
    kill_version bigint NOT NULL DEFAULT 0,
    last_fence bigint NOT NULL DEFAULT 0,
    cause_removed boolean,
    deployment_synced boolean,
    symptom_resolved boolean,
    failure_reason text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS platform_audit.saga_steps (
    saga_id text NOT NULL REFERENCES platform_audit.sagas(saga_id) ON DELETE CASCADE,
    step_index integer NOT NULL CHECK (step_index >= 0),
    step_name text NOT NULL,
    effect_key text NOT NULL UNIQUE,
    status text NOT NULL CHECK (
        status IN ('pending', 'admitted', 'completed', 'pending_external', 'failed',
                   'ambiguous', 'compensating', 'compensated', 'compensation_pending',
                   'escalated')
    ),
    provider_ref text,
    receipt_json jsonb,
    failure_reason text,
    fence bigint NOT NULL DEFAULT 0,
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (saga_id, step_index)
);

-- Step 12 independent verification and human closure records.
CREATE TABLE IF NOT EXISTS platform_audit.verifications (
    verification_id text PRIMARY KEY,
    incident_id text NOT NULL,
    run_id text NOT NULL,
    stream_version bigint NOT NULL CHECK (stream_version > 0),
    action_ref text NOT NULL,
    sync_ref text,
    cause_removed boolean,
    deployment_synced boolean,
    symptom_resolved boolean,
    hold_start timestamptz,
    hold_end timestamptz,
    coverage double precision,
    sli_refs jsonb NOT NULL DEFAULT '[]'::jsonb,
    disposition text NOT NULL CHECK (disposition IN ('pass', 'hold', 'fail', 'unknown')),
    remaining_gap text,
    policy_version text NOT NULL DEFAULT 'v0.1',
    provenance jsonb NOT NULL DEFAULT '{}'::jsonb,
    recorded_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE platform_audit.verifications
    ADD COLUMN IF NOT EXISTS provenance jsonb NOT NULL DEFAULT '{}'::jsonb;

CREATE TABLE IF NOT EXISTS platform_audit.incident_closures (
    closure_id text PRIMARY KEY,
    incident_id text NOT NULL,
    verified_ref text NOT NULL REFERENCES platform_audit.verifications(verification_id),
    stream_version bigint NOT NULL CHECK (stream_version > 0),
    actor_subject text NOT NULL,
    actor_role text NOT NULL,
    rationale text NOT NULL,
    config_version text NOT NULL,
    incident_budget jsonb,
    closed_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS incident_closures_incident_idx
    ON platform_audit.incident_closures (incident_id, stream_version);

-- Step 14 platform alerts, persistent notification deliveries, and dead-man heartbeats.
CREATE TABLE IF NOT EXISTS platform_audit.platform_alerts (
    alert_id text PRIMARY KEY,
    rule_code text NOT NULL,
    entity_key text NOT NULL,
    incident_id text,
    run_id text,
    severity text NOT NULL,
    status text NOT NULL CHECK (status IN ('firing', 'cleared')),
    title text NOT NULL,
    condition_summary text NOT NULL,
    window_seconds integer NOT NULL CHECK (window_seconds >= 0),
    recovery_condition text NOT NULL,
    fired_at timestamptz NOT NULL DEFAULT now(),
    last_observed_at timestamptz NOT NULL DEFAULT now(),
    cleared_at timestamptz,
    clear_reason text,
    evidence_refs jsonb NOT NULL DEFAULT '[]'::jsonb,
    details jsonb NOT NULL DEFAULT '{}'::jsonb
);
CREATE UNIQUE INDEX IF NOT EXISTS platform_alerts_active_unique_idx
    ON platform_audit.platform_alerts (rule_code, entity_key)
    WHERE status = 'firing';
CREATE INDEX IF NOT EXISTS platform_alerts_status_fired_idx
    ON platform_audit.platform_alerts (status, fired_at DESC);

CREATE TABLE IF NOT EXISTS platform_audit.notification_deliveries (
    delivery_key text PRIMARY KEY,
    notice_id text NOT NULL,
    alert_id text REFERENCES platform_audit.platform_alerts(alert_id) ON DELETE SET NULL,
    transition text NOT NULL CHECK (transition IN ('firing', 'cleared')),
    incident_id text,
    run_id text,
    severity text NOT NULL,
    title text NOT NULL,
    body text NOT NULL,
    evidence_refs jsonb NOT NULL DEFAULT '[]'::jsonb,
    status text NOT NULL CHECK (
        status IN ('pending', 'retry_scheduled', 'applied', 'failed')
    ),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    max_attempts integer NOT NULL DEFAULT 3 CHECK (max_attempts > 0),
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    delivered_at timestamptz,
    last_error text,
    receipt_detail text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS notification_deliveries_due_idx
    ON platform_audit.notification_deliveries (next_attempt_at)
    WHERE status IN ('pending', 'retry_scheduled');

CREATE TABLE IF NOT EXISTS platform_audit.deadman_heartbeats (
    monitor_id text PRIMARY KEY,
    last_checked_at timestamptz NOT NULL DEFAULT now(),
    api_ok boolean NOT NULL,
    store_ok boolean NOT NULL,
    workers_ok boolean NOT NULL,
    collector_ok boolean,
    status text NOT NULL CHECK (status IN ('healthy', 'degraded', 'critical')),
    detail jsonb NOT NULL DEFAULT '{}'::jsonb
);

-- Explicitly provisioned only in an isolated demo database. Schema install does not enable it.
CREATE TABLE IF NOT EXISTS platform_audit.demo_environment (
    isolation_id text PRIMARY KEY,
    database_name text NOT NULL UNIQUE,
    provisioned_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS platform_audit.demo_sessions (
    token_digest text PRIMARY KEY,
    subject text NOT NULL,
    role text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    revoked_at timestamptz
);
CREATE INDEX IF NOT EXISTS demo_sessions_expiry_idx
    ON platform_audit.demo_sessions (expires_at);
CREATE TABLE IF NOT EXISTS platform_audit.demo_session_audit (
    audit_id bigserial PRIMARY KEY,
    requester_digest text NOT NULL,
    requested_role text,
    outcome text NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS demo_session_audit_rate_idx
    ON platform_audit.demo_session_audit (requester_digest, recorded_at DESC);
