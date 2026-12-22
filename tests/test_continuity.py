"""Actual local wake store and public recovery interfaces, never live HOME/model."""
import argparse
import contextlib
from datetime import datetime, timedelta
import importlib.util
import io
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    candidate = importlib.util.find_spec("tui_gateway.session_wake")
    session_wake = None
    if candidate is not None:
        from tui_gateway import session_wake as native_store
        session_wake = native_store
except ImportError:
    session_wake = None
import test_blackboard
import test_api

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("cybernetics_continuity", ROOT / "state.py")
state = importlib.util.module_from_spec(spec)
spec.loader.exec_module(state)


@unittest.skipIf(session_wake is None, "current Hermes runtime has no native same-session wake module; capability-gap test runs separately")
class ContinuityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cybernetics-continuity-")
        self.env = patch.dict(os.environ, {"HERMES_HOME": self.temp.name})
        self.env.start()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.env.stop)
        # LIFO: resets must run before the temp HOME is deleted (Windows file locks).
        self.addCleanup(session_wake._reset_connection_for_tests)
        self.addCleanup(state._reset_connection_for_tests)
        # NOTE: `with sqlite3.connect(...)` commits but does NOT close; the leaked
        # handle keeps state.db locked on Windows and breaks tempdir cleanup.
        with contextlib.closing(sqlite3.connect(Path(self.temp.name) / "state.db")) as db:
            db.execute("CREATE TABLE sessions(id TEXT PRIMARY KEY, source TEXT, model TEXT, title TEXT)")
            db.execute("INSERT INTO sessions(id, source, model, title) VALUES('persisted-test-session','tui','test','fixture')")
            db.commit()
        self.project = state.create("persisted-test-session", "持续推进直到验收")
        self.project = state.transition(self.project["id"], "running", charter="已授权主干")
        self.pid = self.project["id"]
        board = test_blackboard.BlackboardTests.board(self)
        for branch in board["branches"]:
            branch.update(status="waiting", resume_when="worker交付", next_action="独立验收交付")
        state.checkpoint(self.pid, board, expected_version=self.project["version"], note="隔离等待契约")

    def wake(self):
        self.assertTrue(callable(getattr(state, "ensure_wake", None)), "缺少真实有界接续入口")
        return state.ensure_wake(self.pid, minutes=10)

    def test_real_wake_is_bounded_idempotent_and_recovery_prompt_persisted(self):
        result = self.wake()
        job = session_wake.get(result["wake"]["id"])
        self.assertEqual(job["session_id"], self.project["session_id"])
        self.assertIn("recover", job["prompt"])
        self.assertIn(self.pid, job["prompt"])
        self.assertIn(self.project["last_run_id"], job["prompt"])
        self.assertFalse(job["repeat"]["infinite"])
        self.assertLessEqual(job["repeat"]["times"], 60)
        self.assertFalse(result["execution_verified"])
        self.assertEqual(self.wake()["wake"]["id"], job["id"])
        self.assertEqual(len(session_wake.list()), 1)
        # No backend running in this sandbox: a queued row alone is insufficient.
        self.assertEqual(state.recover(self.pid)["continuation"]["action"], "REPAIR_CONTINUITY")
        session_wake.mark_backend_alive()  # actual local heartbeat, not a model run
        self.assertEqual(state.recover(self.pid)["continuation"]["action"], "WAIT_WITH_RESUME")

    def test_claimed_current_turn_waits_and_stale_claim_needs_repair(self):
        session_wake._test_force_due(self.wake()["wake"]["id"],
                                     (datetime.now().astimezone() - timedelta(minutes=1)).isoformat())
        claimed = session_wake.claim_due()
        job = next(j for j in claimed if self.pid in j["prompt"])
        self.assertEqual(session_wake.get(job["id"])["state"], "claimed")
        session_wake.mark_backend_alive()
        for _ in range(2):
            decision = state.recover(self.pid)["continuation"]
            self.assertEqual(decision["action"], "WAIT_WITH_RESUME")
            self.assertTrue(decision["may_end_turn"])
        self.assertEqual(state.ensure_wake(self.pid)["wake"]["id"], job["id"])
        session_wake.complete(job["id"], job["claim_token"])
        self.assertEqual(state.recover(self.pid)["continuation"]["action"], "WAIT_WITH_RESUME")
        stale = self.wake()["wake"]
        with contextlib.closing(sqlite3.connect(session_wake.db_path())) as db:
            db.execute("UPDATE session_wakes SET state='claimed',claim_token='stale-token' WHERE id=?", (stale["id"],))
            db.commit()
        self.assertEqual(state.recover(self.pid)["continuation"]["action"], "REPAIR_CONTINUITY")

    def test_crash_between_create_and_attach_is_found_and_cancelled_by_pause(self):
        marker = f"[cybernetics:{self.pid}:{self.project['last_run_id']}]\n"
        job = session_wake.create(self.project["session_id"], marker + "mid-attach crash fixture", "every 10m", 2)
        self.assertNotIn(job["id"], state.get(self.pid)["wake_ids"])
        found = state.recover(self.pid)["wakes"]
        self.assertEqual([w["id"] for w in found], [job["id"]])
        self.assertFalse(found[0].get("attached", True))
        state.transition(self.pid, "paused")
        self.assertEqual(session_wake.get(job["id"])["state"], "cancelled")
        self.assertEqual(state.get(self.pid)["status"], "paused")

    def test_pause_cleans_only_own_wakes_and_resume_needs_explicit_wake(self):
        job = self.wake()["wake"]
        foreign = session_wake.create("persisted-test-session", "unrelated-test-job", "every 10m", 2)
        state.transition(self.pid, "paused")
        self.assertEqual(session_wake.get(job["id"])["state"], "cancelled")
        self.assertEqual(session_wake.get(foreign["id"])["state"], "pending")
        state.transition(self.pid, "running")
        self.assertEqual(state.recover(self.pid)["continuation"]["action"], "REPAIR_CONTINUITY")
        self.assertNotEqual(self.wake()["wake"]["id"], job["id"])

    def test_expiry_cleans_owned_wake_and_retains_checkpoint(self):
        job = self.wake()["wake"]
        with state._connect() as con:
            con.execute("UPDATE projects SET deadline_at=1 WHERE id=?", (self.pid,))
        recovered = state.recover(self.pid)
        self.assertEqual(recovered["continuation"]["action"], "WINDOW_EXPIRED")
        self.assertEqual(session_wake.get(job["id"])["state"], "cancelled")
        self.assertEqual(len(recovered["project"]["blackboard"]["branches"]), 2)

    def test_unknown_session_and_unconfirmed_project_cannot_schedule(self):
        self.assertTrue(callable(getattr(state, "ensure_wake", None)))
        p = state.create("not-persisted", "目标")
        with self.assertRaises(state.StateError):
            state.ensure_wake(p["id"], minutes=10)
        state.transition(p["id"], "running", charter="主干")
        with self.assertRaises(state.StateError):
            state.ensure_wake(p["id"], minutes=10)
        self.assertEqual(session_wake.list(), [])

    def test_cli_checkpoint_recover_and_renew_are_registered(self):
        import sys
        package = "cybernetics_cli_continuity_test"
        s = importlib.util.spec_from_file_location(package, ROOT / "__init__.py", submodule_search_locations=[str(ROOT)])
        cli = importlib.util.module_from_spec(s)
        sys.modules[package] = cli
        s.loader.exec_module(cli)
        parser = argparse.ArgumentParser()
        cli._setup(parser)
        for operation in ("recover", "checkpoint", "renew", "wake", "cancel-wakes"):
            choices = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction)).choices
            self.assertIn(operation, choices)
        args = parser.parse_args(["recover", self.pid])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(cli._run(args), 0)
        self.assertEqual(json.loads(output.getvalue())["project"]["id"], self.pid)


class RecoveryApiTests(unittest.TestCase):
    setUp = test_api.DashboardApiTests.setUp
    tearDown = test_api.DashboardApiTests.tearDown
    request = test_api.DashboardApiTests.request

    def test_http_checkpoint_conflict_recover_and_completion_gate(self):
        from test_api import ROOT as API_ROOT
        p = self.request("POST", "/projects", json={"session_id": "api-recovery", "goal": "本地主支线"})["project"]
        p = self.request("POST", f"/projects/{p['id']}/state", json={"target": "running", "charter": "授权主干"})["project"]
        payload = {"blackboard": test_blackboard.BlackboardTests.board(self), "expected_version": p["version"], "note": "API真实写回"}
        saved = self.request("POST", f"/projects/{p['id']}/checkpoint", json=payload)["project"]
        recovered = self.request("GET", f"/projects/{p['id']}/recover")
        self.assertEqual(recovered["project"]["version"], saved["version"])
        self.assertFalse(recovered["continuation"]["may_end_turn"])
        self.assertEqual(recovered["continuation"]["action"], "CONTINUE")
        stale = self.client.post(API_ROOT + f"/projects/{p['id']}/checkpoint", headers=self.headers, json=payload)
        self.assertEqual(stale.status_code, 409)
        denied = self.client.post(API_ROOT + f"/projects/{p['id']}/state", headers=self.headers, json={"target": "completed"})
        self.assertEqual(denied.status_code, 409)
        for name in ("BLACKBOARD.md", "checkpoint.json", "events.jsonl"):
            self.assertTrue((Path(saved["blackboard_dir"]) / name).is_file())


if __name__ == "__main__":
    unittest.main()
