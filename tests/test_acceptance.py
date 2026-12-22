"""Controller/subagent evidence tests in an isolated HOME; no board dependency."""
import importlib.util, json, os, sqlite3, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from fixtures import accept_fixture_blackboard
from hermes_path import ensure_hermes_agent_path
from windows_temp_cleanup import cleanup_temporary_directory
ROOT=Path(__file__).resolve().parents[1]
ensure_hermes_agent_path(ROOT)
spec=importlib.util.spec_from_file_location("cyber_accept_state",ROOT/"state.py")
state=importlib.util.module_from_spec(spec); spec.loader.exec_module(state)
class AcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix="cyber-accept-")
        self.home=Path(self.temp.name)
        self.env=patch.dict(os.environ,{"HERMES_HOME":str(self.home),"HERMES_KANBAN_HOME":str(self.home/"absent"),"HERMES_KANBAN_DB":str(self.home/"absent/board.db")})
        self.env.start()
        self.addCleanup(cleanup_temporary_directory,self.temp)
        self.addCleanup(self.env.stop)
        self.addCleanup(state._reset_connection_for_tests)
        self.p=state.create("parent-session","总控与子Agent工程")
        self.p=state.transition(self.p["id"],"running",charter="确认的主干")
        self.pid=self.p["id"]
        accept_fixture_blackboard(state,self.pid,self.home)
    def file(self,name,text="real subagent result"):
        p=self.home/name;p.write_text(text,encoding="utf-8");return str(p)
    def record(self):
        p=state.record_evidence(self.pid,"fixture",artifact_path=self.file("artifact.txt"),producer="worker",summary="产物")
        return p["evidence"][-1]["id"]
    def verify(self,eid):
        return state.verify_evidence(self.pid,eid,verifier="reviewer",report_path=self.file("review.txt","independent review"),summary="已核对")
    def test_no_board_is_imported_created_or_needed(self):
        self.assertFalse(hasattr(state,"bind_task"));self.assertNotIn("kb",state.__dict__)
        self.assertEqual(state.progress(self.pid)["evidence_summary"],{"total":0,"verified":0})
        self.assertNotIn("tasks",state.progress(self.pid))
        self.assertFalse((self.home/"absent").exists())
        self.assertEqual(state.completion_check(self.pid)["mode"],"controller_subagents")
        self.assertEqual(state.transition(self.pid,"completed")["status"],"completed")
    def test_register_requires_existing_branch_and_real_file(self):
        with self.assertRaises(state.StateError):state.record_evidence(self.pid,"missing",artifact_path=self.file("other"),producer="worker",summary="x")
        with self.assertRaises(state.StateError):state.record_evidence(self.pid,"fixture",artifact_path=str(self.home/"absent"),producer="worker",summary="x")
    def test_registered_artifact_requires_independent_verification(self):
        eid=self.record()
        self.assertFalse(state.completion_check(self.pid)["ready"])
        with self.assertRaises(state.StateError):state.transition(self.pid,"completed")
        self.verify(eid)
        self.assertEqual(state.progress(self.pid)["evidence_summary"],{"total":1,"verified":1})
        self.assertEqual(state.transition(self.pid,"completed")["status"],"completed")
    def test_self_review_duplicate_file_and_stale_version_rejected(self):
        old=state.get(self.pid)["version"];eid=self.record()
        with self.assertRaises(state.StateError):state.record_evidence(self.pid,"fixture",artifact_path=self.file("later"),producer="worker",summary="x",expected_version=old)
        with self.assertRaises(state.StateError):state.verify_evidence(self.pid,eid,verifier="WORKER",report_path=self.file("self"),summary="x")
        with self.assertRaises(state.StateError):state.verify_evidence(self.pid,eid,verifier="reviewer",report_path=self.file("artifact.txt"),summary="same")
    def test_changed_report_or_baseline_invalidates(self):
        eid=self.record();self.verify(eid);self.file("review.txt","changed report")
        self.assertFalse(state.completion_check(self.pid)["ready"])
        self.verify(eid)
        p=state.get(self.pid);board=p["blackboard"];board["baseline"]="v2";board["acceptance"][0]["baseline"]="v2"
        state.checkpoint(self.pid,board,expected_version=p["version"],note="基线变化")
        self.assertFalse(state.completion_check(self.pid)["ready"])
    def test_legacy_columns_remain_auditable_but_not_live(self):
        with state._connect() as con:
            con.execute("ALTER TABLE projects ADD COLUMN task_ids_json TEXT NOT NULL DEFAULT '[]'")
            con.execute("ALTER TABLE projects ADD COLUMN task_bindings_json TEXT NOT NULL DEFAULT '[]'")
            con.execute("UPDATE projects SET task_ids_json=? WHERE id=?",(json.dumps(["t_12345678"]),self.pid))
        self.assertNotIn("task_ids",state.get(self.pid));self.assertNotIn("tasks",state.progress(self.pid))
        with sqlite3.connect(state._path()) as con:
            self.assertEqual(json.loads(con.execute("SELECT task_ids_json FROM projects WHERE id=?",(self.pid,)).fetchone()[0]),["t_12345678"])
            con.execute("ALTER TABLE projects DROP COLUMN legacy_migration_required")
        self.assertTrue(state.get(self.pid)["legacy_migration_required"])
        self.assertFalse(state.completion_check(self.pid)["ready"])
    def test_old_binding_evidence_is_not_new_verified_evidence(self):
        eid=self.record();p=state.get(self.pid);old=p["evidence"][0];old.pop("branch_id");old["binding"]={"board":"old","task_id":"t_12345678"}
        with state._connect() as con:con.execute("UPDATE projects SET evidence_json=? WHERE id=?",(json.dumps([old]),self.pid))
        with self.assertRaises(state.StateError):self.verify(eid)
        self.assertEqual(state.progress(self.pid)["evidence_summary"],{"total":0,"verified":0})
        self.assertFalse(state.completion_check(self.pid)["ready"])
        self.assertTrue(state.completion_check(self.pid)["warnings"])
        with self.assertRaises(state.StateError):state.transition(self.pid,"completed")
        fresh=self.record()
        self.assertFalse(state.completion_check(self.pid)["ready"])
        self.verify(fresh)
        self.assertFalse(state.completion_check(self.pid)["ready"])
        p=state.get(self.pid);board=p["blackboard"]
        board["acceptance"][0]["evidence"].append(fresh)
        state.checkpoint(self.pid,board,expected_version=p["version"],note="关联新核验证据")
        self.assertTrue(state.completion_check(self.pid)["ready"])
    def test_legacy_references_must_be_replaced_even_after_fresh_review(self):
        old_id=self.record()
        p=state.get(self.pid);old=p["evidence"][0];old.pop("branch_id")
        with state._connect() as con:con.execute("UPDATE projects SET evidence_json=? WHERE id=?",(json.dumps([old]),self.pid))
        p=state.get(self.pid);board=p["blackboard"]
        board["acceptance"][0]["evidence"].append(old_id)
        state.checkpoint(self.pid,board,expected_version=p["version"],note="历史引用")
        new_id=self.record();self.verify(new_id)
        self.assertFalse(state.completion_check(self.pid)["ready"])
        self.assertTrue(any("历史看板证据" in str(item) for item in state.completion_check(self.pid)["blockers"]))
        p=state.get(self.pid);board=p["blackboard"]
        board["acceptance"][0]["evidence"].remove(old_id)
        board["acceptance"][0]["evidence"].append(new_id)
        state.checkpoint(self.pid,board,expected_version=p["version"],note="迁移历史证据引用")
        self.assertTrue(state.completion_check(self.pid)["ready"])
    def test_old_binding_without_old_evidence_needs_new_linked_review(self):
        with sqlite3.connect(state._path()) as con:
            con.execute("ALTER TABLE projects ADD COLUMN task_bindings_json TEXT NOT NULL DEFAULT '[]'")
            con.execute("UPDATE projects SET task_bindings_json=? WHERE id=?",(json.dumps([{"task_id":"t_legacy","board":"old"}]),self.pid))
            # Simulate a database created before the migration marker existed.
            if "legacy_migration_required" in {r[1] for r in con.execute("PRAGMA table_info(projects)")}:
                con.execute("ALTER TABLE projects DROP COLUMN legacy_migration_required")
        self.assertFalse(state.completion_check(self.pid)["ready"])
        with self.assertRaises(state.StateError):state.transition(self.pid,"completed")
        eid=self.record();self.verify(eid)
        self.assertFalse(state.completion_check(self.pid)["ready"])
        p=state.get(self.pid);board=p["blackboard"]
        board["acceptance"][0]["evidence"].append(eid)
        state.checkpoint(self.pid,board,expected_version=p["version"],note="关联新证据")
        self.assertTrue(state.completion_check(self.pid)["ready"])
if __name__=="__main__":unittest.main()
