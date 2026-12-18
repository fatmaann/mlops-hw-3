CREATE SCHEMA graph;
GRANT USAGE ON SCHEMA graph TO nimbus_agent;

CREATE TABLE agent.dialogs (
    namespace text NOT NULL,
    dialog_id text NOT NULL,
    user_id text NOT NULL,
    tenant_id text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (namespace, dialog_id)
);

CREATE TABLE agent.requests (
    namespace text NOT NULL,
    request_id text NOT NULL,
    dialog_id text NOT NULL,
    user_id text NOT NULL,
    tenant_id text NOT NULL,
    operation text NOT NULL CHECK (operation IN ('message', 'confirm')),
    key_hash text NOT NULL,
    body_hash text NOT NULL,
    body jsonb NOT NULL,
    config_fingerprint text NOT NULL,
    state text NOT NULL CHECK (state IN ('running','completed','cancelled','error')),
    result jsonb,
    partial_text text NOT NULL DEFAULT '',
    next_event integer NOT NULL DEFAULT 0,
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    deadline_at timestamptz NOT NULL,
    first_text_at timestamptz,
    finished_at timestamptz,
    PRIMARY KEY (namespace,request_id),
    FOREIGN KEY (namespace,dialog_id) REFERENCES agent.dialogs (namespace,dialog_id),
    UNIQUE (namespace,user_id,tenant_id,dialog_id,operation,key_hash)
);
CREATE UNIQUE INDEX one_running_dialog_request ON agent.requests (namespace,dialog_id)
    WHERE state='running';

CREATE TABLE agent.messages (
    position bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    namespace text NOT NULL,
    request_id text NOT NULL,
    dialog_id text NOT NULL,
    role text NOT NULL CHECK (role IN ('user','assistant')),
    text text NOT NULL,
    bindings jsonb NOT NULL DEFAULT '{}',
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (namespace,request_id) REFERENCES agent.requests (namespace,request_id),
    UNIQUE (namespace,request_id,role)
);

CREATE TABLE agent.request_events (
    namespace text NOT NULL,
    request_id text NOT NULL,
    seq integer NOT NULL,
    kind text NOT NULL,
    payload jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (namespace,request_id,seq),
    FOREIGN KEY (namespace,request_id) REFERENCES agent.requests (namespace,request_id)
);

CREATE TABLE agent.proposal_links (
    namespace text NOT NULL,
    proposal_id text NOT NULL,
    request_id text NOT NULL,
    dialog_id text NOT NULL,
    tool_call_id text NOT NULL,
    resume_request_id text,
    PRIMARY KEY (namespace,proposal_id),
    FOREIGN KEY (namespace,request_id) REFERENCES agent.requests (namespace,request_id),
    FOREIGN KEY (namespace,resume_request_id) REFERENCES agent.requests (namespace,request_id)
);

CREATE TABLE agent.model_calls (
    call_id text PRIMARY KEY,
    namespace text NOT NULL,
    request_id text NOT NULL,
    attempt integer NOT NULL,
    model text NOT NULL,
    outcome text NOT NULL,
    http_status integer,
    response_id text,
    input_tokens integer,
    cached_input_tokens integer,
    output_tokens integer,
    reasoning_tokens integer,
    estimated_usd numeric,
    price jsonb NOT NULL,
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    duration_ms double precision,
    first_text_ms double precision,
    snapshot jsonb NOT NULL,
    FOREIGN KEY (namespace,request_id) REFERENCES agent.requests (namespace,request_id)
);

CREATE TABLE agent.tool_calls (
    namespace text NOT NULL,
    request_id text NOT NULL,
    call_id text NOT NULL,
    name text NOT NULL,
    arguments jsonb NOT NULL,
    result jsonb,
    outcome text NOT NULL,
    duration_ms double precision,
    PRIMARY KEY (namespace,request_id,call_id),
    FOREIGN KEY (namespace,request_id) REFERENCES agent.requests (namespace,request_id)
);

GRANT SELECT, INSERT ON agent.dialogs,agent.messages,agent.request_events TO nimbus_agent;
GRANT SELECT, INSERT, UPDATE ON agent.requests,agent.proposal_links,
    agent.model_calls,agent.tool_calls TO nimbus_agent;
GRANT USAGE, SELECT ON SEQUENCE agent.messages_position_seq TO nimbus_agent;
