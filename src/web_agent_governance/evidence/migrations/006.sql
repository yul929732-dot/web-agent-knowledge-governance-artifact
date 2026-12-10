CREATE TABLE experiments (
 experiment_id TEXT PRIMARY KEY,
 created_at TEXT NOT NULL,
 protocol_json TEXT NOT NULL,
 protocol_sha256 TEXT NOT NULL,
 flow_ids_json TEXT NOT NULL
);
CREATE TABLE research_audits (
 audit_id TEXT PRIMARY KEY,
 created_at TEXT NOT NULL,
 document_json TEXT NOT NULL,
 document_sha256 TEXT NOT NULL
);
CREATE TABLE experiment_slots (
 flow_id TEXT NOT NULL REFERENCES policy_flows(flow_id),
 strategy TEXT NOT NULL,
 case_id TEXT NOT NULL,
 attempt_id TEXT NOT NULL,
 PRIMARY KEY(flow_id,strategy,case_id)
);
CREATE TABLE experiment_candidates (
 window INTEGER PRIMARY KEY,
 candidate_id TEXT NOT NULL UNIQUE,
 policy_id TEXT NOT NULL
);
PRAGMA user_version = 6;
