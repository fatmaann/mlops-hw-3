CREATE SCHEMA agent;

CREATE TABLE agent.proposals (
    namespace text NOT NULL,
    proposal_id text NOT NULL,
    user_id text NOT NULL,
    tenant_id text NOT NULL,
    version integer NOT NULL CHECK (version > 0),
    body jsonb NOT NULL,
    body_hash text NOT NULL,
    status text NOT NULL CHECK (status IN ('awaiting_confirmation', 'confirming', 'created', 'superseded')),
    idempotency_key text NOT NULL,
    fence bigint NOT NULL DEFAULT 0,
    lease_until timestamptz,
    ticket jsonb,
    PRIMARY KEY (namespace, proposal_id, version),
    UNIQUE (namespace, idempotency_key),
    CHECK ((status = 'created' AND ticket IS NOT NULL) OR
           (status <> 'created' AND ticket IS NULL))
);

CREATE TABLE domain.ticket_writes (
    namespace text NOT NULL,
    tenant_id text NOT NULL REFERENCES domain.accounts (tenant_id),
    operation text NOT NULL,
    idempotency_key text NOT NULL,
    user_id text NOT NULL,
    proposal_id text NOT NULL,
    proposal_version integer NOT NULL,
    body_hash text NOT NULL,
    ticket_id text NOT NULL REFERENCES domain.tickets (ticket_id),
    PRIMARY KEY (namespace, tenant_id, operation, idempotency_key),
    UNIQUE (namespace, tenant_id, operation, proposal_id, proposal_version)
);

GRANT USAGE ON SCHEMA agent TO nimbus_agent;
GRANT SELECT, INSERT, UPDATE ON agent.proposals TO nimbus_agent;
GRANT SELECT, INSERT ON domain.ticket_writes TO nimbus_domain;
