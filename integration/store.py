"""Local durable ledger for the bounded, synthetic RTS-01 fixture."""
import hashlib
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")

def digest(payload):
    return hashlib.sha256(payload).hexdigest()

@contextmanager
def connect(path):
    db = sqlite3.connect(path, timeout=30)
    db.execute("PRAGMA foreign_keys=ON")
    try:
        with db:
            yield db
    finally:
        db.close()

class Store:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.local = self.root / "ledger.sqlite"
        self.mirror = self.root / "mirror.sqlite"
        with connect(self.local) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY, owner TEXT, status TEXT NOT NULL,
                    result_hash TEXT);
                CREATE TABLE IF NOT EXISTS contracts (
                    run_id TEXT PRIMARY KEY REFERENCES runs(id),
                    hash TEXT NOT NULL, payload BLOB NOT NULL);
                CREATE TABLE IF NOT EXISTS claims (
                    run_id TEXT PRIMARY KEY REFERENCES runs(id), owner TEXT NOT NULL,
                    capability TEXT NOT NULL, auth_class TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS evaluations (
                    run_id TEXT PRIMARY KEY REFERENCES runs(id),
                    result_hash TEXT NOT NULL, scorer TEXT NOT NULL, version TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS objects (
                    hash TEXT PRIMARY KEY, payload BLOB NOT NULL);
                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL,
                    stage TEXT NOT NULL);
            """)
        with connect(self.mirror) as db:
            db.execute("CREATE TABLE IF NOT EXISTS publications "
                       "(run_id TEXT PRIMARY KEY, hash TEXT NOT NULL, payload BLOB NOT NULL)")

    def event(self, run_id, stage):
        with connect(self.local) as db:
            db.execute("INSERT INTO events(run_id, stage) VALUES (?, ?)", (run_id, stage))

    def enqueue(self, run_id):
        payload = canonical(fixture_contract(run_id))
        key = digest(payload)
        with connect(self.local) as db:
            db.execute("INSERT OR IGNORE INTO runs(id, status) VALUES (?, 'queued')", (run_id,))
            db.execute("INSERT OR IGNORE INTO contracts VALUES (?, ?, ?)", (run_id, key, payload))
            if db.execute("SELECT hash, payload FROM contracts WHERE run_id=?", (run_id,)).fetchone() != (key, payload):
                raise ValueError("contract conflict")
        return fixture_contract(run_id)

    def contract(self, db, run_id):
        row = db.execute("SELECT hash, payload FROM contracts WHERE run_id=?", (run_id,)).fetchone()
        if not row or digest(row[1]) != row[0] or json.loads(row[1]) != fixture_contract(run_id):
            raise ValueError("missing or invalid task contract")
        return json.loads(row[1])

    def claim(self, run_id, owner, *, capabilities=("fixture.transform",), auth_class="none"):
        with connect(self.local) as db:
            contract = self.contract(db, run_id)
            if contract["operation"] not in capabilities or contract["auth_class"] != auth_class:
                raise ValueError("incompatible executor")
            db.execute("UPDATE runs SET owner=?, status='running' "
                       "WHERE id=? AND status='queued' AND owner IS NULL", (owner, run_id))
            row = db.execute("SELECT owner, status FROM runs WHERE id=?", (run_id,)).fetchone()
            if row != (owner, "running") and row != (owner, "done"):
                raise ValueError("claim conflict")
            db.execute("INSERT OR IGNORE INTO claims VALUES (?, ?, ?, ?)",
                       (run_id, owner, contract["operation"], auth_class))
            claim = db.execute("SELECT owner, capability, auth_class FROM claims WHERE run_id=?",
                               (run_id,)).fetchone()
            if claim != (owner, contract["operation"], auth_class):
                raise ValueError("claim evidence conflict")

    def publish(self, run_id, owner, result):
        if result != expected(run_id, owner):
            raise ValueError("unexpected result")
        payload = canonical(result)
        key = digest(payload)
        with connect(self.local) as db:
            row = db.execute("SELECT owner, status, result_hash FROM runs WHERE id=?", (run_id,)).fetchone()
            if not row or row[0] != owner or row[1] not in ("running", "done"):
                raise ValueError("not owned")
            if row[2] is not None and row[2] != key:
                raise ValueError("publication conflict")
            db.execute("INSERT OR IGNORE INTO objects(hash, payload) VALUES (?, ?)", (key, payload))
            if db.execute("SELECT payload FROM objects WHERE hash=?", (key,)).fetchone()[0] != payload:
                raise ValueError("content collision")
            changed = db.execute("UPDATE runs SET result_hash=? WHERE id=? AND owner=? "
                                 "AND (result_hash IS NULL OR result_hash=?)",
                                 (key, run_id, owner, key)).rowcount
            if changed != 1:
                raise ValueError("publication conflict")
        # Separate commit permits recovery between local and mirror writes.
        with connect(self.mirror) as db:
            db.execute("INSERT OR IGNORE INTO publications VALUES (?, ?, ?)", (run_id, key, payload))
            if db.execute("SELECT hash, payload FROM publications WHERE run_id=?", (run_id,)).fetchone() != (key, payload):
                raise ValueError("mirror conflict")
        return key

    def verify(self, run_id, owner):
        with connect(self.local) as db:
            row = db.execute("SELECT owner, status, result_hash FROM runs WHERE id=?", (run_id,)).fetchone()
            if not row or row[0] != owner or row[1] not in ("running", "done") or not row[2]:
                raise ValueError("missing publication")
            contract = self.contract(db, run_id)
            claim = db.execute("SELECT owner, capability, auth_class FROM claims WHERE run_id=?",
                               (run_id,)).fetchone()
            if claim != (owner, contract["operation"], contract["auth_class"]):
                raise ValueError("missing or mismatched claim evidence")
            key = row[2]
            if row[1] == "done":
                evaluation = db.execute("SELECT result_hash, scorer, version FROM evaluations WHERE run_id=?",
                                        (run_id,)).fetchone()
                if not evaluation or evaluation[0] != key or evaluation[1] != "inspect-ai.fixture.v1" or not evaluation[2]:
                    raise ValueError("missing completion evidence")
            obj = db.execute("SELECT payload FROM objects WHERE hash=?", (key,)).fetchone()
        with connect(self.mirror) as db:
            mirror = db.execute("SELECT hash, payload FROM publications WHERE run_id=?", (run_id,)).fetchone()
        if not obj or not mirror or mirror != (key, obj[0]) or digest(obj[0]) != key:
            raise ValueError("readback mismatch")
        result = json.loads(obj[0])
        if result != expected(run_id, owner):
            raise ValueError("unexpected result")
        return {"run_id": run_id, "task_id": contract["task_id"],
                "correlation_id": contract["correlation_id"], "owner": owner, "sha256": key,
                "scope": "synthetic-local-mirror", "status": "verified"}

    def complete(self, run_id, owner, evaluation):
        receipt = self.verify(run_id, owner)
        if (set(evaluation) != {"scorer", "version", "sha256", "passed"}
                or evaluation["scorer"] != "inspect-ai.fixture.v1"
                or evaluation["sha256"] != receipt["sha256"] or evaluation["passed"] is not True
                or not isinstance(evaluation["version"], str) or not 0 < len(evaluation["version"]) <= 64):
            raise ValueError("invalid evaluation evidence")
        with connect(self.local) as db:
            record = (receipt["sha256"], evaluation["scorer"], evaluation["version"])
            db.execute("INSERT OR IGNORE INTO evaluations VALUES (?, ?, ?, ?)", (run_id, *record))
            actual = db.execute("SELECT result_hash, scorer, version FROM evaluations WHERE run_id=?",
                                (run_id,)).fetchone()
            if actual != record:
                raise ValueError("evaluation conflict")
            changed = db.execute("UPDATE runs SET status='done' WHERE id=? AND owner=? "
                                 "AND result_hash=? AND status IN ('running', 'done')",
                                 (run_id, owner, receipt["sha256"])).rowcount
            if changed != 1:
                raise ValueError("completion conflict")
        return receipt

def fixture_contract(run_id):
    return {"schema": "rts01.task.v1", "task_id": "fixture-" + run_id,
            "correlation_id": "corr-" + run_id, "operation": "fixture.transform",
            "route": "synthetic", "profile": "fixture-v1", "auth_class": "none"}

def expected(run_id, owner):
    contract = fixture_contract(run_id)
    return {"schema": "rts01.synthetic.v2", "run_id": run_id, "owner": owner,
            "task_id": contract["task_id"], "correlation_id": contract["correlation_id"],
            "operation": "fixture.transform", "output": {"value": "RTS-01", "transformed": True}}

def owner_for(run_id):
    return "workflow-" + run_id
