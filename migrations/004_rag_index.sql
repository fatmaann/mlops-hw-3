CREATE TABLE rag.index_versions (
    index_id text PRIMARY KEY,
    pipeline_id text NOT NULL,
    corpus_hash text NOT NULL,
    settings jsonb NOT NULL,
    active boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (pipeline_id, corpus_hash)
);

CREATE UNIQUE INDEX one_active_rag_index ON rag.index_versions (active) WHERE active;

CREATE TABLE rag.chunks (
    index_id text NOT NULL REFERENCES rag.index_versions (index_id),
    document_id text NOT NULL,
    version integer NOT NULL,
    chunk_id text NOT NULL,
    ordinal integer NOT NULL CHECK (ordinal >= 0),
    start_char integer NOT NULL CHECK (start_char >= 0),
    end_char integer NOT NULL CHECK (end_char > start_char),
    text text NOT NULL CHECK (length(text) > 0),
    title text NOT NULL,
    scope text NOT NULL CHECK (scope IN ('public', 'tenant', 'operator')),
    tenant_id text,
    source_hash text NOT NULL,
    embedding vector NOT NULL,
    PRIMARY KEY (index_id, chunk_id),
    UNIQUE (index_id, document_id, version, ordinal),
    FOREIGN KEY (document_id, version) REFERENCES rag.documents (document_id, version)
);

CREATE TABLE agent.embedding_calls (
    call_id text PRIMARY KEY,
    operation_id text NOT NULL,
    purpose text NOT NULL CHECK (purpose IN ('index', 'query')),
    model text NOT NULL,
    dimensions integer NOT NULL,
    attempt integer NOT NULL,
    outcome text NOT NULL,
    http_status integer,
    input_tokens integer,
    estimated_usd numeric,
    price_usd_per_million numeric NOT NULL,
    price_url text NOT NULL,
    price_date text NOT NULL,
    duration_ms double precision NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE agent.retrieval_events (
    trace_id text PRIMARY KEY,
    user_id text NOT NULL,
    tenant_id text NOT NULL,
    payload jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

GRANT SELECT ON rag.index_versions, rag.chunks TO nimbus_agent;
GRANT SELECT, INSERT ON agent.embedding_calls, agent.retrieval_events TO nimbus_agent;
