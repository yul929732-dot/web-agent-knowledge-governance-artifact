CREATE TABLE knowledge_decisions_v7 (
 sequence INTEGER PRIMARY KEY AUTOINCREMENT,
 decision_id TEXT NOT NULL UNIQUE,
 oku_id TEXT NOT NULL,
 candidate_id TEXT UNIQUE REFERENCES knowledge_candidates(candidate_id),
 action TEXT NOT NULL CHECK(action IN ('initialize','reject','activate','retire','rollback')),
 previous_version INTEGER,
 selected_version INTEGER,
 request_sha256 TEXT NOT NULL,
 decision_json TEXT NOT NULL,
 decision_sha256 TEXT NOT NULL,
 FOREIGN KEY(oku_id, previous_version) REFERENCES knowledge_versions(oku_id, version),
 FOREIGN KEY(oku_id, selected_version) REFERENCES knowledge_versions(oku_id, version)
);
INSERT INTO knowledge_decisions_v7 SELECT * FROM knowledge_decisions;
CREATE TABLE knowledge_active_v7 (
 oku_id TEXT PRIMARY KEY,
 version INTEGER NOT NULL,
 content_sha256 TEXT NOT NULL,
 revision INTEGER NOT NULL CHECK(revision >= 1),
 decision_id TEXT NOT NULL REFERENCES knowledge_decisions_v7(decision_id),
 FOREIGN KEY(oku_id, version) REFERENCES knowledge_versions(oku_id, version)
);
INSERT INTO knowledge_active_v7 SELECT * FROM knowledge_active;
DROP TABLE knowledge_active;
DROP TABLE knowledge_decisions;
ALTER TABLE knowledge_active_v7 RENAME TO knowledge_active;
ALTER TABLE knowledge_decisions_v7 RENAME TO knowledge_decisions;
CREATE INDEX knowledge_decision_oku ON knowledge_decisions(oku_id, sequence);
PRAGMA user_version = 7;
