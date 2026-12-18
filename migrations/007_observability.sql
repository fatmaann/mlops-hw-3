ALTER TABLE agent.requests ADD COLUMN root_span_id text;
ALTER TABLE agent.requests ADD COLUMN received_at timestamptz;
ALTER TABLE agent.requests ADD COLUMN first_emitted_at timestamptz;
ALTER TABLE agent.requests ADD COLUMN http_finished_at timestamptz;
ALTER TABLE agent.embedding_calls ADD COLUMN request_id text;
ALTER TABLE agent.embedding_calls ADD COLUMN namespace text;
CREATE INDEX embedding_request ON agent.embedding_calls (namespace,request_id);
