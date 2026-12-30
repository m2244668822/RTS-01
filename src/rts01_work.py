"""Coordinate bounded local, Codex, GitHub Actions and configured agent jobs."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import secrets
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator
from uuid import uuid4

from . import rts01_work_providers as providers

_NAME = re.compile(r"[a-z][a-z0-9_-]{0,47}")
_JOB = re.compile(r"job-[0-9a-f]{32}")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY, parent_id TEXT UNIQUE, project TEXT NOT NULL,
    revision TEXT NOT NULL, profile TEXT NOT NULL, goal TEXT NOT NULL,
    requested_provider TEXT NOT NULL, state TEXT NOT NULL, attempt_id TEXT,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS attempts (
    attempt_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, provider TEXT NOT NULL,
    owner TEXT NOT NULL, token TEXT NOT NULL, heartbeat_at REAL NOT NULL,
    expires_at REAL NOT NULL, state TEXT NOT NULL, external_json TEXT
);
CREATE TABLE IF NOT EXISTS events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL,
    attempt_id TEXT, kind TEXT NOT NULL, data_json TEXT NOT NULL, recorded_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS events_job ON events(job_id, event_id);
CREATE TABLE IF NOT EXISTS results (
    job_id TEXT PRIMARY KEY, attempt_id TEXT NOT NULL, revision INTEGER NOT NULL,
    payload_json TEXT NOT NULL, sha256 TEXT NOT NULL
);
"""
_EVENTS = {
    "queued", "claimed", "lease_resumed", "execution_started", "workspace_ready",
    "agent_started", "agent_completed", "validation_started", "validation_finished",
    "dispatch_intent", "github_run_found", "artifact_ready", "execution_completed",
    "result_published", "verified", "failed", "blocked", "lease_expired", "successor_created",
}


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _path(state: Path) -> Path:
    return state / "work.sqlite3"


@contextmanager
def database(state: Path, *, create: bool = False) -> Iterator[sqlite3.Connection]:
    path = _path(state)
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(path, timeout=10)
    else:
        db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=rw", uri=True, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        if create:
            db.executescript(_SCHEMA)
        with db:
            yield db
    finally:
        db.close()


@contextmanager
def transaction(state: Path) -> Iterator[sqlite3.Connection]:
    with database(state) as db:
        db.execute("BEGIN IMMEDIATE")
        yield db


def event(db: sqlite3.Connection, job: str, attempt: str | None, kind: str, data: dict) -> None:
    if kind not in _EVENTS:
        raise ValueError("invalid event")
    db.execute(
        "INSERT INTO events(job_id,attempt_id,kind,data_json,recorded_at) VALUES(?,?,?,?,?)",
        (job, attempt, kind, canonical(data), time.time()),
    )


def load_config(path: Path) -> dict[str, Any]:
    config = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(config, dict) or not isinstance(config.get("projects"), dict):
        raise ValueError("invalid configuration")
    for name, project in config["projects"].items():
        if not _NAME.fullmatch(name) or not isinstance(project, dict) or not project.get("path"):
            raise ValueError("invalid project")
        project["path"] = str((path.resolve().parent / project["path"]).resolve())
    agents = config.setdefault("agents", {})
    if not isinstance(agents, dict):
        raise ValueError("invalid agents")
    for name, agent in agents.items():
        argv = agent.get("argv") if isinstance(agent, dict) else None
        if (
            not _NAME.fullmatch(name) or not isinstance(argv, list) or not argv
            or not all(isinstance(part, str) and part for part in argv)
            or not Path(argv[0]).is_absolute()
            or not isinstance(agent.get("pass_env", []), list)
            or not all(isinstance(key, str) and re.fullmatch(r"[A-Z_][A-Z0-9_]*", key)
                       for key in agent.get("pass_env", []))
        ):
            raise ValueError("invalid agent")
    if "ollama" in config:
        ollama = config["ollama"]
        if (not isinstance(ollama, dict) or not isinstance(ollama.get("model"), str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,119}", ollama["model"])
                or "cloud" in ollama["model"].lower()
                or type(ollama.get("port", 11434)) is not int
                or not 1 <= ollama.get("port", 11434) <= 65535):
            raise ValueError("invalid ollama configuration")
    return config


def supports(provider: str, profile: str, config: dict[str, Any]) -> bool:
    if provider in ("local", "github-actions"):
        return profile == "test"
    if provider in ("codex", "codex-structured") or (provider == "ollama" and isinstance(config.get("ollama"), dict)):
        return profile == "edit-test"
    return (
        provider.startswith("agent:") and provider[6:] in config["agents"]
        and profile == "edit-test"
    )


def configured_provider(provider: str, config: dict[str, Any]) -> bool:
    return (provider in ("local", "github-actions", "codex", "codex-structured")
            or (provider == "ollama" and isinstance(config.get("ollama"), dict))
            or (provider.startswith("agent:") and provider[6:] in config["agents"]))


def submit(
    state: Path, config: dict[str, Any], project: str, revision: str, profile: str,
    goal: str, provider: str = "any",
) -> str:
    if project not in config["projects"] or profile not in ("test", "edit-test"):
        raise ValueError("invalid project or profile")
    if not isinstance(goal, str) or len(goal) > 2000 or (profile == "edit-test" and not goal.strip()):
        raise ValueError("invalid goal")
    if provider != "any" and not supports(provider, profile, config):
        raise ValueError("provider cannot handle profile")
    if revision != "HEAD" and not providers.SHA.fullmatch(revision):
        raise ValueError("revision must be HEAD or a full commit SHA")
    path = Path(config["projects"][project]["path"])
    raw = providers._git(path, ["rev-parse", "--verify", f"{revision}^{{commit}}"], lambda: None)
    sha = raw.decode("ascii").strip()
    if not providers.SHA.fullmatch(sha):
        raise ValueError("invalid commit")
    job = f"job-{uuid4().hex}"
    with database(state, create=True) as db:
        db.execute(
            """INSERT INTO jobs VALUES(?,NULL,?,?,?,?,?,'queued',NULL,?)""",
            (job, project, sha, profile, goal, provider, time.time()),
        )
        event(db, job, None, "queued", {"profile": profile, "provider": provider})
    return job


class ClaimConflict(Exception):
    pass


def _claim(
    state: Path, config: dict[str, Any], provider: str, ttl: float,
    job_id: str | None = None, resume: bool = False,
) -> dict[str, Any] | None:
    if not 6 <= ttl <= 300:
        raise ValueError("lease must be between 6 and 300 seconds")
    if job_id is not None and not _JOB.fullmatch(job_id):
        raise ValueError("invalid job")
    with transaction(state) as db:
        if resume:
            row = db.execute(
                """SELECT j.*, a.external_json FROM jobs j JOIN attempts a
                   ON a.attempt_id=j.attempt_id WHERE j.job_id=? AND j.state='blocked'
                   AND a.provider='github-actions'""", (job_id,)
            ).fetchone()
            if not row or not row["external_json"] or provider != "github-actions":
                raise ClaimConflict("job cannot be resumed")
        else:
            rows = db.execute(
                """SELECT * FROM jobs WHERE state='queued'
                   AND (requested_provider='any' OR requested_provider=?)
                   AND (? IS NULL OR job_id=?) ORDER BY rowid""",
                (provider, job_id, job_id),
            ).fetchall()
            row = next((r for r in rows if r["project"] in config["projects"]
                        and supports(provider, r["profile"], config)), None)
            if row is None:
                if job_id is not None:
                    raise ClaimConflict("job cannot be claimed")
                return None
        job = dict(row)
        if job["project"] not in config["projects"] or not supports(provider, job["profile"], config):
            raise ClaimConflict("provider is not configured for this job")
        now, token, owner = time.time(), secrets.token_hex(32), f"worker-{uuid4().hex}"
        if resume:
            attempt = job["attempt_id"]
            db.execute(
                """UPDATE attempts SET owner=?,token=?,heartbeat_at=?,expires_at=?,state='running'
                   WHERE attempt_id=? AND state='blocked'""",
                (owner, token, now, now + ttl, attempt),
            )
            external = json.loads(job["external_json"])
            kind = "lease_resumed"
        else:
            attempt, external, kind = f"attempt-{uuid4().hex}", None, "claimed"
            db.execute(
                """INSERT INTO attempts VALUES(?,?,?,?,?,?,?,'running',NULL)""",
                (attempt, job["job_id"], provider, owner, token, now, now + ttl),
            )
        db.execute("UPDATE jobs SET state='running',attempt_id=? WHERE job_id=?",
                   (attempt, job["job_id"]))
        event(db, job["job_id"], attempt, kind, {"provider": provider, "owner": owner})
    return {**job, "attempt_id": attempt, "provider": provider, "token": token,
            "owner": owner, "ttl": ttl, "external": external}


def _guard(db: sqlite3.Connection, claim: dict[str, Any]) -> sqlite3.Row:
    row = db.execute(
        """SELECT a.*,j.state AS job_state,j.attempt_id AS current_attempt
           FROM attempts a JOIN jobs j ON j.job_id=a.job_id WHERE a.attempt_id=?""",
        (claim["attempt_id"],),
    ).fetchone()
    now = time.time()
    if not row or (
        row["job_id"] != claim["job_id"] or row["token"] != claim["token"]
        or row["owner"] != claim["owner"] or row["state"] != "running"
        or row["job_state"] != "running" or row["current_attempt"] != claim["attempt_id"]
        or not row["heartbeat_at"] <= now < row["expires_at"]
    ):
        raise providers.LeaseLost()
    return row


class Heartbeat:
    def __init__(self, state: Path, claim: dict[str, Any]):
        self.state, self.claim = state, claim
        self.stop, self.lost = threading.Event(), threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True)

    def _loop(self) -> None:
        while not self.stop.wait(self.claim["ttl"] / 3):
            try:
                with transaction(self.state) as db:
                    row = _guard(db, self.claim)
                    now = time.time()
                    db.execute(
                        "UPDATE attempts SET heartbeat_at=?,expires_at=? WHERE attempt_id=?",
                        (now, now + self.claim["ttl"], self.claim["attempt_id"]),
                    )
                    if time.time() >= row["expires_at"]:
                        raise providers.LeaseLost()
            except Exception:
                self.lost.set()
                return

    def check(self) -> None:
        if self.lost.is_set():
            raise providers.LeaseLost()

    def close(self) -> None:
        self.stop.set()
        self.thread.join()


def checkpoint(state: Path, claim: dict[str, Any], kind: str, data: dict[str, Any]) -> None:
    with transaction(state) as db:
        _guard(db, claim)
        if kind in ("dispatch_intent", "github_run_found"):
            db.execute("UPDATE attempts SET external_json=? WHERE attempt_id=?",
                       (canonical(data), claim["attempt_id"]))
            claim["external"] = data
        event(db, claim["job_id"], claim["attempt_id"], kind, data)
        _guard(db, claim)


def _finish(state: Path, claim: dict[str, Any], status: str, data: dict[str, Any]) -> dict:
    with transaction(state) as db:
        row = _guard(db, claim)
        if status == "verified":
            payload = canonical(data)
            digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
            db.execute("INSERT INTO results VALUES(?,?,1,?,?)",
                       (claim["job_id"], claim["attempt_id"], payload, digest))
            event(db, claim["job_id"], claim["attempt_id"], "result_published",
                  {"sha256": digest, "revision": 1})
            event(db, claim["job_id"], claim["attempt_id"], "verified", {})
        else:
            digest = None
            event(db, claim["job_id"], claim["attempt_id"], status, data)
        db.execute("UPDATE jobs SET state=? WHERE job_id=?", (status, claim["job_id"]))
        db.execute("UPDATE attempts SET state=? WHERE attempt_id=?", (status, claim["attempt_id"]))
        if time.time() >= row["expires_at"]:
            raise providers.LeaseLost()
    return {"job_id": claim["job_id"], "attempt_id": claim["attempt_id"],
            "status": status, **({"sha256": digest} if digest else data)}


def execute(state: Path, config: dict[str, Any], claim: dict[str, Any]) -> dict:
    heartbeat = Heartbeat(state, claim)
    heartbeat.thread.start()
    check = lambda kind, data: checkpoint(state, claim, kind, data)
    ctx = {
        "project": config["projects"][claim["project"]], "revision": claim["revision"],
        "profile": claim["profile"], "goal": claim["goal"],
        "run_dir": str((state / "runs" / claim["attempt_id"]).resolve()),
    }
    try:
        check("execution_started", {"provider": claim["provider"]})
        if claim["provider"] == "github-actions":
            evidence = providers.github_actions(ctx, heartbeat.check, check, claim["external"])
        else:
            evidence = providers.local_or_agent(
                ctx, claim["provider"], config, heartbeat.check, check
            )
        check("execution_completed", {})
        result = {
            "schema": "rts01.work.result.v1", "job_id": claim["job_id"],
            "attempt_id": claim["attempt_id"], "project": claim["project"],
            "revision": claim["revision"], "profile": claim["profile"],
            "provider": claim["provider"], "evidence": evidence,
        }
        heartbeat.check()
        return _finish(state, claim, "verified", result)
    except providers.LeaseLost:
        return {"job_id": claim["job_id"], "status": "blocked", "code": "LEASE_LOST"}
    except providers.ProviderError as error:
        try:
            return _finish(state, claim, "blocked" if error.blocked else "failed", {"code": error.code})
        except providers.LeaseLost:
            return {"job_id": claim["job_id"], "status": "blocked", "code": "LEASE_LOST"}
    except Exception:
        try:
            return _finish(state, claim, "failed", {"code": "INTERNAL_ERROR"})
        except providers.LeaseLost:
            return {"job_id": claim["job_id"], "status": "blocked", "code": "LEASE_LOST"}
    finally:
        heartbeat.close()


def run_one(
    state: Path, config: dict[str, Any], provider: str, ttl: float = 30,
    job_id: str | None = None, resume: bool = False,
) -> dict:
    if not configured_provider(provider, config):
        raise ValueError("provider is not configured")
    with database(state, create=True):
        pass
    claim = _claim(state, config, provider, ttl, job_id, resume)
    return execute(state, config, claim) if claim else {"status": "idle"}


def recover(state: Path, job_id: str) -> dict:
    if not _JOB.fullmatch(job_id):
        raise ValueError("invalid job")
    with transaction(state) as db:
        existing = db.execute("SELECT job_id FROM jobs WHERE parent_id=?", (job_id,)).fetchone()
        if existing:
            return {"job_id": job_id, "successor_id": existing[0], "reused": True}
        row = db.execute(
            """SELECT j.*,a.expires_at,a.external_json,a.state AS attempt_state
               FROM jobs j JOIN attempts a ON j.attempt_id=a.attempt_id WHERE j.job_id=?""",
            (job_id,),
        ).fetchone()
        now = time.time()
        if not row or row["state"] != "running" or row["attempt_state"] != "running" or row["expires_at"] > now:
            raise ClaimConflict("lease is not expired")
        attempt = row["attempt_id"]
        event(db, job_id, attempt, "lease_expired", {})
        if row["external_json"]:
            db.execute("UPDATE jobs SET state='blocked' WHERE job_id=?", (job_id,))
            db.execute("UPDATE attempts SET state='blocked' WHERE attempt_id=?", (attempt,))
            event(db, job_id, attempt, "blocked", {"code": "EXTERNAL_RECONCILE_REQUIRED"})
            return {"job_id": job_id, "status": "blocked", "code": "EXTERNAL_RECONCILE_REQUIRED"}
        db.execute("UPDATE jobs SET state='failed' WHERE job_id=?", (job_id,))
        db.execute("UPDATE attempts SET state='expired' WHERE attempt_id=?", (attempt,))
        event(db, job_id, attempt, "failed", {"code": "LEASE_EXPIRED"})
        successor = f"job-{uuid4().hex}"
        db.execute(
            """INSERT INTO jobs VALUES(?,?,?,?,?,?,?,'queued',NULL,?)""",
            (successor, job_id, row["project"], row["revision"], row["profile"],
             row["goal"], row["requested_provider"], now),
        )
        event(db, successor, None, "queued", {"profile": row["profile"], "provider": row["requested_provider"]})
        event(db, job_id, attempt, "successor_created", {"successor_id": successor})
    return {"job_id": job_id, "successor_id": successor, "reused": False}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--state", type=Path, default=Path(".rts01-work"))
    sub = parser.add_subparsers(dest="command", required=True)
    new = sub.add_parser("submit")
    new.add_argument("--project", required=True)
    new.add_argument("--revision", default="HEAD")
    new.add_argument("--profile", choices=["test", "edit-test"], required=True)
    new.add_argument("--goal", default="")
    new.add_argument("--provider", default="any")
    worker = sub.add_parser("worker")
    worker.add_argument("--provider", required=True)
    worker.add_argument("--job-id")
    worker.add_argument("--ttl", type=float, default=30)
    worker.add_argument("--watch", action="store_true")
    worker.add_argument("--poll", type=float, default=2)
    for name in ("recover", "resume"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--job-id", required=True)
        if name == "resume":
            cmd.add_argument("--ttl", type=float, default=30)
    args = parser.parse_args()
    try:
        config = load_config(args.config)
        if args.command == "submit":
            result = {"job_id": submit(args.state, config, args.project, args.revision,
                                       args.profile, args.goal, args.provider), "status": "queued"}
        elif args.command == "recover":
            result = recover(args.state, args.job_id)
        elif args.command == "resume":
            result = run_one(args.state, config, "github-actions", args.ttl, args.job_id, True)
        else:
            if not 0.2 <= args.poll <= 60 or (args.watch and args.job_id):
                raise ValueError("invalid worker options")
            while True:
                result = run_one(args.state, config, args.provider, args.ttl, args.job_id)
                if not args.watch:
                    break
                if result["status"] != "idle":
                    print(json.dumps(result, sort_keys=True), flush=True)
                else:
                    time.sleep(args.poll)
    except KeyboardInterrupt:
        return 130
    except ClaimConflict:
        result = {"status": "blocked", "code": "CLAIM_CONFLICT"}
    except (ValueError, KeyError, OSError, sqlite3.Error, providers.ProviderError):
        result = {"status": "blocked", "code": "CONFIGURATION_OR_STORAGE_ERROR"}
    print(json.dumps(result, sort_keys=True))
    return 0 if result.get("status") in ("queued", "verified", "idle") or "successor_id" in result else 1


if __name__ == "__main__":
    raise SystemExit(main())
