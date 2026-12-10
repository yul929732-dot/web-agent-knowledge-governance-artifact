CREATE TABLE research_comparisons (
 sequence INTEGER PRIMARY KEY AUTOINCREMENT,
 comparison_id TEXT NOT NULL UNIQUE,
 created_at TEXT NOT NULL,
 request_json TEXT NOT NULL,
 request_sha256 TEXT NOT NULL,
 result_json TEXT NOT NULL,
 result_sha256 TEXT NOT NULL
);
CREATE TABLE candidate_validations (
 sequence INTEGER PRIMARY KEY AUTOINCREMENT,
 validation_id TEXT NOT NULL UNIQUE,
 candidate_id TEXT NOT NULL REFERENCES knowledge_candidates(candidate_id),
 created_at TEXT NOT NULL,
 comparison_ids_json TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('passed','failed','insufficient_evidence')),
 receipt_json TEXT NOT NULL,
 receipt_sha256 TEXT NOT NULL
);
CREATE INDEX candidate_validation_candidate ON candidate_validations(candidate_id, sequence);
CREATE TABLE research_policy_decisions (
 sequence INTEGER PRIMARY KEY AUTOINCREMENT,
 policy_id TEXT NOT NULL UNIQUE,
 created_at TEXT NOT NULL,
 request_json TEXT NOT NULL,
 request_sha256 TEXT NOT NULL,
 result_json TEXT NOT NULL,
 result_sha256 TEXT NOT NULL
);
CREATE TABLE policy_flows (
 flow_id TEXT PRIMARY KEY,
 created_at TEXT NOT NULL,
 plan_json TEXT NOT NULL,
 plan_sha256 TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('ready','running','interrupted','completed','blocked'))
);
CREATE TABLE policy_flow_steps (
 sequence INTEGER PRIMARY KEY AUTOINCREMENT,
 flow_id TEXT NOT NULL REFERENCES policy_flows(flow_id),
 strategy TEXT NOT NULL CHECK(strategy IN ('no_governance','retirement_only','full_policy')),
 step_id TEXT NOT NULL,
 step_type TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('pending','completed','blocked','interrupted')),
 request_json TEXT NOT NULL,
 result_json TEXT NOT NULL,
 result_sha256 TEXT NOT NULL,
 UNIQUE(flow_id,strategy,step_id)
);
CREATE INDEX policy_flow_strategy_steps ON policy_flow_steps(flow_id,strategy,sequence);
PRAGMA user_version = 5;
