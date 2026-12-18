CREATE TABLE agent.memory_facts (
    namespace text NOT NULL,
    memory_id text NOT NULL,
    user_id text NOT NULL,
    tenant_id text NOT NULL,
    version integer NOT NULL CHECK (version > 0),
    text text,
    content_hash text NOT NULL,
    deleted boolean NOT NULL DEFAULT false,
    creation_key_hash text NOT NULL,
    creation_body_hash text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (namespace, memory_id),
    UNIQUE (namespace, user_id, tenant_id, creation_key_hash),
    CHECK ((deleted AND text IS NULL) OR
           (NOT deleted AND length(trim(text)) > 0 AND text IS NOT NULL))
);

CREATE TABLE agent.memory_vectors (
    namespace text NOT NULL,
    memory_id text NOT NULL,
    version integer NOT NULL CHECK (version > 0),
    pipeline_id text NOT NULL,
    content_hash text NOT NULL,
    embedding vector NOT NULL,
    PRIMARY KEY (namespace, memory_id, version, pipeline_id),
    FOREIGN KEY (namespace, memory_id) REFERENCES agent.memory_facts (namespace, memory_id)
);

CREATE TABLE agent.memory_retrieval_events (
    trace_id text PRIMARY KEY,
    namespace text NOT NULL,
    user_id text NOT NULL,
    tenant_id text NOT NULL,
    payload jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE agent.embedding_calls DROP CONSTRAINT embedding_calls_purpose_check;
ALTER TABLE agent.embedding_calls ADD CHECK
    (purpose IN ('index', 'query', 'memory_index', 'memory_query'));

GRANT SELECT, INSERT, UPDATE ON agent.memory_facts TO nimbus_agent;
GRANT SELECT, INSERT, UPDATE ON agent.memory_vectors TO nimbus_agent;
GRANT SELECT, INSERT ON agent.memory_retrieval_events TO nimbus_agent;
