PRAGMA user_version = 1;
CREATE TABLE IF NOT EXISTS jobs (
 run_id TEXT PRIMARY KEY, attempt_id TEXT, source TEXT NOT NULL, status TEXT NOT NULL,
 phase TEXT NOT NULL, created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT,
 cancel_requested_at TEXT, owner TEXT, row_version INTEGER NOT NULL DEFAULT 0,
 idempotency_key TEXT UNIQUE, payload_sha TEXT, submission_sha TEXT, config_sha TEXT,
 run_dir TEXT NOT NULL, result_status TEXT, result_reason TEXT,
 integrity TEXT NOT NULL DEFAULT 'unverified', publication_sha TEXT
);
CREATE TABLE IF NOT EXISTS workers (
 owner TEXT PRIMARY KEY, pid INTEGER NOT NULL, create_time REAL NOT NULL,
 heartbeat_at TEXT NOT NULL, state TEXT NOT NULL, allow_api INTEGER NOT NULL,
 reason TEXT
);
CREATE TABLE IF NOT EXISTS lifecycle (
 seq INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL REFERENCES jobs(run_id),
 time TEXT NOT NULL, status TEXT NOT NULL, phase TEXT NOT NULL, reason TEXT
);
