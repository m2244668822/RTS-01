import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from src import rts01_work as work
from src import rts01_work_providers as providers
from src.rts01_work_audit import audit


class WorkIntegrationTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.project = self.root / "project"
        self.project.mkdir()
        (self.project / "tests").mkdir()
        (self.project / "greeting.py").write_text(
            "def greet():\n    return 'hi'\n", encoding="utf-8"
        )
        (self.project / "tests" / "test_greeting.py").write_text(
            "import unittest\nfrom greeting import greet\n"
            "class GreetingTest(unittest.TestCase):\n"
            "    def test_greet(self):\n        self.assertIn(greet(), ('hi', 'hello'))\n",
            encoding="utf-8",
        )
        self.git("init")
        self.git("add", ".")
        self.git("-c", "user.name=RTS Test", "-c", "user.email=test@example.invalid",
                 "commit", "-m", "fixture")
        self.state = self.root / "state"
        agent = self.root / "agent.py"
        agent.write_text(
            "import json, pathlib, sys\n"
            "request=json.load(sys.stdin)\n"
            "assert request['protocol']=='rts01.agent.v1'\n"
            "pathlib.Path('greeting.py').write_text(\"def greet():\\n    return 'hello'\\n\", encoding='utf-8')\n"
            "print(json.dumps({'protocol':'rts01.agent.v1','status':'completed'}))\n",
            encoding="utf-8",
        )
        self.config = {
            "projects": {"demo": {"path": str(self.project),
                                  "github_repo": "example/demo", "workflow_ref": "main"}},
            "agents": {"example": {"argv": [sys.executable, str(agent)]}},
        }

    def git(self, *args):
        return subprocess.run(
            ["git", *args], cwd=self.project, capture_output=True, check=True,
            encoding="utf-8", errors="replace",
        ).stdout.strip()

    def submit(self, profile="test", provider="any"):
        return work.submit(self.state, self.config, "demo", "HEAD", profile,
                           "Update the greeting" if profile == "edit-test" else "", provider)

    def test_local_real_tests_and_independent_audit(self):
        job = self.submit()
        result = work.run_one(self.state, self.config, "local", job_id=job)
        self.assertEqual(result["status"], "verified")
        receipt = audit(self.state, job)
        self.assertEqual(receipt["audit_status"], "PASS")
        self.assertEqual(audit(self.state, job, receipt["receipt_sha256"])["audit_status"], "PASS")
        self.assertEqual(audit(self.state, job, "0" * 64)["code"], "RECEIPT_MISMATCH")

    def test_configured_agent_edits_isolated_worktree_and_patch_is_audited(self):
        job = self.submit("edit-test", "agent:example")
        result = work.run_one(self.state, self.config, "agent:example", job_id=job)
        self.assertEqual(result["status"], "verified", result)
        self.assertIn("'hi'", (self.project / "greeting.py").read_text(encoding="utf-8"))
        receipt = audit(self.state, job)
        self.assertEqual(receipt["audit_status"], "PASS", receipt)
        with work.database(self.state) as db:
            attempt = db.execute("SELECT attempt_id FROM jobs WHERE job_id=?", (job,)).fetchone()[0]
        patch_path = self.state / "runs" / attempt / "changes.patch"
        self.assertIn(b"hello", patch_path.read_bytes())
        patch_path.write_bytes(b"changed")
        self.assertEqual(audit(self.state, job)["code"], "PATCH_DIGEST_MISMATCH")

    def test_codex_adapter_uses_json_and_independent_tests(self):
        job = self.submit("edit-test", "codex")
        command = providers.command
        executable = providers.executable
        calls = []

        def fake_codex(argv, cwd, alive, **kwargs):
            if "exec" in argv and "--json" in argv:
                calls.append(argv)
                kwargs["on_start"]()
                (cwd / "greeting.py").write_text(
                    "def greet():\n    return 'hello'\n", encoding="utf-8"
                )
                return providers.CommandResult(0, b'{"type":"turn.completed"}\n', b"")
            return command(argv, cwd, alive, **kwargs)

        with (
            patch.object(
                providers, "executable",
                side_effect=lambda name, *args: sys.executable if name == "codex"
                else executable(name, *args),
            ),
            patch.object(providers, "command", side_effect=fake_codex),
        ):
            result = work.run_one(self.state, self.config, "codex", job_id=job)
        self.assertEqual(result["status"], "verified", result)
        self.assertIn("workspace-write", calls[0])
        self.assertEqual(audit(self.state, job)["audit_status"], "PASS", audit(self.state, job))

    def test_ollama_adapter_only_edits_allowlisted_files(self):
        self.config["ollama"] = {"model": "qwen2.5:3b"}
        self.config["projects"]["demo"]["context_files"] = ["greeting.py"]
        job = self.submit("edit-test", "ollama")
        command = providers.command

        def fake_bridge(argv, cwd, alive, **kwargs):
            if any(str(arg).endswith("rts01_ollama_client.py") for arg in argv):
                request = json.loads(kwargs["stdin"])
                self.assertEqual(set(request["files"]), {"greeting.py"})
                kwargs["on_start"]()
                response = {"changes": [{"path": "greeting.py",
                                          "content": "def greet():\n    return 'hello'\n"}]}
                return providers.CommandResult(0, json.dumps(response).encode(), b"")
            return command(argv, cwd, alive, **kwargs)

        with patch.object(providers, "command", side_effect=fake_bridge):
            result = work.run_one(self.state, self.config, "ollama", job_id=job)
        self.assertEqual(result["status"], "verified", result)
        self.assertIn("'hi'", (self.project / "greeting.py").read_text(encoding="utf-8"))
        self.assertEqual(audit(self.state, job)["audit_status"], "PASS")

    def test_codex_structured_applies_only_validated_response(self):
        self.config["projects"]["demo"]["context_files"] = ["greeting.py"]
        job = self.submit("edit-test", "codex-structured")
        command, executable = providers.command, providers.executable

        def fake_codex(argv, cwd, alive, **kwargs):
            if "exec" in argv and "--output-schema" in argv:
                self.assertIn("read-only", argv)
                kwargs["on_start"]()
                changes = {"changes": [{"path": "greeting.py",
                                        "content": "def greet():\n    return 'hello'\n"}]}
                events = [
                    {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(changes)}},
                    {"type": "turn.completed"},
                ]
                return providers.CommandResult(0, "\n".join(map(json.dumps, events)).encode(), b"")
            return command(argv, cwd, alive, **kwargs)

        with (
            patch.object(providers, "executable", side_effect=lambda name, *args:
                         sys.executable if name == "codex" else executable(name, *args)),
            patch.object(providers, "command", side_effect=fake_codex),
        ):
            result = work.run_one(self.state, self.config, "codex-structured", job_id=job)
        self.assertEqual(result["status"], "verified", result)
        self.assertIn("'hi'", (self.project / "greeting.py").read_text(encoding="utf-8"))
        self.assertEqual(audit(self.state, job)["audit_status"], "PASS")

    def test_ollama_rejects_unapproved_path_and_remote_bridge(self):
        from src import rts01_ollama_client as bridge

        self.config["ollama"] = {"model": "qwen2.5:3b"}
        self.config["projects"]["demo"]["context_files"] = ["../outside.py"]
        job = self.submit("edit-test", "ollama")
        result = work.run_one(self.state, self.config, "ollama", job_id=job)
        self.assertEqual((result["status"], result["code"]), ("blocked", "OLLAMA_CONTEXT_INVALID"))
        request = {"model": "qwen2.5:3b", "port": 11434, "goal": "test", "files": {}}
        with patch.object(bridge, "post", return_value={"remote_model": "remote"}) as post:
            with patch.object(bridge.sys, "stdin") as stdin:
                stdin.buffer.read.return_value = json.dumps(request).encode()
                self.assertEqual(bridge.main(), 1)
            self.assertEqual(post.call_count, 1)

    def test_unknown_worker_rejected_and_empty_queue_initializes(self):
        with self.assertRaises(ValueError):
            work.run_one(self.state, self.config, "unknown")
        self.assertEqual(work.run_one(self.state, self.config, "local"), {"status": "idle"})

    def test_generated_bytecode_is_not_a_successful_edit(self):
        workspace = self.root / "patch-workspace"
        self.git("worktree", "add", "--detach", str(workspace), "HEAD")
        cache = workspace / "__pycache__"
        cache.mkdir()
        (cache / "generated.pyc").write_bytes(b"generated")
        revision = self.git("rev-parse", "HEAD")
        with self.assertRaises(providers.ProviderError) as error:
            providers._patch(workspace, self.root, revision, lambda: None)
        self.assertEqual(error.exception.code, "NO_CHANGES")

    def test_two_cli_workers_claim_a_job_only_once(self):
        config_path = self.root / "config.json"
        config_path.write_text(json.dumps(self.config), encoding="utf-8")
        base = [sys.executable, "-m", "src.rts01_work", "--config", str(config_path),
                "--state", str(self.state)]
        repository = Path(__file__).resolve().parents[1]
        submitted = subprocess.run(
            [*base, "submit", "--project", "demo", "--profile", "test", "--provider", "local"],
            cwd=repository, capture_output=True, text=True, encoding="utf-8", check=True,
        )
        job = json.loads(submitted.stdout)["job_id"]
        workers = [subprocess.Popen(
            [*base, "worker", "--provider", "local"], cwd=repository,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        ) for _ in range(2)]
        try:
            results = []
            for worker in workers:
                output, errors = worker.communicate(timeout=45)
                self.assertEqual(worker.returncode, 0, errors + output)
                results.append(json.loads(output))
        finally:
            for worker in workers:
                if worker.poll() is None:
                    worker.kill()
                    worker.communicate()
        self.assertEqual(sorted(result["status"] for result in results), ["idle", "verified"])
        self.assertEqual(audit(self.state, job)["audit_status"], "PASS")

    def test_watch_worker_processes_a_queued_job_and_stays_running(self):
        job = self.submit("test", "local")
        config_path = self.root / "config.json"
        config_path.write_text(json.dumps(self.config), encoding="utf-8")
        repository = Path(__file__).resolve().parents[1]
        worker = subprocess.Popen(
            [sys.executable, "-m", "src.rts01_work", "--config", str(config_path),
             "--state", str(self.state), "worker", "--provider", "local", "--watch",
             "--poll", "0.2"], cwd=repository, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            deadline = time.monotonic() + 45
            while time.monotonic() < deadline and worker.poll() is None:
                with work.database(self.state) as db:
                    status = db.execute("SELECT state FROM jobs WHERE job_id=?", (job,)).fetchone()[0]
                if status in ("verified", "failed", "blocked"):
                    break
                time.sleep(0.1)
            self.assertIsNone(worker.poll())
            self.assertEqual(audit(self.state, job)["audit_status"], "PASS")
        finally:
            if worker.poll() is None:
                worker.terminate()
            worker.communicate(timeout=10)

    def test_github_dispatch_and_resume_never_dispatch_twice(self):
        job = self.submit("test", "github-actions")
        calls = []
        workflow_sha = "a" * 40
        revision = self.git("rev-parse", "HEAD")

        def github(args, cwd, alive, **kwargs):
            calls.append(args)
            if args[0] == "api":
                return (workflow_sha if "main" in args[1] else revision).encode()
            if args[:2] == ["workflow", "run"]:
                return b""
            if args[:2] == ["run", "list"]:
                with work.database(self.state) as db:
                    external = json.loads(db.execute(
                        "SELECT external_json FROM attempts WHERE job_id=?", (job,)
                    ).fetchone()[0])
                return json.dumps([{
                    "databaseId": 123, "headSha": workflow_sha,
                    "displayTitle": f"rts01-{external['nonce']}-{revision}",
                }]).encode()
            if args[:2] == ["run", "view"]:
                with work.database(self.state) as db:
                    external = json.loads(db.execute(
                        "SELECT external_json FROM attempts WHERE job_id=?", (job,)
                    ).fetchone()[0])
                return json.dumps({
                    "databaseId": 123, "headSha": workflow_sha, "event": "workflow_dispatch",
                    "displayTitle": f"rts01-{external['nonce']}-{revision}",
                    "status": "completed", "conclusion": "success",
                    "jobs": [{"name": "rts01-tests", "conclusion": "success", "steps": [
                        {"name": "Verify tested revision", "conclusion": "success"},
                        {"name": "Run bounded Python tests", "conclusion": "success"},
                    ]}],
                }).encode()
            self.fail("unexpected GitHub call")

        with patch.object(providers, "_gh", side_effect=github):
            result = work.run_one(self.state, self.config, "github-actions", job_id=job)
        self.assertEqual(result["status"], "verified", result)
        self.assertEqual(sum(args[:2] == ["workflow", "run"] for args in calls), 1)
        self.assertEqual(audit(self.state, job)["audit_status"], "PASS", audit(self.state, job))

    def test_uncertain_dispatch_blocks_then_resumes_without_redispatch(self):
        job = self.submit("test", "github-actions")
        revision = self.git("rev-parse", "HEAD")
        workflow_sha = "b" * 40
        dispatches = []

        def uncertain(args, cwd, alive, **kwargs):
            if args[0] == "api":
                return (workflow_sha if "main" in args[1] else revision).encode()
            if args[:2] == ["workflow", "run"]:
                dispatches.append(args)
                raise providers.ProviderError("GITHUB_CLI_FAILED", True)
            self.fail("unexpected GitHub call")

        with patch.object(providers, "_gh", side_effect=uncertain):
            result = work.run_one(self.state, self.config, "github-actions", job_id=job)
        self.assertEqual((result["status"], result["code"]), ("blocked", "DISPATCH_UNCONFIRMED"))
        with work.database(self.state) as db:
            external = json.loads(db.execute(
                "SELECT external_json FROM attempts WHERE job_id=?", (job,)
            ).fetchone()[0])

        def resumed(args, cwd, alive, **kwargs):
            if args[:2] == ["run", "list"]:
                return json.dumps([{"databaseId": 321, "headSha": workflow_sha,
                                    "displayTitle": f"rts01-{external['nonce']}-{revision}"}]).encode()
            if args[:2] == ["run", "view"]:
                return json.dumps({
                    "databaseId": 321, "headSha": workflow_sha, "event": "workflow_dispatch",
                    "displayTitle": f"rts01-{external['nonce']}-{revision}",
                    "status": "completed", "conclusion": "success",
                    "jobs": [{"name": "rts01-tests", "conclusion": "success", "steps": [
                        {"name": "Verify tested revision", "conclusion": "success"},
                        {"name": "Run bounded Python tests", "conclusion": "success"},
                    ]}],
                }).encode()
            self.fail("resume must not dispatch")

        with patch.object(providers, "_gh", side_effect=resumed):
            result = work.run_one(self.state, self.config, "github-actions", job_id=job, resume=True)
        self.assertEqual(result["status"], "verified", result)
        self.assertEqual(len(dispatches), 1)
        self.assertEqual(audit(self.state, job)["audit_status"], "PASS")

    def test_expired_local_claim_creates_one_successor_and_fences_old_worker(self):
        job = self.submit()
        claim = work._claim(self.state, self.config, "local", 6, job)
        with patch.object(work.time, "time", return_value=time.time() + 10):
            recovered = work.recover(self.state, job)
        self.assertEqual(work.recover(self.state, job)["successor_id"], recovered["successor_id"])
        with self.assertRaises(providers.LeaseLost):
            work.checkpoint(self.state, claim, "execution_started", {})
        result = work.run_one(self.state, self.config, "local", job_id=recovered["successor_id"])
        self.assertEqual(result["status"], "verified")
        self.assertEqual(audit(self.state, recovered["successor_id"])["audit_status"], "PASS")

    def test_provider_capabilities_and_empty_test_suite_are_rejected(self):
        with self.assertRaises(ValueError):
            self.submit("edit-test", "github-actions")
        (self.project / "tests" / "test_greeting.py").unlink()
        self.git("add", "-A")
        self.git("-c", "user.name=RTS Test", "-c", "user.email=test@example.invalid",
                 "commit", "-m", "empty tests")
        job = self.submit()
        result = work.run_one(self.state, self.config, "local", job_id=job)
        self.assertEqual((result["status"], result["code"]), ("failed", "TESTS_FAILED"))
        self.assertNotEqual(audit(self.state, job)["audit_status"], "PASS")

    @unittest.skipUnless(os.environ.get("RTS01_LIVE_CODEX") == "1", "opt-in live Codex")
    def test_live_codex(self):
        self.config["projects"]["demo"]["context_files"] = ["greeting.py"]
        job = work.submit(
            self.state, self.config, "demo", "HEAD", "edit-test",
            "Change greet() in greeting.py to return 'hello'. Do not change the tests.", "codex-structured",
        )
        result = work.run_one(self.state, self.config, "codex-structured", job_id=job)
        self.assertEqual(result["status"], "verified", result)
        self.assertEqual(audit(self.state, job)["audit_status"], "PASS")
        with work.database(self.state) as db:
            attempt = db.execute("SELECT attempt_id FROM jobs WHERE job_id=?", (job,)).fetchone()[0]
        self.assertIn(b"hello", (self.state / "runs" / attempt / "changes.patch").read_bytes())

    @unittest.skipUnless(os.environ.get("RTS01_LIVE_OLLAMA") == "1", "opt-in live Ollama")
    def test_live_ollama(self):
        self.config["ollama"] = {"model": "qwen2.5:3b"}
        self.config["projects"]["demo"]["context_files"] = ["greeting.py"]
        job = work.submit(
            self.state, self.config, "demo", "HEAD", "edit-test",
            "Change greet() in greeting.py to return 'hello'. Do not change the tests.", "ollama",
        )
        result = work.run_one(self.state, self.config, "ollama", job_id=job)
        self.assertEqual(result["status"], "verified", result)
        self.assertEqual(audit(self.state, job)["audit_status"], "PASS")
        with work.database(self.state) as db:
            attempt = db.execute("SELECT attempt_id FROM jobs WHERE job_id=?", (job,)).fetchone()[0]
        self.assertIn(b"hello", (self.state / "runs" / attempt / "changes.patch").read_bytes())


if __name__ == "__main__":
    unittest.main()
