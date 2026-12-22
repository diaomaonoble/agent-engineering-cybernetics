"""Persistence and anti-abandonment contracts; only temporary HERMES_HOME."""
import copy
import importlib.util
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("cybernetics_board_test", ROOT / "state.py")
state = importlib.util.module_from_spec(spec)
spec.loader.exec_module(state)


class BlackboardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cybernetics-board-")
        self.env = patch.dict(os.environ, {"HERMES_HOME": self.temp.name,
            "HERMES_KANBAN_HOME": self.temp.name, "HERMES_KANBAN_DB": "", "HERMES_KANBAN_BOARD": ""})
        self.env.start()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.env.stop)
        # LIFO: close any cached wake-store connection before the temp HOME is deleted.
        self.addCleanup(state._reset_connection_for_tests)
        self.project = state.create("recovery-session", "完成主线，不能靠压缩后的聊天记忆")
        self.project = state.transition(self.project["id"], "running", charter="主线及独立支线")
        self.pid = self.project["id"]
        self.folder = Path(self.temp.name) / "agent-engineering-cybernetics" / "projects" / self.pid

    def board(self):
        return {
            "baseline": "v1",
            "notes": "已授权范围；未知项保留，不能把计划当事实。",
            "branches": [
                {"id": "main", "kind": "main", "title": "全链主线", "status": "todo",
                 "required": True, "depends_on": [], "next_action": "执行真实验收", "evidence": []},
                {"id": "side", "kind": "side", "title": "独立采集", "status": "todo",
                 "required": True, "depends_on": [], "next_action": "采集缺口", "evidence": []},
            ],
            "acceptance": [
                {"id": "A-main", "branch_id": "main", "criterion": "同一版本全链通过",
                 "expected": "真实读回一致", "status": "NOT_RUN", "actual": "", "evidence": [],
                 "run_id": "", "baseline": "v1"},
                {"id": "A-side", "branch_id": "side", "criterion": "缺口完整",
                 "expected": "逐项有证据", "status": "NOT_RUN", "actual": "", "evidence": [],
                 "run_id": "", "baseline": "v1"},
            ],
        }

    def save(self, board, version=None, note="真实进展记录"):
        self.assertTrue(callable(getattr(state, "checkpoint", None)), "缺少持久checkpoint入口")
        return state.checkpoint(self.pid, board,
                                expected_version=version if version is not None else state.get(self.pid)["version"],
                                note=note)

    def recover(self):
        self.assertTrue(callable(getattr(state, "recover", None)), "缺少不依赖聊天的recover入口")
        return state.recover(self.pid)

    def completed_board(self):
        b = self.board()
        for branch in b["branches"]:
            branch["status"] = "done"
            branch["evidence"] = ["local://actual-results"]
        for case in b["acceptance"]:
            case.update(status="PASS", actual="独立读回一致", evidence=["local://actual-results"],
                        run_id=self.project["last_run_id"])
        return b

    def test_creation_and_state_changes_materialize_blackboard_and_journal(self):
        for name in ("BLACKBOARD.md", "checkpoint.json", "events.jsonl"):
            self.assertTrue((self.folder / name).is_file(), f"未生成{name}")
        data = json.loads((self.folder / "checkpoint.json").read_text(encoding="utf-8"))
        self.assertEqual(data["project"]["id"], self.pid)
        self.assertEqual(data["project"]["status"], "running")
        self.assertIn("完成主线", (self.folder / "BLACKBOARD.md").read_text(encoding="utf-8"))

    def test_completion_without_acceptance_is_rejected(self):
        with self.assertRaises(state.StateError):
            state.transition(self.pid, "completed")
        self.assertEqual(state.get(self.pid)["status"], "running")

    def test_blocked_main_does_not_stop_independent_side(self):
        b = self.board()
        b["branches"][0].update(status="blocked", block_kind="capability", blocker="缺目标账号",
                                 resume_when="用户提供已登录入口", evidence=["local://login-required"])
        self.save(b)
        result = self.recover()
        self.assertEqual(result["continuation"]["action"], "CONTINUE")
        self.assertEqual(result["continuation"]["runnable_branches"], ["side"])
        self.assertFalse(result["continuation"]["may_end_turn"])

    def test_no_progress_inspections_never_cancel_or_complete_work(self):
        saved = self.save(self.board())
        for _ in range(12):
            result = self.recover()
            self.assertEqual(result["continuation"]["action"], "CONTINUE")
            self.assertEqual(result["project"]["status"], "running")
        self.assertEqual(result["project"]["blackboard"]["last_progress_at"], saved["blackboard"]["last_progress_at"])
        self.assertEqual(result["project"]["version"], saved["version"])

    def test_restart_recovers_main_side_notes_and_next_actions(self):
        self.save(self.board())
        fresh_spec = importlib.util.spec_from_file_location("cybernetics_fresh", ROOT / "state.py")
        fresh = importlib.util.module_from_spec(fresh_spec)
        fresh_spec.loader.exec_module(fresh)
        result = fresh.recover(self.pid)
        self.assertEqual([b["id"] for b in result["project"]["blackboard"]["branches"]], ["main", "side"])
        self.assertEqual(result["project"]["blackboard"]["branches"][0]["next_action"], "执行真实验收")
        self.assertIn("未知项", result["project"]["blackboard"]["notes"])
        self.assertEqual(result["project"]["original_goal"], self.project["original_goal"])

    def test_pass_requires_actual_evidence_and_matching_run(self):
        for field, value in (("actual", ""), ("evidence", []), ("run_id", "another-run"), ("baseline", "old")):
            b = self.completed_board()
            b["acceptance"][0][field] = value
            with self.subTest(field=field), self.assertRaises(state.StateError):
                self.save(b)

    def test_whole_project_requires_both_branches_acceptance(self):
        b = self.completed_board()
        b["branches"][1]["status"] = "todo"
        b["acceptance"][1].update(status="NOT_RUN", actual="", evidence=[], run_id="")
        self.save(b)
        with self.assertRaises(state.StateError):
            state.transition(self.pid, "completed")
        self.save(self.completed_board())
        self.assertEqual(self.recover()["continuation"]["action"], "READY_FOR_REVIEW")
        result = state.transition(self.pid, "completed")
        self.assertEqual(result["status"], "completed")
        self.assertEqual(self.recover()["continuation"]["action"], "STOP")

    def test_stale_writer_cannot_overwrite_new_checkpoint(self):
        v = self.project["version"]
        self.save(self.board(), v)
        b = self.board()
        b["notes"] = "stale overwrite"
        with self.assertRaises(state.StateError):
            self.save(b, v)
        self.assertNotEqual(self.recover()["project"]["blackboard"]["notes"], "stale overwrite")

    def test_concurrent_writers_one_wins_without_log_duplicates(self):
        saved = self.save(self.board())
        def writer(n):
            b = self.board()
            b["notes"] = f"writer-{n}"
            try:
                state.checkpoint(self.pid, b, expected_version=saved["version"], note="并发版本测试")
                return "saved"
            except state.StateError:
                return "rejected"
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(writer, range(2)))
        self.assertCountEqual(results, ["saved", "rejected"])
        logs = [json.loads(line) for line in (self.folder / "events.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(logs), len({e["id"] for e in logs}))

    def test_recover_repairs_missing_and_corrupt_projections(self):
        self.save(self.board())
        (self.folder / "BLACKBOARD.md").unlink()
        (self.folder / "events.jsonl").write_text("corrupt partial line", encoding="utf-8")
        result = self.recover()
        self.assertEqual(result["project"]["id"], self.pid)
        self.assertTrue((self.folder / "BLACKBOARD.md").is_file())
        logs = [json.loads(line) for line in (self.folder / "events.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertTrue(logs)
        self.assertTrue(list(self.folder.glob("events.jsonl.corrupt-*")))

    def test_journal_is_append_only_on_normal_updates(self):
        self.save(self.board())
        old = (self.folder / "events.jsonl").read_bytes()
        state.add_question(self.pid, "需用户决定的事")
        state.add_question(self.pid, "另一条需用户决定的事")
        self.recover()
        new = (self.folder / "events.jsonl").read_bytes()
        self.assertTrue(new.startswith(old))
        self.assertIn(b"question", new)

    def test_missing_optional_wake_module_preserves_board_and_reports_gap(self):
        import sys
        b = self.board()
        for branch in b["branches"]:
            branch.update(status="waiting", resume_when="worker交付")
        self.save(b)
        with state._connect() as con:
            con.execute("UPDATE projects SET wake_ids_json=? WHERE id=?", (json.dumps(["unavailable-job"]), self.pid))
        with patch.dict(sys.modules, {"tui_gateway.session_wake": None}):
            result = self.recover()
            self.assertEqual(result["continuation"]["action"], "REPAIR_CONTINUITY")
            self.assertTrue(result["wakes"][0].get("error"))
            self.assertEqual(len(result["project"]["blackboard"]["branches"]), 2)
            with self.assertRaises(state.StateError):
                state.ensure_wake(self.pid)

    def test_cannot_delete_requirements_or_fake_done_by_changing_expected(self):
        self.save(self.board())
        variants = []
        b = self.board(); b["acceptance"].pop(); variants.append(b)
        b = self.board(); b["acceptance"][0]["expected"] = "降低目标"; variants.append(b)
        b = self.board(); b["branches"][0]["required"] = False; variants.append(b)
        for b in variants:
            with self.assertRaises(state.StateError):
                self.save(b)

    def test_dependency_cycle_is_rejected(self):
        b = self.board()
        b["branches"][0]["depends_on"] = ["side"]
        b["branches"][1]["depends_on"] = ["main"]
        with self.assertRaises(state.StateError):
            self.save(b)

    def test_waiting_without_resume_channel_must_repair_not_abandon(self):
        b = self.board()
        for branch in b["branches"]:
            branch.update(status="waiting", resume_when="worker交付后验收", next_action="读取交付并复核")
        self.save(b)
        decision = self.recover()["continuation"]
        self.assertEqual(decision["action"], "REPAIR_CONTINUITY")
        self.assertFalse(decision["may_end_turn"])

    def test_all_external_blockers_allow_handoff_but_not_completed(self):
        b = self.board()
        for branch in b["branches"]:
            branch.update(status="blocked", block_kind="needs_input", blocker="用户专属授权缺口",
                          resume_when="收到用户授权", evidence=["local://authorization-required"])
        self.save(b)
        decision = self.recover()["continuation"]
        self.assertEqual(decision["action"], "BLOCKED_EXTERNAL")
        self.assertTrue(decision["may_end_turn"])
        with self.assertRaises(state.StateError):
            state.transition(self.pid, "completed")

    def test_external_blocker_propagates_through_dependency_closure(self):
        b = self.board()
        b["branches"][0].update(depends_on=["side"])
        b["branches"][1].update(status="blocked", block_kind="needs_input", blocker="授权缺口",
                                 resume_when="用户授权", evidence=["local://authorization-required"])
        self.save(b)
        decision = self.recover()["continuation"]
        self.assertEqual(decision["action"], "BLOCKED_EXTERNAL")
        self.assertTrue(decision["may_end_turn"])

        b = self.board()
        b["branches"][0].update(depends_on=["side"], status="blocked", block_kind="dependency",
                                blocker="等待授权支线", resume_when="授权支线完成", evidence=["local://dependency-edge"])
        b["branches"][1].update(status="blocked", block_kind="needs_input", blocker="授权缺口",
                                 resume_when="用户授权", evidence=["local://authorization-required"])
        self.save(b, note="依赖阻塞传播契约")
        decision = self.recover()["continuation"]
        self.assertEqual(decision["action"], "BLOCKED_EXTERNAL")
        self.assertTrue(decision["may_end_turn"])

    def test_expiry_retains_unfinished_work_and_explicit_renew_keeps_question_count(self):
        self.save(self.board())
        state.add_question(self.pid, "确认取舍")
        with state._connect() as con:
            con.execute("UPDATE projects SET deadline_at=1 WHERE id=?", (self.pid,))
        r = self.recover()
        self.assertEqual(r["continuation"]["action"], "WINDOW_EXPIRED")
        self.assertEqual(len(r["project"]["blackboard"]["branches"]), 2)
        self.assertTrue(callable(getattr(state, "renew", None)), "缺少同工程显式续窗入口")
        new = state.renew(self.pid, charter="用户明确确认新窗口", expected_version=r["project"]["version"])
        self.assertEqual(new["id"], self.pid)
        self.assertEqual(new["question_count"], 1)
        self.assertNotEqual(new["last_run_id"], self.project["last_run_id"])
        self.assertEqual(new["status"], "running")


if __name__ == "__main__":
    unittest.main()
