"""Real Dashboard mounting + auth + SQLite behavior against a temp HERMES_HOME."""
import json
import os
import shutil
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from fixtures import accept_fixture_blackboard
# Import web_server only after the test HOME is installed; imports discover plugins.

ROOT = "/api/plugins/agent-engineering-cybernetics"


class DashboardApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cybernetics-http-test-")
        self.env = patch.dict(os.environ, {"HERMES_HOME": self.temp.name,
                                             "HERMES_KANBAN_HOME": self.temp.name,
                                             "HERMES_KANBAN_DB": "", "HERMES_KANBAN_BOARD": "",
                                             "HERMES_DASHBOARD_SESSION_TOKEN": "isolated-plugin-test",
                                             "HERMES_DISABLE_LAZY_INSTALLS": "1"})
        self.env.start()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.env.stop)
        original_connect = socket.socket.connect
        def deny_network(sock, address):
            caller = sys._getframe(1)
            # Windows asyncio's self-pipe uses a stdlib loopback socketpair.
            if caller.f_globals.get("__name__") == "socket" and caller.f_code.co_name == "_fallback_socketpair":
                return original_connect(sock, address)
            raise AssertionError("network forbidden in plugin tests")
        self.no_network = patch("socket.socket.connect", new=deny_network)
        self.no_network.start()
        self.addCleanup(self.no_network.stop)
        shutil.copytree(Path(__file__).resolve().parents[1], Path(self.temp.name) / "plugins" / "agent-engineering-cybernetics", ignore=shutil.ignore_patterns("tests", "__pycache__"))
        skill = Path(self.temp.name) / "skills" / "agent-engineering-cybernetics"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: agent-engineering-cybernetics\ndescription: Isolated plugin fixture\n---\nFixture only, no external actions.\n", encoding="utf-8")
        (Path(self.temp.name) / "config.yaml").write_text("plugins:\n  enabled:\n    - agent-engineering-cybernetics\n", encoding="utf-8")
        global web_server
        from hermes_cli import web_server
        web_server._dashboard_plugins_cache = None
        self.client = TestClient(web_server.app)
        self.headers = {"X-Hermes-Session-Token": web_server._SESSION_TOKEN}

    def tearDown(self):
        self.client.close()
        registry = sys.modules.get("hermes_state_registry")
        if registry is not None:
            registry.close_all_under(self.temp.name)
        server = sys.modules.get("tui_gateway.server")
        if server is not None:
            server._db = None  # isolated websocket fixture has been closed
        web_server._dashboard_plugins_cache = None
        state_mod = sys.modules.get("hermes_agent_cybernetics_state")
        if state_mod is not None and hasattr(state_mod, "_reset_connection_for_tests"):
            state_mod._reset_connection_for_tests()  # no-op when wake module absent

    def request(self, method, path, **kwargs):
        result = self.client.request(method, ROOT + path, headers=self.headers, **kwargs)
        self.assertLess(result.status_code, 400, result.text)
        return result.json()

    def test_auth_create_confirm_restore_and_no_auto_dispatch(self):
        self.assertEqual(self.client.get(ROOT + "/session/example").status_code, 401)
        self.assertEqual(self.request("GET", "/session/safe-1")["project"], None)
        draft = self.request("POST", "/projects", json={"session_id": "safe-1"})["project"]
        self.assertEqual(draft["status"], "draft")
        prepared = self.request("POST", "/projects", json={"session_id": "safe-1", "goal": "试验目标"})["project"]
        self.assertEqual(prepared["status"], "awaiting_confirmation")
        confirmation = self.request("POST", f"/projects/{draft['id']}/state", json={
            "target": "running", "charter": "验收主干", "expected_version": 1,
        })["project"]
        self.assertEqual(confirmation["status"], "running")
        self.assertIsNone(confirmation.get("cron_job_id"))
        restored = self.request("GET", "/session/safe-1")["project"]
        self.assertEqual(restored["id"], draft["id"])
        self.assertEqual(restored["charter"], "验收主干")
        paused = self.request("POST", f"/projects/{draft['id']}/state", json={"target": "paused", "expected_version": confirmation["version"]})["project"]
        self.assertEqual(paused["status"], "paused")
        bad = self.client.post(ROOT + f"/projects/{draft['id']}/state", json={"target": "running", "expected_version": 1}, headers=self.headers)
        self.assertEqual(bad.status_code, 409)  # stale versions cannot overwrite

    def test_question_notice_is_fixed_recipient_and_deduplicated_without_real_send(self):
        from unittest.mock import MagicMock
        draft = self.request("POST", "/projects", json={"session_id": "notify-1"})["project"]
        fake_response = MagicMock()
        fake_response.__enter__.return_value.read.return_value = json.dumps({"errCode": 1}).encode()
        with patch("urllib.request.urlopen", return_value=fake_response) as send:
            result = self.request("POST", f"/projects/{draft['id']}/questions", json={"body": "请确认关键事项", "notify": True})
        self.assertEqual(result["notification"], "hook_accepted")
        self.assertEqual(result["project"]["questions"][0]["delivery_state"], "hook_accepted")
        self.assertEqual(send.call_count, 1)
        request = send.call_args.args[0]
        payload = json.loads(request.data)
        self.assertEqual(payload["wxid"], "demo-recipient")
        self.assertIn("请确认关键事项", payload["msg"])
        self.assertEqual(request.full_url, "http://127.0.0.1:18088/api/send_text_msg")


    def test_question_default_is_local_only_without_network(self):
        draft = self.request("POST", "/projects", json={"session_id": "local-question"})["project"]
        with patch("urllib.request.urlopen") as send:
            result = self.request("POST", f"/projects/{draft['id']}/questions", json={"body": "只登记，不外发"})
        self.assertEqual(result["notification"], "local_only")
        send.assert_not_called()

    def test_branch_evidence_end_to_end_without_board(self):
        project=self.request("POST","/projects",json={"session_id":"acceptance-api","goal":"验收目标"})["project"]
        pid=project["id"]
        self.request("POST",f"/projects/{pid}/state",json={"target":"running","charter":"主干"})
        accept_fixture_blackboard(sys.modules["hermes_agent_cybernetics_state"],pid,self.temp.name)
        bad=self.client.post(ROOT+f"/projects/{pid}/tasks",headers=self.headers,json={"task_id":"t_12345678"})
        self.assertEqual(bad.status_code,405)  # removed POST route; GET project router matches this path
        artifact,report=Path(self.temp.name)/"artifact.txt",Path(self.temp.name)/"review.txt"
        artifact.write_text("real artifact",encoding="utf-8")
        report.write_text("separate independent review",encoding="utf-8")
        bad=self.client.post(ROOT+f"/projects/{pid}/evidence",headers=self.headers,json={"branch_id":"unknown","artifact_path":str(artifact),"producer":"worker","summary":"交付"})
        self.assertEqual(bad.status_code,409)
        registered=self.request("POST",f"/projects/{pid}/evidence",json={"branch_id":"fixture","artifact_path":str(artifact),"producer":"worker","summary":"交付"})["project"]
        self.assertFalse(self.request("GET",f"/projects/{pid}/completion-check")["ready"])
        eid=registered["evidence"][-1]["id"]
        self.request("POST",f"/projects/{pid}/evidence/{eid}/verify",json={"verifier":"reviewer","report_path":str(report),"summary":"已核对"})
        self.assertEqual(self.request("GET",f"/projects/{pid}/progress")["evidence_summary"],{"total":1,"verified":1})
        self.assertTrue(self.request("GET",f"/projects/{pid}/completion-check")["ready"])
        self.assertEqual(self.request("POST",f"/projects/{pid}/state",json={"target":"completed"})["project"]["status"],"completed")

    def test_gateway_creates_real_session_and_skill_dispatches(self):
        token = web_server._SESSION_TOKEN
        with self.client.websocket_connect(f"/api/ws?token={token}") as ws:
            ws.receive_json()  # gateway.ready
            ws.send_json({"jsonrpc": "2.0", "id": 41, "method": "session.create", "params": {"source": "remote"}})
            while True:
                reply = ws.receive_json()
                if reply.get("id") == 41:
                    break
            self.assertNotIn("error", reply, reply)
            session = reply["result"]
            self.assertTrue(session.get("stored_session_id"))
            draft = self.request("POST", "/projects", json={"session_id": session["stored_session_id"]})["project"]
            self.assertEqual(self.request("GET", f"/session/{session['stored_session_id']}")["project"]["id"], draft["id"])
            ws.send_json({"jsonrpc": "2.0", "id": 42, "method": "command.dispatch", "params": {"session_id": session["session_id"], "name": "agent-engineering-cybernetics", "arg": ""}})
            while True:
                reply = ws.receive_json()
                if reply.get("id") == 42:
                    break
            self.assertNotIn("error", reply, reply)
            self.assertEqual(reply["result"]["type"], "skill")
            ws.send_json({"jsonrpc": "2.0", "id": 43, "method": "session.close", "params": {"session_id": session["session_id"]}})
            while True:
                reply = ws.receive_json()
                if reply.get("id") == 43:
                    break
            self.assertNotIn("error", reply, reply)


if __name__ == "__main__":
    unittest.main()
