CREATE TABLE pairs (
 pair_id TEXT PRIMARY KEY,
 imported_at TEXT NOT NULL,
 control_run_id TEXT NOT NULL,
 treatment_run_id TEXT,
 result_json BLOB NOT NULL,
 provenance_json BLOB NOT NULL,
 result_sha256 TEXT NOT NULL,
 provenance_sha256 TEXT NOT NULL
);
CREATE INDEX pairs_control_run ON pairs(control_run_id, pair_id);
CREATE INDEX pairs_treatment_run ON pairs(treatment_run_id, pair_id);
PRAGMA user_version = 3;
