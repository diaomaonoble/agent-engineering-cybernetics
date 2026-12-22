"""RED tests for execution_policy: project-level cash cap, authorization and atomic reservation.

These tests MUST fail before implementation. They verify the minimal contract:
1. Project-scoped cash reservation before API calls
2. Reject new requests for paused/expired projects  
3. Concurrent processes cannot both pass with insufficient remaining cap
4. Unknown costs stay undecided (not released as 0)
5. Same request_id tree reservation
6. Restart/new session budget preservation

BASED ON CORRECTED T2 SOURCE (not erroneous summary):
- temp-deepseek weekly card: FREE this round, non-token billing (user stated)
- engine returns cost_status=unknown (dual source: DB unknown vs user told free)
- cash_cap_cny=null means PROHIBITED for any new pay-per-use API
- 429: same supply pool cooldown, NOT unconditional fallback_providers
- Plugin policy interface is project-local; it does not itself run or stop child agents
"""
import sys
import os
import importlib.util
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from contextlib import closing

from windows_temp_cleanup import cleanup_temporary_directory

_TEST_DIR = Path(__file__).resolve().parent
if str(_TEST_DIR) not in sys.path:
    sys.path.insert(0, str(_TEST_DIR))
from hermes_path import ensure_hermes_agent_path
from authorization_fixture import TEST_AUTH_KEY, authorize as authorize_project
ROOT = Path(__file__).resolve().parents[1]
ensure_hermes_agent_path(ROOT)
spec = importlib.util.spec_from_file_location("cybernetics_state_test", str(ROOT / "state.py"))
state = importlib.util.module_from_spec(spec)
spec.loader.exec_module(state)

# Try to import execution_policy - will fail if not implemented yet
_policy = None
try:
    _policy_spec = importlib.util.spec_from_file_location("cybernetics_policy", str(ROOT / "execution_policy.py"))
    _policy = importlib.util.module_from_spec(_policy_spec)
    _policy_spec.loader.exec_module(_policy)
except FileNotFoundError:
    pass  # Expected: execution_policy.py not yet implemented


class ExecutionPolicyTests(unittest.TestCase):
    """RED tests: all should fail until execution_policy.py is implemented."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="hermes-policy-test-")
        self.env = patch.dict(os.environ, {
            "HERMES_HOME": self.temp.name,
            "HERMES_KANBAN_HOME": self.temp.name,
            "HERMES_KANBAN_DB": "",
            "HERMES_KANBAN_BOARD": "",
            "HERMES_CYBERNETICS_AUTH_HMAC_KEY": TEST_AUTH_KEY,
        })
        self.env.start()

    def tearDown(self):
        state._reset_connection_for_tests()
        self.env.stop()
        cleanup_temporary_directory(self.temp)

    # --- RED Test 1: cash_cap_cny=null prohibits new pay-per-use API ---
    def test_null_cash_cap_prohibits_new_api_calls(self):
        """Default cash_cap_cny=null MUST reject all new pay-per-use API requests.
        
        Based on T2 correction: temp-deepseek weekly card is FREE this round.
        But cash_cap_cny=null means: PROHIBITED for any new consumption-based API.
        This is NOT about the card being free - it's a policy-level gate.
        """
        project = state.create("test-cash-cap", "目标")
        state.transition(project["id"], "running", charter="主干")
        # Without a signed user grant, a paid route remains denied.
        
        # Attempt to reserve for a pay-per-use request when cash_cap_cny is null
        with self.assertRaises(_policy.ExecutionPolicyError) as ctx:
            _policy.reserve_for_request(
                project_id=project["id"],
                request_id="req_test_001",
                estimated_cost_cny=0.01,  # any non-zero cost
                route="temp-deepseek",  # pay-per-use route
                idempotency_key="key_test_001"
            )
        self.assertIn("拒绝", str(ctx.exception))

    # --- RED Test 2: Explicit cash_cap allows requests within limit ---
    def test_explicit_cash_cap_allows_within_limit(self):
        """When project explicitly sets cash_cap_cny, allow requests within that cap."""
        project = state.create("test-cash-allow", "目标")
        state.transition(project["id"], "running", charter="主干")
        
        # Set explicit cap AND allowed routes
        authorize_project(_policy, project["id"], 10.0, ["temp-deepseek"])
        
        # Within cap: should succeed
        result = _policy.reserve_for_request(
            project_id=project["id"],
            request_id="req_test_002",
            estimated_cost_cny=5.0,
            route="temp-deepseek",
            idempotency_key="key_test_002"
        )
        self.assertTrue(result["reserved"])
        self.assertEqual(result["remaining_cny"], 5.0)

    # --- RED Test 3: Over-cap rejection ---
    def test_over_cap_rejected(self):
        """Requests exceeding remaining cap MUST be rejected."""
        project = state.create("test-over-cap", "目标")
        state.transition(project["id"], "running", charter="主干")
        
        authorize_project(_policy, project["id"], 10.0, ["temp-deepseek"])
        
        # First request uses 8.0, leaving 2.0
        _policy.reserve_for_request(
            project_id=project["id"],
            request_id="req_test_003",
            estimated_cost_cny=8.0,
            route="temp-deepseek",
            idempotency_key="key_test_003"
        )
        
        # Second request needs 5.0 but only 2.0 left -> reject
        with self.assertRaises(_policy.ExecutionPolicyError) as ctx:
            _policy.reserve_for_request(
                project_id=project["id"],
                request_id="req_test_004",
                estimated_cost_cny=5.0,
                route="temp-deepseek",
                idempotency_key="key_test_004"
            )
        self.assertIn("超过", str(ctx.exception))

    # --- RED Test 4: Paused project rejects new requests ---
    def test_paused_project_rejects_requests(self):
        """Paused projects MUST reject new reservation requests."""
        project = state.create("test-paused", "目标")
        state.transition(project["id"], "running", charter="主干")
        authorize_project(_policy, project["id"], 100.0, ["temp-deepseek"])
        
        # Transition to paused
        state.transition(project["id"], "paused")
        
        with self.assertRaises(_policy.ExecutionPolicyError) as ctx:
            _policy.reserve_for_request(
                project_id=project["id"],
                request_id="req_test_005",
                estimated_cost_cny=1.0,
                route="temp-deepseek",
                idempotency_key="key_test_005"
            )
        self.assertIn("暂停", str(ctx.exception))

    # --- RED Test 5: Expired project rejects new requests ---
    def test_expired_project_rejects_requests(self):
        """Expired projects MUST reject new reservation requests."""
        project = state.create("test-expired", "目标")
        state.transition(project["id"], "running", charter="主干")
        authorize_project(_policy, project["id"], 100.0, ["temp-deepseek"])
        
        # Force expire
        with state._connect() as con:
            con.execute("UPDATE projects SET deadline_at=1 WHERE id=?", (project["id"],))
        
        with self.assertRaises(_policy.ExecutionPolicyError) as ctx:
            _policy.reserve_for_request(
                project_id=project["id"],
                request_id="req_test_006",
                estimated_cost_cny=1.0,
                route="temp-deepseek",
                idempotency_key="key_test_006"
            )
        self.assertIn("expired", str(ctx.exception).lower())

    # --- RED Test 6: Concurrent processes cannot both pass ---
    def test_concurrent_insufficient_cap_both_fail(self):
        """Two concurrent processes with insufficient remaining cap cannot both succeed.
        
        T2 corrected: concurrent processes racing for last remaining cap
        MUST NOT both pass. At most ONE succeeds.
        """
        project = state.create("test-concurrent", "目标")
        state.transition(project["id"], "running", charter="主干")
        authorize_project(_policy, project["id"], 10.0, ["temp-deepseek"])
        
        results = {"first": None, "second": None}
        errors = {"first": None, "second": None}
        barrier = threading.Barrier(2)
        
        def try_reserve(name, req_id, cost):
            try:
                barrier.wait()  # sync start
                result = _policy.reserve_for_request(
                    project_id=project["id"],
                    request_id=req_id,
                    estimated_cost_cny=cost,
                    route="temp-deepseek",
                    idempotency_key=f"key_{name}"
                )
                results[name] = result
            except _policy.ExecutionPolicyError as e:
                errors[name] = e
        
        t1 = threading.Thread(target=try_reserve, args=("first", "req_concurrent_1", 6.0))
        t2 = threading.Thread(target=try_reserve, args=("second", "req_concurrent_2", 6.0))
        
        t1.start(); t2.start()
        t1.join(); t2.join()
        
        # At most ONE succeeded
        successes = sum(1 for r in results.values() if r is not None and r.get("reserved"))
        self.assertLessEqual(successes, 1, "Both concurrent requests passed with insufficient cap!")

    # --- RED Test 7: Unknown cost is rejected without credible upper bound ---
    def test_unknown_cost_rejected_without_upper_bound(self):
        """When cost is unknown and no credible upper bound is provided,
        
        T2: engine returns cost_status=unknown.
        Unknown costs WITHOUT credible upper bound MUST be rejected (fail-closed).
        This is the P0-3 fix for the independent QA finding.
        """
        project = state.create("test-unknown-cost", "目标")
        state.transition(project["id"], "running", charter="主干")
        authorize_project(_policy, project["id"], 10.0, ["temp-deepseek"])
        
        # Reserve with unknown cost: MUST be rejected without upper bound
        with self.assertRaises(_policy.ExecutionPolicyError) as ctx:
            _policy.reserve_for_request(
                project_id=project["id"],
                request_id="req_unknown",
                estimated_cost_cny=None,  # unknown
                route="temp-deepseek",
                idempotency_key="key_unknown"
            )
        self.assertIn("无独立可信上界", str(ctx.exception))
        
        # Settlement with actual_cost=0: MUST also be rejected (suspicious)
        # Create a separate project for this test
        project2 = state.create("test-zero-settlement", "目标")
        state.transition(project2["id"], "running", charter="主干")
        authorize_project(_policy, project2["id"], 10.0, ["temp-deepseek"])
        r = _policy.reserve_for_request(project2["id"], "req2", 2.0, "temp-deepseek", "key2")
        self.assertTrue(r["reserved"])
        with self.assertRaises(_policy.ExecutionPolicyError) as ctx2:
            _policy.settle_request(
                project_id=project2["id"],
                request_id="req2",
                actual_cost_cny=0,  # explicitly 0 is suspicious
                confirmation="auto_settlement",
                idempotency_key="key2"
            )
        self.assertIn("可疑", str(ctx2.exception))

    # --- RED Test 8: Same request_id tree reservation ---
    def test_same_request_id_tree_is_idempotent(self):
        """Same request_id with same idempotency_key MUST be idempotent.
        
        T2 corrected: same request_id tree = same reservation.
        """
        project = state.create("test-idempotent", "目标")
        state.transition(project["id"], "running", charter="主干")
        authorize_project(_policy, project["id"], 10.0, ["temp-deepseek"])
        
        # First reservation
        r1 = _policy.reserve_for_request(
            project_id=project["id"],
            request_id="req_tree_1",
            estimated_cost_cny=5.0,
            route="temp-deepseek",
            idempotency_key="tree_root"
        )
        
        # Same request_id + idempotency_key -> same result, no double deduction
        r2 = _policy.reserve_for_request(
            project_id=project["id"],
            request_id="req_tree_1",
            estimated_cost_cny=5.0,
            route="temp-deepseek",
            idempotency_key="tree_root"
        )
        
        self.assertEqual(r1["remaining_cny"], r2["remaining_cny"])

    # --- RED Test 9: Budget preserved across restart ---
    def test_budget_preserved_across_session_restart(self):
        """Remaining budget MUST be preserved when project transitions paused->running.
        
        Based on T2: restart/new session budget preservation.
        """
        project = state.create("test-preserve", "目标")
        state.transition(project["id"], "running", charter="主干")
        authorize_project(_policy, project["id"], 100.0, ["temp-deepseek"])
        
        # Reserve some budget
        _policy.reserve_for_request(
            project_id=project["id"],
            request_id="req_preserve_1",
            estimated_cost_cny=30.0,
            route="temp-deepseek",
            idempotency_key="key_preserve_1"
        )
        
        # Get remaining
        remaining_before = _policy.get_remaining_budget(project["id"])
        self.assertEqual(remaining_before, 70.0)
        
        # Pause and resume (simulating restart)
        state.transition(project["id"], "paused")
        resumed = state.transition(project["id"], "running")
        
        # Budget preserved
        remaining_after = _policy.get_remaining_budget(project["id"])
        self.assertEqual(remaining_after, 70.0)

    # --- RED Test 10: Explicit allowed_routes validation ---
    def test_unauthorized_route_rejected(self):
        """Requests to routes not in allowed_routes MUST be rejected.
        
        T2 corrected: explicit allowed_routes and authorization scope.
        """
        project = state.create("test-routes", "目标")
        state.transition(project["id"], "running", charter="主干")
        authorize_project(_policy, project["id"], 100.0, ["openrouter/anthropic/claude-sonnet-4"])
        
        # Attempt to use unauthorized route
        with self.assertRaises(_policy.ExecutionPolicyError) as ctx:
            _policy.reserve_for_request(
                project_id=project["id"],
                request_id="req_unauthorized",
                estimated_cost_cny=1.0,
                route="temp-deepseek",  # NOT in allowed_routes
                idempotency_key="key_unauth"
            )
        self.assertIn("授权", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
