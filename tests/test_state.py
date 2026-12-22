"""Behavioral tests for user-installed cybernetics state, isolated from live data."""
import sys
import os
import importlib.util
import tempfile
import sqlite3
import unittest
from contextlib import closing

from windows_temp_cleanup import cleanup_temporary_directory
from pathlib import Path
from unittest.mock import patch

_TEST_DIR = Path(__file__).resolve().parent
if str(_TEST_DIR) not in sys.path:
    sys.path.insert(0, str(_TEST_DIR))
from hermes_path import ensure_hermes_agent_path
ROOT = Path(__file__).resolve().parents[1]
ensure_hermes_agent_path(ROOT)
from fixtures import accept_fixture_blackboard

spec = importlib.util.spec_from_file_location("cybernetics_state_test", str(ROOT / "state.py"))
state = importlib.util.module_from_spec(spec)
spec.loader.exec_module(state)


class StateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="hermes-cybernetics-test-")
        self.env = patch.dict(os.environ, {"HERMES_HOME": self.temp.name,
                                             "HERMES_KANBAN_HOME": self.temp.name,
                                             "HERMES_KANBAN_DB": "", "HERMES_KANBAN_BOARD": ""})
        self.env.start()

    def tearDown(self):
        state._reset_connection_for_tests()
        self.env.stop()
        cleanup_temporary_directory(self.temp)

    def test_opt_in_charter_and_restart(self):
        draft = state.create("test-session")
        self.assertEqual(draft["status"], "draft")
        self.assertEqual(state.create("test-session")["id"], draft["id"])
        with self.assertRaises(state.StateError):
            state.transition(draft["id"], "running")
        prepared = state.create("test-session", "有证据的工程目标")
        self.assertEqual(prepared["status"], "awaiting_confirmation")
        self.assertEqual(prepared["original_goal"], "有证据的工程目标")
        with self.assertRaises(state.StateError):
            state.transition(draft["id"], "running")
        running = state.transition(draft["id"], "running", charter="用户确认的主干 v1", expected_version=1)
        self.assertEqual(running["deadline_at"]-running["window_started_at"],state.MAX_WINDOW_SECONDS)
        self.assertEqual(state.by_session("test-session")["status"],"running")
        paused = state.transition(draft["id"],"paused")
        self.assertEqual(state.get(draft["id"])["status"], "paused")
        self.assertEqual(paused["last_run_id"], running["last_run_id"])
        state.transition(draft["id"],"running")
        accept_fixture_blackboard(state, draft["id"], self.temp.name)
        self.assertEqual(state.transition(draft["id"],"completed")["status"], "completed")

    def test_questions_are_per_project_and_never_reset(self):
        project = state.create("q-session", "目标")
        for n in range(6):
            result = state.add_question(project["id"], f"决定 {n}")
        self.assertEqual(result["question_count"], 6)
        result = state.answer_question(project["id"], "q1", "已决定")
        self.assertEqual(result["questions"][0]["delivery_state"], "local_only")
        with self.assertRaises(state.StateError):
            state.add_question(project["id"], "第七题")

    def test_expired_window_is_not_resumable(self):
        project = state.create("deadline-session", "目标")
        state.transition(project["id"], "running", charter="主干")
        with state._connect() as con:
            con.execute("UPDATE projects SET deadline_at=1 WHERE id=?", (project["id"],))
        expired = state.get(project["id"])
        self.assertEqual(expired["status"], "expired")
        with self.assertRaises(state.StateError):
            state.transition(project["id"], "running")


    def test_progress_does_not_require_task_registry(self):
        project=state.create("child-session","目标")
        state.transition(project["id"],"running",charter="主干")
        self.assertNotIn("tasks",state.progress(project["id"]))
        self.assertNotIn("task_ids",state.get(project["id"]))
        self.assertFalse(hasattr(state,"bind_task"))

    def test_question_notification_is_once_and_delivery_state_persists(self):
        project = state.create("notice-session", "目标")
        question = state.add_question(project["id"], "需要决定的事项")
        qid = question["created_question_id"]
        self.assertEqual(state.claim_question_notification(project["id"], qid), (True, "sending"))
        state.finish_question_notification(project["id"], qid, "hook_accepted")
        self.assertEqual(state.claim_question_notification(project["id"], qid), (False, "hook_accepted"))
        self.assertEqual(state.get(project["id"])["questions"][0]["delivery_state"], "hook_accepted")


if __name__ == "__main__":
    unittest.main()
