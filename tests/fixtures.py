"""Explicit blackboard preconditions for isolated controller/subagent API/CLI tests.

These are test fixtures, never production acceptance evidence.
"""
from pathlib import Path


def accept_fixture_blackboard(state, project_id, folder):
    project = state.get(project_id)
    report = Path(folder) / "fixture-manual-review.txt"
    report.write_text("Fixture-only manual review for isolated plugin behavior tests.\n", encoding="utf-8")
    board = {
        "baseline": "fixture-v1", "notes": "Test fixture only",
        "branches": [{"id": "fixture", "kind": "main", "title": "隔离测试前提",
                      "status": "done", "required": True, "depends_on": [],
                      "evidence": [str(report)]}],
        "acceptance": [{"id": "fixture-case", "branch_id": "fixture",
                        "criterion": "隔离测试契约", "expected": "人工验收前提已建立",
                        "status": "PASS", "actual": "fixture report exists",
                        "evidence": [str(report)], "run_id": project["last_run_id"],
                        "baseline": "fixture-v1"}],
    }
    return state.checkpoint(project_id, board, expected_version=project["version"],
                            note="测试前提：显式满足黑板，产物核验另测")
