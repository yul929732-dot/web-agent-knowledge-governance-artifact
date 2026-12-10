CREATE TABLE knowledge_versions (
 oku_id TEXT NOT NULL,
 version INTEGER NOT NULL CHECK(version >= 1),
 registered_at TEXT NOT NULL,
 knowledge_json TEXT NOT NULL,
 knowledge_sha256 TEXT NOT NULL,
 PRIMARY KEY(oku_id, version)
);
CREATE TABLE knowledge_candidates (
 candidate_id TEXT PRIMARY KEY,
 oku_id TEXT NOT NULL,
 source_version INTEGER NOT NULL,
 pair_id TEXT REFERENCES pairs(pair_id),
 created_at TEXT NOT NULL,
 proposal_json TEXT NOT NULL,
 proposal_sha256 TEXT NOT NULL,
 FOREIGN KEY(oku_id, source_version) REFERENCES knowledge_versions(oku_id, version)
);
CREATE INDEX knowledge_candidate_oku ON knowledge_candidates(oku_id, candidate_id);
CREATE TABLE knowledge_decisions (
 sequence INTEGER PRIMARY KEY AUTOINCREMENT,
 decision_id TEXT NOT NULL UNIQUE,
 oku_id TEXT NOT NULL,
 candidate_id TEXT UNIQUE REFERENCES knowledge_candidates(candidate_id),
 action TEXT NOT NULL CHECK(action IN ('initialize','reject','activate','rollback')),
 previous_version INTEGER,
 selected_version INTEGER,
 request_sha256 TEXT NOT NULL,
 decision_json TEXT NOT NULL,
 decision_sha256 TEXT NOT NULL,
 FOREIGN KEY(oku_id, previous_version) REFERENCES knowledge_versions(oku_id, version),
 FOREIGN KEY(oku_id, selected_version) REFERENCES knowledge_versions(oku_id, version)
);
CREATE INDEX knowledge_decision_oku ON knowledge_decisions(oku_id, sequence);
CREATE TABLE knowledge_active (
 oku_id TEXT PRIMARY KEY,
 version INTEGER NOT NULL,
 content_sha256 TEXT NOT NULL,
 revision INTEGER NOT NULL CHECK(revision >= 1),
 decision_id TEXT NOT NULL REFERENCES knowledge_decisions(decision_id),
 FOREIGN KEY(oku_id, version) REFERENCES knowledge_versions(oku_id, version)
);
PRAGMA user_version = 4;
