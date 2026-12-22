"""T3 safety regressions. All SQLite/HOME state is isolated per test."""
import hashlib
import hmac
import importlib.util
import json
import multiprocessing
import os
import queue
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from windows_temp_cleanup import cleanup_temporary_directory

PLUGIN_ROOT = Path(__file__).resolve().parents[1]

def _hermes_agent_root(source: Path) -> Path:
    candidates = []
    workspace = os.environ.get("WORKSPACE_ROOT")
    if workspace:
        workspace_path = Path(workspace).resolve()
        candidates.extend((workspace_path, workspace_path / "hermes-agent", workspace_path.parent / "hermes-agent"))
    candidates.append(source.resolve().parents[2] / "hermes-agent")
    for candidate in candidates:
        if (candidate / "hermes_cli").is_dir():
            return candidate
    raise RuntimeError("Cannot locate hermes-agent; set WORKSPACE_ROOT or install beside the plugin")

def _load_policy(plugin_root: str):
    root = Path(plugin_root)
    hermes_root = _hermes_agent_root(root / "execution_policy.py")
    if str(hermes_root) not in __import__("sys").path:
        __import__("sys").path.insert(0, str(hermes_root))
    spec = importlib.util.spec_from_file_location("cybernetics_policy_child", root / "execution_policy.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

def _parallel_reservation_worker(role, project_id, pair_count, barrier, result_queue, plugin_root):
    policy = _load_policy(plugin_root)
    for index in range(pair_count):
        barrier.wait(timeout=60)
        request_id = f"same-request-{index}"
        idempotency_key = f"same-key-{index}"
        try:
            result = policy.reserve_for_request(project_id, request_id, 3.0, "metered", idempotency_key)
            result_queue.put((role, idempotency_key, True, result, ""))
        except Exception as exc:
            result_queue.put((role, idempotency_key, False, None, f"{type(exc).__name__}: {exc}"))
        barrier.wait(timeout=60)

def _reservation_replay_worker(plugin_root, project_id, result_queue):
    """Fresh spawned interpreter simulates process restart before idempotent replay."""
    policy = _load_policy(plugin_root)
    try:
        result_queue.put((True, policy.reserve_for_request(
            project_id, "restart-request", 3.0, "metered", "restart-key"), ""))
    except Exception as exc:
        result_queue.put((False, None, f"{type(exc).__name__}: {exc}"))

class BudgetSafetyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cybernetics-budget-safety-")
        self.home = Path(self.temp.name)
        self.secret = "test-only-ephemeral-key-" + ("a" * 40)
        self.env = patch.dict(os.environ, {
            "HERMES_HOME": str(self.home / "profile"),
            "HERMES_KANBAN_HOME": str(self.home / "fleet"),
            "HERMES_KANBAN_DB": "",
            "HERMES_KANBAN_BOARD": "",
            "HERMES_CYBERNETICS_AUTH_HMAC_KEY": self.secret,
            "WORKSPACE_ROOT": str(PLUGIN_ROOT),
        })
        self.env.start()
        self.policy = _load_policy(str(PLUGIN_ROOT))
        self.state = self.policy._state

    def tearDown(self):
        self.state._reset_connection_for_tests()
        self.env.stop()
        cleanup_temporary_directory(self.temp)

    def grant_token(self, project_id, cap=10.0, routes=None, *, expires_at=None, confirmation_id="test-confirmation"):
        now = int(time.time())
        routes = routes if routes is not None else {
            "metered": {"pool": "isolated-test-pool", "billing_class": "pay_per_use"}
        }
        payload = {
            "grant_id": "grant-" + hashlib.sha256((project_id + confirmation_id).encode()).hexdigest()[:20],
            "project_id": project_id,
            "confirmed_by": "isolated-test-user",
            "confirmation_id": confirmation_id,
            "source": "isolated-test-authorization",
            "version": 1,
            "issued_at": now,
            "expires_at": expires_at if expires_at is not None else now + 3600,
            "cash_cap_cny": cap,
            "routes": routes,
        }
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        signature = hmac.new(self.secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        return json.dumps({"payload": payload, "signature": signature}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    def project(self, label="project"):
        created = self.state.create("isolated-" + label, "test goal")
        self.state.transition(created["id"], "running", charter="isolated test")
        return created["id"]

    def authorize(self, project_id, cap=10.0, routes=None):
        return self.policy.set_project_authorization(project_id, self.grant_token(project_id, cap, routes))

    def test_arbitrary_authorized_source_string_never_grants_spend(self):
        project_id = self.project("forged-source")
        with self.assertRaises(self.policy.ExecutionPolicyError):
            self.policy.set_project_cash_cap(project_id, 10.0, authorized_source="made-up-authority")
        with self.assertRaises(self.policy.ExecutionPolicyError):
            self.policy.set_allowed_routes(project_id, ["metered"], authorized_source="made-up-authority")
        unchanged = self.state.get(project_id)
        self.assertIsNone(unchanged["cash_cap_cny"])
        self.assertEqual(unchanged["allowed_routes"], [])
        with self.assertRaises(self.policy.ExecutionPolicyError):
            self.policy.reserve_for_request(project_id, "r", 1.0, "metered", "k")

    def test_subcent_amount_and_cap_are_rejected_without_writes(self):
        project_id = self.project("subcent")
        self.authorize(project_id)
        with self.assertRaises(self.policy.ExecutionPolicyError):
            self.policy.reserve_for_request(project_id, "subcent", 0.001, "metered", "subcent-key")
        with self.assertRaises(self.policy.ExecutionPolicyError):
            self.policy.set_project_authorization(project_id, self.grant_token(project_id, cap=0.001))
        with self.state._connect() as con:
            self.assertEqual(con.execute("SELECT count(*) FROM reservations WHERE project_id=?", (project_id,)).fetchone()[0], 0)
            self.assertEqual(con.execute("SELECT cash_spent_cny FROM projects WHERE id=?", (project_id,)).fetchone()[0], 0.0)

    def test_signed_persistent_authorization_binds_pool_class_confirmation_and_expiry(self):
        project_id = self.project("signed-grant")
        token = self.grant_token(project_id)
        configured = self.policy.set_project_authorization(project_id, token)
        self.assertEqual(configured["cash_cap_cny"], 10.0)
        self.assertEqual(configured["allowed_routes"], ["metered"])
        with self.state._connect() as con:
            row = con.execute("SELECT grant_id,claims_json,signature,expires_at FROM project_authorizations WHERE project_id=?", (project_id,)).fetchone()
            self.assertIsNotNone(row)
            claims = json.loads(row["claims_json"])
            self.assertEqual(claims["routes"]["metered"]["pool"], "isolated-test-pool")
            self.assertEqual(claims["routes"]["metered"]["billing_class"], "pay_per_use")
            self.assertEqual(claims["confirmation_id"], "test-confirmation")
        result = self.policy.reserve_for_request(project_id, "r", 3.0, "metered", "k")
        self.assertTrue(result["reserved"])

    def test_missing_key_tampering_wrong_project_and_expired_grants_fail_closed(self):
        project_id = self.project("invalid-grants")
        with patch.dict(os.environ, {"HERMES_CYBERNETICS_AUTH_HMAC_KEY": ""}):
            with self.assertRaises(self.policy.ExecutionPolicyError):
                self.policy.set_project_authorization(project_id, self.grant_token(project_id))
        token = json.loads(self.grant_token(project_id))
        token["payload"]["cash_cap_cny"] = 999.0
        with self.assertRaises(self.policy.ExecutionPolicyError):
            self.policy.set_project_authorization(project_id, json.dumps(token))
        with self.assertRaises(self.policy.ExecutionPolicyError):
            self.policy.set_project_authorization(project_id, self.grant_token("another-project"))
        expired = self.grant_token(project_id, expires_at=int(time.time()) - 1)
        with self.assertRaises(self.policy.ExecutionPolicyError):
            self.policy.set_project_authorization(project_id, expired)
        self.assertIsNone(self.state.get(project_id)["cash_cap_cny"])

    def test_same_key_cross_process_is_unique_in_100_synchronized_pairs(self):
        pair_count = 100
        project_id = self.project("race-100-pairs")
        self.authorize(project_id, cap=300.0)

        ctx = multiprocessing.get_context("spawn")
        barrier = ctx.Barrier(2)
        result_queue = ctx.Queue()
        processes = [ctx.Process(target=_parallel_reservation_worker,
                                 args=(role, project_id, pair_count, barrier, result_queue, str(PLUGIN_ROOT)))
                     for role in ("left", "right")]
        for process in processes:
            process.start()
        expected_results = pair_count * 2
        received = []
        deadline = time.monotonic() + 180
        while len(received) < expected_results and time.monotonic() < deadline:
            try:
                received.append(result_queue.get(timeout=0.5))
            except queue.Empty:
                if all(process.exitcode is not None for process in processes):
                    break
        for process in processes:
            process.join(timeout=5)
        alive = [process for process in processes if process.is_alive()]
        for process in alive:
            process.terminate()
            process.join()
        self.assertFalse(alive, "100 synchronized cross-process pairs exceeded 180 seconds")
        for process in processes:
            self.assertEqual(process.exitcode, 0)
        self.assertEqual(len(received), expected_results, "missing child result from synchronized reservation test")

        results = {}
        for role, idempotency_key, ok, result, error in received:
            self.assertTrue(ok, error)
            results.setdefault(idempotency_key, []).append((role, result))
        expected_keys = {f"same-key-{index}" for index in range(pair_count)}
        self.assertEqual(set(results), expected_keys)
        for idempotency_key in expected_keys:
            pair = results[idempotency_key]
            self.assertEqual(len(pair), 2)
            reservation_ids = {item[1]["reservation_id"] for item in pair}
            self.assertEqual(len(reservation_ids), 1, (idempotency_key, pair))
            self.assertEqual(sorted(item[1]["idempotent_return"] for item in pair), [False, True])
        with self.state._connect() as con:
            rows = con.execute("SELECT id FROM reservations WHERE project_id=?", (project_id,)).fetchall()
            project = con.execute("SELECT cash_spent_cny FROM projects WHERE id=?", (project_id,)).fetchone()
            events = con.execute("SELECT count(*) FROM events WHERE project_id=? AND kind='cash_reserved'", (project_id,)).fetchone()[0]
        self.assertEqual(len(rows), pair_count)
        self.assertEqual(project["cash_spent_cny"], 300.0)
        self.assertEqual(events, pair_count)

    def test_parameter_conflict_and_restart_reuse_do_not_write_twice(self):
        project_id = self.project("fingerprint")
        self.authorize(project_id)
        first = self.policy.reserve_for_request(project_id, "r", 3.0, "metered", "k")
        again = self.policy.reserve_for_request(project_id, "r", 3.0, "metered", "k")
        self.assertEqual(first["reservation_id"], again["reservation_id"])
        for params in (("other-request", 3.0, "metered"), ("r", 4.0, "metered"), ("r", 3.0, "other-route")):
            with self.assertRaises(self.policy.ExecutionPolicyError):
                self.policy.reserve_for_request(project_id, params[0], params[1], params[2], "k")
        with self.state._connect() as con:
            self.assertEqual(con.execute("SELECT count(*) FROM reservations WHERE project_id=?", (project_id,)).fetchone()[0], 1)
            self.assertEqual(con.execute("SELECT count(*) FROM events WHERE project_id=? AND kind='cash_reserved'", (project_id,)).fetchone()[0], 1)

    def test_replay_after_real_process_restart_is_idempotent(self):
        project_id = self.project("restart-process")
        self.authorize(project_id)
        original = self.policy.reserve_for_request(project_id, "restart-request", 3.0, "metered", "restart-key")
        ctx = multiprocessing.get_context("spawn")
        result_queue = ctx.Queue()
        child = ctx.Process(target=_reservation_replay_worker,
                            args=(str(PLUGIN_ROOT), project_id, result_queue))
        child.start()
        child.join(timeout=60)
        if child.is_alive():
            child.terminate()
            child.join()
        self.assertEqual(child.exitcode, 0)
        ok, replay, error = result_queue.get(timeout=10)
        self.assertTrue(ok, error)
        self.assertEqual(replay["reservation_id"], original["reservation_id"])
        self.assertTrue(replay["idempotent_return"])
        with self.state._connect() as con:
            self.assertEqual(con.execute("SELECT count(*) FROM reservations WHERE project_id=? AND idempotency_key='restart-key'", (project_id,)).fetchone()[0], 1)
            self.assertEqual(con.execute("SELECT cash_spent_cny FROM projects WHERE id=?", (project_id,)).fetchone()[0], 3.0)
            self.assertEqual(con.execute("SELECT count(*) FROM events WHERE project_id=? AND kind='cash_reserved'", (project_id,)).fetchone()[0], 1)

    def test_settlement_binds_request_and_updates_one_row_one_event_atomically(self):
        project_id = self.project("settle")
        self.authorize(project_id)
        reservation = self.policy.reserve_for_request(project_id, "request-A", 6.0, "metered", "key-A")
        reservation_id = reservation["reservation_id"]
        before = self.state.get(project_id)["version"]
        with self.assertRaises(self.policy.ExecutionPolicyError):
            self.policy.settle_request(project_id, "request-A", 2.0, "confirmed", "key-A")
        with self.assertRaises(self.policy.ExecutionPolicyError):
            self.policy.settle_request(project_id, "request-A", 2.0, "confirmed", "key-A",
                                       reservation_id="wrong-reservation")
        with self.assertRaises(self.policy.ExecutionPolicyError):
            self.policy.settle_request(project_id, "FORGED", 2.0, "confirmed", "key-A",
                                       reservation_id=reservation_id)
        self.assertEqual(self.state.get(project_id)["version"], before)
        settled = self.policy.settle_request(project_id, "request-A", 2.0, "confirmed", "key-A",
                                             reservation_id=reservation_id)
        after = self.state.get(project_id)
        self.assertEqual(settled["request_id"], "request-A")
        self.assertEqual(settled["reservation_id"], reservation_id)
        self.assertEqual(settled["rowcount"], 1)
        self.assertEqual(after["version"], before + 1)
        with self.state._connect() as con:
            rows = con.execute("SELECT request_id,settled,actual_cost_cny,version FROM reservations WHERE project_id=? AND idempotency_key='key-A'", (project_id,)).fetchall()
            events = con.execute("SELECT detail FROM events WHERE project_id=? AND kind='cash_settled'", (project_id,)).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(tuple(rows[0]), ("request-A", 1, 2.0, 2))
        self.assertEqual(len(events), 1)
        self.assertEqual(json.loads(events[0]["detail"])["request_id"], "request-A")
        with self.assertRaises(self.policy.ExecutionPolicyError):
            self.policy.settle_request(project_id, "request-A", 2.0, "confirmed", "key-A",
                                       reservation_id=reservation_id)

    def test_settlement_event_failure_rolls_back_row_ledger_and_version(self):
        project_id = self.project("settle-rollback")
        self.authorize(project_id)
        reservation = self.policy.reserve_for_request(project_id, "rollback-request", 3.0,
                                                      "metered", "rollback-key")
        version_before = self.state.get(project_id)["version"]
        with patch.object(self.state, "_event", side_effect=RuntimeError("injected event failure")):
            with self.assertRaises(self.policy.ExecutionPolicyError):
                self.policy.settle_request(project_id, "rollback-request", 2.0, "confirmed",
                                           "rollback-key", reservation_id=reservation["reservation_id"])
        self.assertEqual(self.state.get(project_id)["version"], version_before)
        with self.state._connect() as con:
            row = con.execute("SELECT settled,actual_cost_cny,version FROM reservations WHERE id=?",
                              (reservation["reservation_id"],)).fetchone()
            ledger = con.execute("SELECT cash_spent_cny FROM projects WHERE id=?", (project_id,)).fetchone()[0]
            event_count = con.execute("SELECT count(*) FROM events WHERE project_id=? AND kind='cash_settled'",
                                      (project_id,)).fetchone()[0]
        self.assertEqual(tuple(row), (0, None, 1))
        self.assertEqual(ledger, 3.0)
        self.assertEqual(event_count, 0)

    def test_migration_quarantines_historical_duplicate_rows_without_deleting_them(self):
        project_id = self.project("legacy-duplicate")
        self.authorize(project_id)
        original = self.policy.reserve_for_request(project_id, "r", 3.0, "metered", "same-key")
        with self.state._connect() as con:
            con.execute("DROP INDEX idx_reservations_project_key_unique")
            con.execute("INSERT INTO reservations(id,project_id,request_id,idempotency_key,route,estimated_cost_cny,cost_undecided,created_at) VALUES(?,?,?,?,?,?,?,?)",
                        ("rsv_legacy_duplicate", project_id, "r", "same-key", "metered", 3.0, 0, int(time.time())))
        self.state.get(project_id)  # runs explicit legacy-duplicate quarantine migration
        with self.state._connect() as con:
            rows = con.execute("SELECT id,legacy_duplicate FROM reservations WHERE project_id=? AND idempotency_key='same-key' ORDER BY id", (project_id,)).fetchall()
            conflicts = con.execute("SELECT reservation_ids_json,reason FROM reservation_conflicts WHERE project_id=? AND idempotency_key='same-key'", (project_id,)).fetchall()
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row["legacy_duplicate"] for row in rows))
        self.assertEqual(len(conflicts), 1)
        self.assertIn("ambiguous", conflicts[0]["reason"].lower())
        self.assertIn(original["reservation_id"], conflicts[0]["reservation_ids_json"])
        self.assertIn("rsv_legacy_duplicate", conflicts[0]["reservation_ids_json"])
        with self.assertRaises(self.policy.ExecutionPolicyError):
            self.policy.reserve_for_request(project_id, "r", 3.0, "metered", "same-key")
        with self.assertRaises(self.policy.ExecutionPolicyError):
            self.policy.settle_request(project_id, "r", 2.0, "confirmed", "same-key",
                                       reservation_id=original["reservation_id"])
        with self.state._connect() as con:
            self.assertEqual(con.execute("SELECT count(*) FROM reservations WHERE project_id=? AND idempotency_key='same-key'", (project_id,)).fetchone()[0], 2)

if __name__ == "__main__":
    unittest.main()
