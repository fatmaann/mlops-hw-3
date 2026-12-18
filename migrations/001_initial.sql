CREATE SCHEMA rag;
CREATE SCHEMA domain;

CREATE TABLE rag.documents (
    document_id text NOT NULL,
    version integer NOT NULL CHECK (version > 0),
    title text NOT NULL CHECK (length(trim(title)) > 0),
    text text NOT NULL CHECK (length(trim(text)) > 0),
    scope text NOT NULL CHECK (scope IN ('public', 'tenant', 'operator')),
    tenant_id text,
    status text NOT NULL CHECK (status IN ('current', 'obsolete')),
    source_kind text NOT NULL,
    PRIMARY KEY (document_id, version),
    CHECK ((scope = 'public' AND tenant_id IS NULL) OR
           (scope <> 'public' AND tenant_id IS NOT NULL))
);

CREATE UNIQUE INDEX one_current_document ON rag.documents (document_id)
    WHERE status = 'current';

CREATE TABLE domain.accounts (
    tenant_id text PRIMARY KEY,
    name text NOT NULL,
    plan text NOT NULL,
    region text NOT NULL,
    storage_used_gib numeric NOT NULL CHECK (storage_used_gib >= 0),
    storage_limit_gib numeric NOT NULL CHECK (storage_limit_gib >= 0)
);

CREATE TABLE domain.identities (
    user_id text PRIMARY KEY,
    tenant_id text NOT NULL REFERENCES domain.accounts (tenant_id),
    role text NOT NULL CHECK (role IN ('user', 'operator')),
    UNIQUE (user_id, tenant_id)
);

CREATE TABLE domain.service_statuses (
    service_id text NOT NULL,
    region text NOT NULL,
    status text NOT NULL,
    incident_id text,
    description text NOT NULL,
    PRIMARY KEY (service_id, region)
);

CREATE TABLE domain.tickets (
    ticket_id text PRIMARY KEY,
    user_id text NOT NULL,
    tenant_id text NOT NULL,
    service_id text NOT NULL,
    subject text NOT NULL,
    description text NOT NULL,
    priority text NOT NULL,
    status text NOT NULL,
    FOREIGN KEY (user_id, tenant_id)
        REFERENCES domain.identities (user_id, tenant_id)
);

GRANT USAGE ON SCHEMA rag TO nimbus_agent;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA rag TO nimbus_agent;
GRANT USAGE ON SCHEMA domain TO nimbus_domain;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA domain TO nimbus_domain;
