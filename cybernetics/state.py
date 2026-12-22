"""Persistent opt-in control-mode state. No dispatcher or prompt mutation here."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import os
try:
    from hermes_constants import get_hermes_home
except ImportError:
    def get_hermes_home() -> Path:
        return Path(os.environ.get('AEC_HOME') or os.environ.get('HERMES_HOME') or str(Path.home() / '.cybernetics'))
try:
    from hermes_state_wal import apply_wal_with_fallback
except ImportError:
    def apply_wal_with_fallback(conn: sqlite3.Connection, *_args, **_kwargs) -> None:
        try:
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute('PRAGMA busy_timeout=5000')
        except sqlite3.DatabaseError:
            conn.execute('PRAGMA journal_mode=DELETE')

# Dashboard imports state.py standalone; keep the helper local to the plugin.
_board_spec = importlib.util.spec_from_file_location("cybernetics_blackboard", Path(__file__).with_name("blackboard.py"))
_board = importlib.util.module_from_spec(_board_spec)
_board_spec.loader.exec_module(_board)
IMPLEMENTATION_VERSION = "2.0.0"

ACTIVE = {"draft", "awaiting_confirmation", "running", "paused", "blocked"}
STATES = ACTIVE | {"completed", "cancelled", "expired"}
TRANSITIONS = {
    "draft": {"awaiting_confirmation", "cancelled"},
    "awaiting_confirmation": {"running", "cancelled"},
    "running": {"paused", "blocked", "completed", "cancelled", "expired"},
    "paused": {"running", "cancelled", "expired"},
    "blocked": {"running", "cancelled", "expired"},
}
MAX_WINDOW_SECONDS = 10 * 3600


class StateError(ValueError):
    pass


class _Connection(sqlite3.Connection):
    """Track only this request's projects for recovery file materialization."""
    pass


def _reset_connection_for_tests() -> None:
    """Close a lazily cached wake-store connection before test HOME cleanup."""
    try:
        session_wake = _wake_store()
    except StateError:
        return
    if hasattr(session_wake, "_reset_connection_for_tests"):
        session_wake._reset_connection_for_tests()


def _path() -> Path:
    return get_hermes_home() / "agent-engineering-cybernetics" / "state.db"


def _open():
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=10, factory=_Connection)
    con.export_ids = set()
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=10000")
    try:
        apply_wal_with_fallback(con, db_label=str(path))
    except Exception:
        con.close()
        raise
    con.executescript("""
        CREATE TABLE IF NOT EXISTS projects (
          id TEXT PRIMARY KEY, session_id TEXT NOT NULL,
          original_goal TEXT NOT NULL DEFAULT '', charter TEXT NOT NULL DEFAULT '',
          status TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
          created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
          window_started_at INTEGER, deadline_at INTEGER, last_run_id TEXT,
          evidence_json TEXT NOT NULL DEFAULT '[]'
        );
        CREATE INDEX IF NOT EXISTS projects_session ON projects(session_id, updated_at);
        CREATE TABLE IF NOT EXISTS events (
          id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL,
          at INTEGER NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL,
          FOREIGN KEY(project_id) REFERENCES projects(id)
        );
        CREATE TABLE IF NOT EXISTS questions (
          project_id TEXT NOT NULL, id TEXT NOT NULL, body TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'pending', answer TEXT,
          created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
          delivery_state TEXT NOT NULL DEFAULT 'local_only',
          PRIMARY KEY(project_id, id)
        );
        CREATE TABLE IF NOT EXISTS question_notifications (
          event_id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
          question_id TEXT NOT NULL, attempted_at INTEGER NOT NULL,
          delivery_state TEXT NOT NULL
        );
    """)
    con.execute("BEGIN IMMEDIATE")
    columns = {row["name"] for row in con.execute("PRAGMA table_info(projects)")}
    if "blackboard_json" not in columns:
        con.execute("ALTER TABLE projects ADD COLUMN blackboard_json TEXT NOT NULL DEFAULT '{}'")
    if "wake_ids_json" not in columns:
        con.execute("ALTER TABLE projects ADD COLUMN wake_ids_json TEXT NOT NULL DEFAULT '[]'")
    if "legacy_migration_required" not in columns:
        con.execute("ALTER TABLE projects ADD COLUMN legacy_migration_required INTEGER NOT NULL DEFAULT 0")
        # One-time migration: snapshot historical bindings without keeping the
        # dispatcher or current completion path coupled to a native task DB.
        old_columns = [name for name in ("task_bindings_json", "task_ids_json") if name in columns]
        if old_columns:
            where = " OR ".join(f"{name} != '[]'" for name in old_columns)
            con.execute(f"UPDATE projects SET legacy_migration_required=1 WHERE {where}")
    # T3: Budget/cash cap and authorization fields
    if "cash_cap_cny" not in columns:
        con.execute("ALTER TABLE projects ADD COLUMN cash_cap_cny REAL")  # null=prohibited
    if "cash_spent_cny" not in columns:
        con.execute("ALTER TABLE projects ADD COLUMN cash_spent_cny REAL NOT NULL DEFAULT 0.0")
    if "allowed_routes_json" not in columns:
        con.execute("ALTER TABLE projects ADD COLUMN allowed_routes_json TEXT NOT NULL DEFAULT '[]'")
    # T3 P0 Fix: persistent reservations, trusted grants and explicit legacy quarantine.
    con.execute("""
        CREATE TABLE IF NOT EXISTS reservations (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            request_id TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            route TEXT NOT NULL,
            estimated_cost_cny REAL,
            actual_cost_cny REAL,
            cost_undecided INTEGER NOT NULL DEFAULT 1,
            settled INTEGER NOT NULL DEFAULT 0,
            settled_at INTEGER,
            created_at INTEGER NOT NULL,
            version INTEGER NOT NULL DEFAULT 1,
            billing_class TEXT NOT NULL DEFAULT 'pay_per_use',
            pool TEXT NOT NULL DEFAULT '',
            authorization_grant_id TEXT NOT NULL DEFAULT '',
            legacy_duplicate INTEGER NOT NULL DEFAULT 0,
            FOREIGN KEY(project_id) REFERENCES projects(id)
        )
    """)
    reservation_columns = {row["name"] for row in con.execute("PRAGMA table_info(reservations)")}
    for name, declaration in (
        ("billing_class", "TEXT NOT NULL DEFAULT 'pay_per_use'"),
        ("pool", "TEXT NOT NULL DEFAULT ''"),
        ("authorization_grant_id", "TEXT NOT NULL DEFAULT ''"),
        ("legacy_duplicate", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if name not in reservation_columns:
            con.execute(f"ALTER TABLE reservations ADD COLUMN {name} {declaration}")
    con.execute("CREATE INDEX IF NOT EXISTS idx_reservations_lookup ON reservations(project_id, idempotency_key)")

    auth_store_existed = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_authorizations'"
    ).fetchone() is not None
    con.execute("""
        CREATE TABLE IF NOT EXISTS project_authorizations (
            project_id TEXT PRIMARY KEY,
            grant_id TEXT NOT NULL,
            claims_json TEXT NOT NULL,
            signature TEXT NOT NULL,
            grant_version INTEGER NOT NULL,
            issued_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL,
            revoked_at INTEGER,
            FOREIGN KEY(project_id) REFERENCES projects(id)
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS reservation_conflicts (
            project_id TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            reservation_ids_json TEXT NOT NULL,
            reason TEXT NOT NULL,
            detected_at INTEGER NOT NULL,
            PRIMARY KEY(project_id, idempotency_key)
        )
    """)
    # Legacy caller-set caps/routes have no verifiable user grant. Invalidate once
    # when migrating an old database; never interpret those values as authority.
    if not auth_store_existed:
        now = int(time.time())
        legacy_projects = con.execute(
            "SELECT id FROM projects WHERE cash_cap_cny IS NOT NULL OR allowed_routes_json!='[]'"
        ).fetchall()
        for project in legacy_projects:
            con.execute(
                "UPDATE projects SET cash_cap_cny=NULL,allowed_routes_json='[]',version=version+1,updated_at=? WHERE id=?",
                (now, project["id"]),
            )
            con.execute(
                "INSERT INTO events(project_id,at,kind,detail) VALUES(?,?,?,?)",
                (project["id"], now, "budget_authorization_invalidated",
                 "Legacy cash cap/routes lacked a verifiable user grant; reset to deny-all during migration"),
            )

    # Historical duplicate keys are evidence of ambiguous possible side effects.
    # Preserve every row, quarantine the whole key, and reject future reads/settles.
    duplicate_keys = con.execute(
        "SELECT project_id,idempotency_key FROM reservations WHERE legacy_duplicate=0 "
        "GROUP BY project_id,idempotency_key HAVING COUNT(*)>1"
    ).fetchall()
    for duplicate in duplicate_keys:
        project_id, key = duplicate["project_id"], duplicate["idempotency_key"]
        rows = con.execute(
            "SELECT id FROM reservations WHERE project_id=? AND idempotency_key=? AND legacy_duplicate=0 ORDER BY id",
            (project_id, key),
        ).fetchall()
        ids_json = json.dumps([row["id"] for row in rows], separators=(",", ":"))
        con.execute(
            "UPDATE reservations SET legacy_duplicate=1 WHERE project_id=? AND idempotency_key=? AND legacy_duplicate=0",
            (project_id, key),
        )
        con.execute(
            "INSERT OR IGNORE INTO reservation_conflicts(project_id,idempotency_key,reservation_ids_json,reason,detected_at) "
            "VALUES(?,?,?,?,?)",
            (project_id, key, ids_json, "ambiguous historical duplicate reservations; isolated for manual reconciliation", int(time.time())),
        )
    con.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_reservations_project_key_unique "
        "ON reservations(project_id,idempotency_key) WHERE legacy_duplicate=0"
    )
    # Lazy deadline enforcement on the next read/write. Workers need their own
    # deadline and cancellation; this database alone cannot interrupt them.
    now = int(time.time())
    due = con.execute(
        "SELECT id FROM projects WHERE status IN ('running','paused','blocked') "
        "AND deadline_at IS NOT NULL AND deadline_at<=?", (now,)
    ).fetchall()
    for row in due:
        con.export_ids.add(row["id"])
        con.execute("UPDATE projects SET status='expired',version=version+1,updated_at=? WHERE id=?", (now,row["id"]))
        con.execute("INSERT INTO events(project_id,at,kind,detail) VALUES(?,?,?,?)",
                    (row["id"],now,"status","window deadline reached -> expired"))
    con.commit()
    return con


@contextmanager
def _connect():
    con = _open()
    try:
        with con:
            yield con
        # Commit truth first, then serialize file exports across processes.
        # If interrupted, recover() replays the committed journal, not actions.
        if con.export_ids:
            con.execute("BEGIN IMMEDIATE")
            try:
                for pid in sorted(con.export_ids):
                    row = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
                    if row:
                        project = _serialize(con, row)
                        if project["status"] in {"paused", "expired", "cancelled", "completed"}:
                            _cancel_owned_wakes(con, project)
                        journal = [dict(e) for e in con.execute("SELECT id,project_id,at,kind,detail FROM events WHERE project_id=? ORDER BY id", (pid,))]
                        _board.materialize(_project_folder(pid), project, journal)
                con.commit()
            except OSError as exc:
                con.rollback()
                raise StateError("状态已提交但黑板同步失败；不要重做业务动作，请recover重建文件") from exc
    finally:
        con.close()


def _row(con, project_id: str):
    row = con.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
    if row is None:
        raise StateError("工程不存在")
    con.export_ids.add(row["id"])
    return row


def _serialize(con, row):
    result = dict(row)
    con.export_ids.add(row["id"])
    result["evidence"] = json.loads(result.pop("evidence_json"))
    result["legacy_migration_required"] = bool(result.get("legacy_migration_required"))
    # Legacy board columns stay in SQLite for audit; never expose them as live work.
    result.pop("task_ids_json", None)
    result.pop("task_bindings_json", None)
    result["blackboard"] = json.loads(result.pop("blackboard_json")) or _board.empty()
    result["wake_ids"] = json.loads(result.pop("wake_ids_json"))
    result["blackboard_dir"] = str(_project_folder(row["id"]))
    # T3: Budget/cash cap fields
    result["cash_cap_cny"] = result.get("cash_cap_cny")  # null=prohibited
    result["cash_spent_cny"] = result.get("cash_spent_cny", 0.0)
    result["allowed_routes"] = json.loads(result.get("allowed_routes_json", "[]"))
    result["cash_remaining"] = (result["cash_cap_cny"] - result["cash_spent_cny"]
                                if result["cash_cap_cny"] is not None else None)
    result["control"] = {
        "scope": "plugin_state_only",
        "child_termination_verified": False,
        "deadline_enforcement": "on_access",
        "warning": "工程状态不是子Agent的中断开关；由总控调用 delegate_task 并核验结果，本插件不自动派发或外发通知",
    }
    result["questions"] = [dict(q) for q in con.execute(
        "SELECT id,body,status,answer,created_at,updated_at,delivery_state FROM questions WHERE project_id=? ORDER BY created_at,id",
        (row["id"],))]
    result["question_count"] = len(result["questions"])
    return result


def _event(con, project_id, kind, detail, now):
    con.export_ids.add(project_id)
    con.execute("INSERT INTO events(project_id,at,kind,detail) VALUES(?,?,?,?)",
                (project_id, now, kind, detail))


def by_session(session_id: str) -> dict[str, Any] | None:
    if not session_id or len(session_id) > 200:
        raise StateError("无效会话 ID")
    with _connect() as con:
        row = con.execute("SELECT * FROM projects WHERE session_id=? ORDER BY updated_at DESC LIMIT 1", (session_id,)).fetchone()
        return _serialize(con, row) if row else None


def list_projects(limit: int = 30) -> list[dict[str, Any]]:
    """只读列出最近项目（手机端控制论版块用），按更新时间倒序。"""
    try:
        capped = max(1, min(int(limit), 100))
    except (TypeError, ValueError):
        capped = 30
    with _connect() as con:
        rows = con.execute("SELECT * FROM projects ORDER BY updated_at DESC LIMIT ?", (capped,)).fetchall()
        return [_serialize(con, row) for row in rows]


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def progress(project_id: str) -> dict[str, Any]:
    """Project-only progress; no native task registry or board reads."""
    with _connect() as con:
        project = _serialize(con, _row(con, project_id))
        event_list = [dict(e) for e in con.execute(
            "SELECT at,kind,detail FROM events WHERE project_id=? ORDER BY id DESC LIMIT 20",
            (project_id,))]
    new_evidence = [e for e in project["evidence"] if isinstance(e, dict) and "branch_id" in e]
    return {"project": project, "events": event_list,
            "evidence_summary": {"total": len(new_evidence),
                                 "verified": sum(bool(e.get("verification")) for e in new_evidence)}}

def get(project_id: str) -> dict[str, Any]:
    with _connect() as con:
        return _serialize(con, _row(con, project_id))


def create(session_id: str, goal: str = "") -> dict[str, Any]:
    if not session_id or len(session_id) > 200:
        raise StateError("无效会话 ID")
    goal = goal.strip()
    if len(goal) > 8000:
        raise StateError("目标过长")
    now = int(time.time())
    with _connect() as con:
        con.execute("BEGIN IMMEDIATE")
        old = con.execute("SELECT * FROM projects WHERE session_id=? AND status IN ('draft','awaiting_confirmation','running','paused','blocked') ORDER BY updated_at DESC LIMIT 1", (session_id,)).fetchone()
        if old:
            if goal and old["original_goal"] and goal != old["original_goal"]:
                raise StateError("现有工程目标不可覆盖；先结束或取消原工程")
            if goal and not old["original_goal"]:
                con.execute("UPDATE projects SET original_goal=?, status='awaiting_confirmation',updated_at=? WHERE id=?", (goal,now,old["id"]))
                _event(con, old["id"], "goal_set", goal, now)
            return _serialize(con, _row(con, old["id"]))
        project_id = uuid.uuid4().hex
        status = "awaiting_confirmation" if goal else "draft"
        con.execute("INSERT INTO projects(id,session_id,original_goal,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                    (project_id,session_id,goal,status,now,now))
        _event(con, project_id, "created", "等待工程目标与主干确认", now)
        return _serialize(con, _row(con, project_id))


def transition(project_id: str, target: str, *, charter: str = "", expected_version: int | None = None) -> dict[str, Any]:
    if target not in STATES:
        raise StateError("无效状态")
    if target == "completed":
        return _complete_project(project_id, charter=charter, expected_version=expected_version)
    now = int(time.time())
    with _connect() as con:
        con.execute("BEGIN IMMEDIATE")
        row = _row(con, project_id)
        if expected_version is not None and row["version"] != expected_version:
            raise StateError("状态版本已变化，请刷新")
        if target not in TRANSITIONS.get(row["status"], set()):
            raise StateError(f"不能从 {row['status']} 转为 {target}")
        if target == "running" and row["status"] == "awaiting_confirmation" and (not row["original_goal"] or not charter.strip()):
            raise StateError("先确认目标和系统主干，再进入执行")
        if target == "running" and row["status"] in {"paused", "blocked"} and row["deadline_at"] is not None and now >= row["deadline_at"]:
            raise StateError("本轮窗口已到期，需要另开窗口并重新核对现场")
        if charter.strip() and row["status"] != "awaiting_confirmation" and charter.strip() != row["charter"]:
            raise StateError("普通状态切换不能改写已确认主干；范围变更须重新确认并留痕")

        deadline = row["deadline_at"]
        started = row["window_started_at"]
        run_id = row["last_run_id"]
        if target == "running" and row["status"] == "awaiting_confirmation":
            started, deadline, run_id = now, now + MAX_WINDOW_SECONDS, uuid.uuid4().hex
        con.execute("UPDATE projects SET status=?,charter=?,window_started_at=?,deadline_at=?,last_run_id=?,version=version+1,updated_at=? WHERE id=?",
                    (target,charter.strip() or row["charter"],started,deadline,run_id,now,project_id))
        _event(con,project_id,"status", f"{row['status']} -> {target}", now)
        return _serialize(con,_row(con,project_id))


def _check_version(row, expected_version: int | None) -> None:
    if expected_version is not None and row["version"] != expected_version:
        raise StateError("状态版本已变化，请刷新")


MAX_ARTIFACT_BYTES = 64 * 1024 * 1024


def _artifact(path_text: str) -> dict:
    """Read local files only; never fetch a URL or execute a verification command."""
    if not isinstance(path_text, str) or not path_text or path_text.startswith(("\\\\", "//")):
        raise StateError("证据必须是本地绝对文件路径")
    path = Path(path_text)
    if not path.is_absolute():
        raise StateError("证据必须是本地绝对文件路径")
    try:
        path = path.resolve(strict=True)
        if str(path).startswith(("\\\\", "//")) or not path.is_file():
            raise StateError("证据必须是本地普通文件")
        before = path.stat()
        if not 0 < before.st_size <= MAX_ARTIFACT_BYTES:
            raise StateError("证据文件须非空且不超过 64 MiB")
        digest = hashlib.sha256()
        total = 0
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                total += len(chunk)
                if total > MAX_ARTIFACT_BYTES:
                    raise StateError("证据文件超过 64 MiB")
                digest.update(chunk)
        after = path.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns) or total != before.st_size:
            raise StateError("证据正在变化，请在写入完成后核验")
        return {"path": str(path), "sha256": digest.hexdigest(), "size": total}
    except (OSError, ValueError) as exc:
        if isinstance(exc, StateError):
            raise
        raise StateError(f"证据文件不可读：{type(exc).__name__}") from exc


def _required_text(value: str, label: str, limit: int = 4000) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise StateError(f"{label}不能为空或超长")
    return value.strip()


def _evidence_scope(project: dict) -> str:
    scope = {k: project[k] for k in ("id", "original_goal", "charter", "last_run_id")}
    scope["baseline"] = (project.get("blackboard") or {}).get("baseline")
    return _digest(scope)


def _evidence_branch(project: dict, branch_id: str) -> None:
    if not isinstance(branch_id, str) or not branch_id or len(branch_id) > 100:
        raise StateError("无效工程分支 ID")
    if branch_id not in {b["id"] for b in project["blackboard"]["branches"]}:
        raise StateError("先在工程黑板登记分支，再按分支登记子Agent产物")

def _save_evidence(con, project: dict, kind: str, evidence_id: str, now: int) -> dict:
    con.execute("UPDATE projects SET evidence_json=?,version=version+1,updated_at=? WHERE id=?",
                (json.dumps(project["evidence"], ensure_ascii=False), now, project["id"]))
    _event(con, project["id"], kind, evidence_id, now)
    return _serialize(con, _row(con, project["id"]))


def record_evidence(project_id: str, branch_id: str, *, artifact_path: str,
                    producer: str, summary: str, expected_version: int | None = None) -> dict:
    producer = _required_text(producer, "产出者", 200)
    summary = _required_text(summary, "产物说明")
    now = int(time.time())
    with _connect() as con:
        con.execute("BEGIN IMMEDIATE")
        row = _row(con, project_id)
        _check_version(row, expected_version)
        if row["status"] not in {"running", "paused", "blocked"}:
            raise StateError("仅已确认且未结束的工程可登记证据")
        project = _serialize(con, row)
        _evidence_branch(project, branch_id)
        if len(project["evidence"]) >= 1000:
            raise StateError("证据登记已满")
        evidence = {"id": "e_" + uuid.uuid4().hex, "branch_id": branch_id,
                    "artifact": _artifact(artifact_path), "producer": producer, "summary": summary,
                    "registered_at": now, "project_version": row["version"],
                    "scope": _evidence_scope(project), "verification": None}
        project["evidence"].append(evidence)
        return _save_evidence(con, project, "evidence_registered", evidence["id"], now)


def verify_evidence(project_id: str, evidence_id: str, *, verifier: str, report_path: str,
                    summary: str, expected_version: int | None = None) -> dict:
    """Attest a real report separate from the producer and re-read both files."""
    verifier = _required_text(verifier, "核验者", 200)
    summary = _required_text(summary, "核验说明")
    now = int(time.time())
    with _connect() as con:
        con.execute("BEGIN IMMEDIATE")
        row = _row(con, project_id)
        _check_version(row, expected_version)
        if row["status"] not in {"running", "paused", "blocked"}:
            raise StateError("仅已确认且未结束的工程可核验证据")
        project = _serialize(con, row)
        evidence = next((e for e in project["evidence"] if isinstance(e, dict) and e.get("id") == evidence_id), None)
        if evidence is None:
            raise StateError("证据不存在")
        if "branch_id" not in evidence:
            raise StateError("旧看板证据仅供追溯；请按工程分支重新登记和核验")
        _evidence_branch(project, evidence["branch_id"])
        if verifier.casefold() == evidence["producer"].casefold():
            raise StateError("核验者必须独立于产出者")
        if evidence["scope"] != _evidence_scope(project):
            raise StateError("主干/运行窗口已改变，请重新登记证据")
        if _artifact(evidence["artifact"]["path"]) != evidence["artifact"]:
            raise StateError("产物已变化，请重新登记证据")
        report = _artifact(report_path)
        try:
            same_file = Path(report["path"]).samefile(evidence["artifact"]["path"])
        except OSError as exc:
            raise StateError("证据文件在核验期间变化，请重试") from exc
        if same_file or report["sha256"] == evidence["artifact"]["sha256"]:
            raise StateError("独立核验报告不能是产物本身或其逐字副本")
        evidence["verification"] = {"verifier": verifier, "summary": summary, "report": report,
                                     "verified_at": now, "project_version": row["version"]}
        return _save_evidence(con, project, "evidence_verified", evidence_id, now)

def _completion_check(project: dict) -> dict:
    """Blackboard acceptance is primary; registered evidence needs independent review."""
    gaps = _board.completion_gaps(project)
    blockers = [{"scope": "blackboard", "reasons": gaps}] if gaps else []
    verified = 0
    new_evidence = [e for e in project["evidence"] if isinstance(e, dict) and "branch_id" in e]
    for evidence in new_evidence:
        try:
            _evidence_branch(project, evidence["branch_id"])
            if evidence["scope"] != _evidence_scope(project):
                raise StateError("主干/运行窗口已改变，请重新登记证据")
            if _artifact(evidence["artifact"]["path"]) != evidence["artifact"]:
                raise StateError("产物已变化")
            verification = evidence.get("verification")
            if not verification:
                raise StateError("缺少独立核验报告")
            if _artifact(verification["report"]["path"]) != verification["report"]:
                raise StateError("独立核验报告已变化")
            if verification["verifier"].casefold() == evidence["producer"].casefold():
                raise StateError("核验者与产出者相同")
            verified += 1
        except (StateError, KeyError, TypeError) as exc:
            blockers.append({"branch_id": evidence.get("branch_id"), "evidence_id": evidence.get("id"), "reasons": [str(exc)]})
    legacy_records = [e for e in project["evidence"] if not isinstance(e, dict) or "branch_id" not in e]
    warnings = ["无登记的本地子Agent产物；仅按黑板验收，业务真实性仍由总控现场核验"] if not new_evidence else []
    if legacy_records or project.get("legacy_migration_required"):
        warnings.append("旧工程历史绑定仅供追溯；必做分支与每条验收须重新关联独立核验产物")
        # Historic PASS can refer to board-era evidence even if evidence_json is
        # empty. A migration marker makes that distinction durable and local.
        valid_ids = {e.get("id") for e in new_evidence if e.get("verification")
                     and not any(item.get("evidence_id") == e.get("id") for item in blockers)}
        for branch in project["blackboard"]["branches"]:
            if not branch.get("required", True):
                continue
            branch_ids = {e.get("id") for e in new_evidence
                          if e.get("branch_id") == branch["id"] and e.get("id") in valid_ids}
            if not branch_ids:
                blockers.append({"scope": "legacy_migration", "reasons": [
                    "旧工程必做分支缺本轮独立核验产物：" + branch["id"]]})
            for case in project["blackboard"]["acceptance"]:
                if case["branch_id"] == branch["id"] and not branch_ids.intersection(case.get("evidence", [])):
                    blockers.append({"scope": "legacy_migration", "reasons": [
                        "旧工程验收未关联该分支的新核验证据：" + case["id"]]})
        legacy_ids = {e.get("id") for e in legacy_records if isinstance(e, dict) and e.get("id")}
        referenced = [entry.get("id") for key in ("branches", "acceptance")
                      for entry in project["blackboard"][key]
                      if legacy_ids.intersection(entry.get("evidence", []))]
        if referenced:
            blockers.append({"scope": "legacy_migration", "reasons": [
                "黑板仍引用历史看板证据，请更新分支/验收：" + ", ".join(referenced)]})
    return {"ready": not blockers, "mode": "controller_subagents", "checked_at": int(time.time()),
            "evidence_count": len(new_evidence), "verified_evidence_count": verified,
            "blockers": blockers, "warnings": warnings}


def _complete_project(project_id: str, *, charter: str, expected_version: int | None) -> dict:
    project = get(project_id)
    _check_version(project, expected_version)
    check = _completion_check(project)
    if not check["ready"]:
        raise StateError("完成验收未通过：" + json.dumps(check["blockers"], ensure_ascii=False))
    with _connect() as con:
        con.execute("BEGIN IMMEDIATE")
        row = _row(con, project_id)
        _check_version(row, project["version"])
        if "completed" not in TRANSITIONS.get(row["status"], set()):
            raise StateError(f"不能从 {row['status']} 转为 completed")
        if charter.strip() and charter.strip() != row["charter"]:
            raise StateError("普通状态切换不能改写已确认主干；范围变更须重新确认并留痕")
        now = int(time.time())
        if row["deadline_at"] is not None and now >= row["deadline_at"]:
            raise StateError("本轮窗口已到期，未提交完成")
        # Re-check under the project writer lock; no external board is consulted.
        check = _completion_check(_serialize(con, row))
        if not check["ready"]:
            raise StateError("完成验收未通过：" + json.dumps(check["blockers"], ensure_ascii=False))
        con.execute("UPDATE projects SET status='completed',version=version+1,updated_at=? WHERE id=?", (now, project_id))
        _event(con, project_id, "completion_accepted", json.dumps(check, ensure_ascii=False), now)
        _event(con, project_id, "status", f"{row['status']} -> completed", now)
        return _serialize(con, _row(con, project_id))


def completion_check(project_id: str) -> dict:
    return _completion_check(get(project_id))

def add_question(project_id: str, body: str) -> dict[str, Any]:
    body = body.strip()
    if not body or len(body)>4000:
        raise StateError("问题内容无效")
    now = int(time.time())
    with _connect() as con:
        con.execute("BEGIN IMMEDIATE")
        row = _row(con,project_id)
        if row["status"] not in ACTIVE:
            raise StateError("工程已结束")
        count = con.execute("SELECT count(*) FROM questions WHERE project_id=?",(project_id,)).fetchone()[0]
        if count >= 6:
            raise StateError("每工程最多六个关键问题；请记入普通阻塞记录")
        qid = f"q{count+1}"
        con.execute("INSERT INTO questions(project_id,id,body,created_at,updated_at) VALUES(?,?,?,?,?)",
                    (project_id,qid,body,now,now))
        _event(con,project_id,"question",qid,now)
        result = _serialize(con,_row(con,project_id))
        result["created_question_id"] = qid
        return result


def answer_question(project_id: str, question_id: str, answer: str) -> dict[str, Any]:
    if not answer.strip():
        raise StateError("答案不能为空")
    now = int(time.time())
    with _connect() as con:
        con.execute("BEGIN IMMEDIATE")
        _row(con,project_id)
        old = con.execute("SELECT status FROM questions WHERE project_id=? AND id=?",(project_id,question_id)).fetchone()
        if not old or old["status"] != "pending":
            raise StateError("问题不存在或已处理")
        con.execute("UPDATE questions SET status='answered',answer=?,updated_at=? WHERE project_id=? AND id=?",
                    (answer.strip()[:4000],now,project_id,question_id))
        _event(con,project_id,"answer",question_id,now)
        return _serialize(con,_row(con,project_id))


def claim_question_notification(project_id: str, question_id: str) -> tuple[bool, str]:
    """Reserve one send attempt before network I/O; never auto-retry ambiguous sends."""
    now = int(time.time())
    event_id = f"{project_id}:{question_id}"
    with _connect() as con:
        con.execute("BEGIN IMMEDIATE")
        question = con.execute("SELECT id FROM questions WHERE project_id=? AND id=?", (project_id, question_id)).fetchone()
        if not question:
            raise StateError("问题不存在")
        old = con.execute("SELECT delivery_state FROM question_notifications WHERE event_id=?", (event_id,)).fetchone()
        if old:
            return False, old["delivery_state"]
        attempted = con.execute("SELECT count(*) FROM question_notifications WHERE attempted_at>=?", (now-86400,)).fetchone()[0]
        status = "suppressed_daily_cap" if attempted >= 20 else "sending"
        con.execute("INSERT INTO question_notifications VALUES(?,?,?,?,?)", (event_id,project_id,question_id,now,status))
        con.execute("UPDATE questions SET delivery_state=? WHERE project_id=? AND id=?", (status,project_id,question_id))
        return status == "sending", status


def finish_question_notification(project_id: str, question_id: str, delivery_state: str) -> dict[str, Any]:
    if delivery_state not in {"hook_accepted", "rejected", "uncertain", "too_long"}:
        raise StateError("无效通知状态")
    event_id = f"{project_id}:{question_id}"
    now = int(time.time())
    with _connect() as con:
        con.execute("BEGIN IMMEDIATE")
        con.execute("UPDATE question_notifications SET delivery_state=? WHERE event_id=?", (delivery_state,event_id))
        con.execute("UPDATE questions SET delivery_state=?,updated_at=? WHERE project_id=? AND id=?", (delivery_state,now,project_id,question_id))
        return _serialize(con,_row(con,project_id))


def events(project_id: str) -> list[dict]:
    with _connect() as con:
        _row(con,project_id)
        return [dict(e) for e in con.execute("SELECT at,kind,detail FROM events WHERE project_id=? ORDER BY id",(project_id,))]


def _project_folder(project_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}", project_id):
        raise StateError("无效工程ID，拒绝构造恢复路径")
    return _path().parent / "projects" / project_id


def checkpoint(project_id: str, blackboard: dict, *, expected_version: int, note: str) -> dict:
    """Save a complete board with optimistic concurrency and an append-only event.

    Requirements cannot silently disappear. This validates evidence structure,
    not the truth of user-supplied observations. External results still need
    independent verification; no board task lifecycle is consulted.
    """
    note = _required_text(note, "本次变化/决策说明")
    if type(expected_version) is not int:
        raise StateError("checkpoint必须携带读回的expected_version")
    now = int(time.time())
    with _connect() as con:
        con.execute("BEGIN IMMEDIATE")
        row = _row(con, project_id)
        _check_version(row, expected_version)
        if row["status"] in {"completed", "cancelled"}:
            raise StateError("已结束工程只读；不能改写历史验收")
        project = _serialize(con, row)
        try:
            board = _board.normalize(blackboard, project["blackboard"], project, now)
        except (ValueError, TypeError, KeyError) as exc:
            raise StateError(str(exc)) from exc
        con.execute("UPDATE projects SET blackboard_json=?,version=version+1,updated_at=? WHERE id=?",
                    (json.dumps(board, ensure_ascii=False), now, project_id))
        event_detail = json.dumps({"note": note, "run_id": row["last_run_id"], "blackboard": board}, ensure_ascii=False)
        _event(con, project_id, "checkpoint", event_detail, now)
        journal = [dict(e) for e in con.execute(
            "SELECT id,project_id,at,kind,detail FROM events WHERE project_id=? ORDER BY id", (project_id,))]
        try:
            _board.materialize(_project_folder(project_id), _serialize(con, _row(con, project_id)), journal)
        except OSError as exc:
            raise StateError("黑板校验通过但本地文件不可写，未提交数据库；先修复投影目录再重试") from exc
        return _serialize(con, _row(con, project_id))


def _wake_marker(project: dict) -> str:
    return f"[cybernetics:{project['id']}:{project['last_run_id']}]"


def _wake_store():
    try:
        return importlib.import_module("tui_gateway.session_wake")
    except ImportError as exc:
        raise StateError("当前Hermes运行时缺同会话唤醒模块；黑板可恢复，但未建立自动接续。先修复运行能力，不改用异会话cron冒充") from exc


def _wake_observations(project: dict) -> list[dict]:
    marker = _wake_marker(project)
    if not project["wake_ids"] and project["status"] != "running":
        return []
    try:
        session_wake = _wake_store()
    except StateError as exc:
        return [{"id": job_id, "owned_current_run": False, "state": "unavailable", "error": str(exc)}
                for job_id in project["wake_ids"]]
    jobs = {}
    for job_id in project["wake_ids"]:
        job = session_wake.get(job_id)
        if job:
            jobs[job["id"]] = job
    if project["status"] == "running":
        # Recover jobs left by a crash after native create but before attachment.
        for job in session_wake.list(project["session_id"]):
            if job["prompt"].startswith(marker + "\n"):
                jobs[job["id"]] = job
    results = []
    for job in jobs.values():
        owned = bool(job["session_id"] == project["session_id"] and job["prompt"].startswith(marker + "\n"))
        results.append({"id": job["id"], "owned_current_run": owned, "attached": job["id"] in project["wake_ids"],
                        "state": job["state"], "due_at": job["due_at"], "last_run_at": job["last_run_at"],
                        "claim_token": bool(job.get("claim_token"))})
    for job_id in project["wake_ids"]:
        if job_id not in jobs:
            results.append({"id": job_id, "owned_current_run": False, "attached": True, "state": "missing",
                            "due_at": None, "last_run_at": None, "claim_token": False})
    return results


def recover(project_id: str) -> dict:
    """Recover from SQLite and local files, never from model memory.

    This does not run a model or dispatch work. Repeated reads are not progress,
    and no idle counter can automatically complete or cancel the project.
    """
    project = get(project_id)
    wakes = _wake_observations(project)
    backend_live = False
    if wakes:
        try:
            backend_live = _wake_store().backend_recent()
        except StateError:
            pass  # the explicit capability gap is included in wakes
    waiting = [w for w in wakes if backend_live and w["owned_current_run"] and (
        w["state"] == "pending" or (w["state"] == "claimed" and w["claim_token"] and not w["last_run_at"]))]
    stale_claims = [w for w in wakes if backend_live and w["owned_current_run"]
                    and w["state"] == "claimed" and (not w["claim_token"] or w["last_run_at"])]
    decision = _board.continuation(project, waiting)
    if stale_claims and decision["action"] == "WAIT_WITH_RESUME":
        decision.update(action="REPAIR_CONTINUITY", may_end_turn=False,
                        reason="已执行过的唤醒处于claimed但未回pending；查调度complete/故障，不误报等待")
    elif stale_claims and not waiting:
        decision.update(action="REPAIR_CONTINUITY", may_end_turn=False,
                        reason="唤醒claim异常，需核对调度记录或取消后显式重建；不重放副作用")
    if decision["action"] == "READY_FOR_REVIEW":
        check = _completion_check(project)
        if not check["ready"]:
            decision.update(action="REPAIR_EVIDENCE", reason="黑板验收已填，但已登记的子Agent产物/独立复核尚未通过",
                            completion_gaps=check["blockers"])
    return {"project": project, "continuation": decision, "wakes": wakes, "backend_recent": backend_live,
            "stale_claims": [w["id"] for w in stale_claims],
            "recovery_files": [str(_project_folder(project_id) / n)
                               for n in ("BLACKBOARD.md", "checkpoint.json", "events.jsonl")]}


def renew(project_id: str, *, charter: str, expected_version: int) -> dict:
    """Explicitly confirmed new window; same project and lifetime question cap."""
    charter = _required_text(charter, "新窗口用户确认的主干", 12000)
    if type(expected_version) is not int:
        raise StateError("续窗必须携带expected_version")
    now = int(time.time())
    with _connect() as con:
        con.execute("BEGIN IMMEDIATE")
        row = _row(con, project_id)
        _check_version(row, expected_version)
        if row["status"] != "expired":
            raise StateError("只有窗口已到期的工程可显式续窗；不自动延长授权")
        project = _serialize(con, row)
        _cancel_owned_wakes(con, project)
        board = project["blackboard"]
        _event(con, project_id, "window_checkpoint", json.dumps({"run_id": row["last_run_id"],
               "blackboard": board}, ensure_ascii=False), now)
        for case in board["acceptance"]:
            case.update(status="NOT_RUN", actual="", evidence=[], run_id="")
        for branch in board["branches"]:
            if branch["status"] == "done":
                branch.update(status="todo", next_action="新窗口复查已有成果及验收证据，不盲目重复业务动作")
        con.execute("UPDATE projects SET status='running',charter=?,window_started_at=?,deadline_at=?,"
                    "last_run_id=?,blackboard_json=?,version=version+1,updated_at=? WHERE id=?",
                    (charter, now, now + MAX_WINDOW_SECONDS, uuid.uuid4().hex,
                     json.dumps(board, ensure_ascii=False), now, project_id))
        _event(con, project_id, "window_renewed", "用户显式确认新窗口；保留原目标、工程ID和问题累计", now)
        return _serialize(con, _row(con, project_id))


def _cancel_owned_wakes(con, project):
    """Cancel only attached jobs with our exact project/session marker."""
    if not project["wake_ids"] and not project.get("last_run_id"):
        return []
    try:
        session_wake = _wake_store()
    except StateError as exc:
        return [{"id": job_id, "state": "unavailable", "error": str(exc)} for job_id in project["wake_ids"]]
    marker = _wake_marker(project)
    jobs = {}
    for job_id in project["wake_ids"]:
        job = session_wake.get(job_id)
        if job:
            jobs[job["id"]] = job
    # A crash can leave native state committed before project attachment;
    # terminal transitions hand us the post-transition status, so scan unconditionally.
    for job in session_wake.list(project["session_id"]):
        if job["prompt"].startswith(marker + "\n"):
            jobs[job["id"]] = job
    results = []
    for job in jobs.values():
        if (job and job["session_id"] == project["session_id"]
                and job["prompt"].startswith(f"[cybernetics:{project['id']}:")
                and job["state"] in {"pending", "claimed"}):
            session_wake.cancel(job["id"])
            observed = session_wake.get(job["id"])
            results.append({"id": job["id"], "state": observed["state"]})
    if results:
        _event(con, project["id"], "wakes_cancelled", json.dumps(results), int(time.time()))
    return results


def cancel_wakes(project_id: str) -> dict:
    with _connect() as con:
        con.execute("BEGIN IMMEDIATE")
        cancelled = _cancel_owned_wakes(con, _serialize(con, _row(con, project_id)))
    return {"project": get(project_id), "cancelled": [r for r in cancelled if r["state"] == "cancelled"],
            "errors": [r for r in cancelled if r.get("error")],
            "running_tools_interrupted": False}


def ensure_wake(project_id: str, *, minutes: int = 10) -> dict:
    """Explicit opt-in; native persisted wake, not a second scheduler.

    Queue acceptance is not model execution. A backend is still needed.
    Retry adopts our marker after a crash between job creation and attachment;
    it must not replay an uncertain model/tool action.
    """
    if type(minutes) is not int or not 1 <= minutes <= 600:
        raise StateError("接续间隔须为1-600整数分钟")
    session_wake = _wake_store()
    with _connect() as con:
        con.execute("BEGIN IMMEDIATE")
        row = _row(con, project_id)
        if row["status"] != "running":
            raise StateError("仅已确认且窗口内的running工程可创建接续")
        project = _serialize(con, row)
        session_db = get_hermes_home() / "state.db"
        if not session_db.is_file():
            raise StateError("同会话接续要求已持久化的Hermes会话")
        db = sqlite3.connect(session_db.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            if not db.execute("SELECT 1 FROM sessions WHERE id=?", (project["session_id"],)).fetchone():
                raise StateError("目标Hermes会话不存在，不能伪称同会话唤醒")
        finally:
            db.close()
        marker = _wake_marker(project)
        existing = [j for j in session_wake.list(project["session_id"]) if j["prompt"].startswith(marker + "\n")]
        if len(existing) > 1:
            raise StateError("同一run出现多个接续，先核查并cancel-wakes，不自动重复调度")
        if existing:
            job = existing[0]
            if job["state"] == "claimed" and job.get("claim_token") and not job.get("last_run_at"):
                # A claimed-but-executing current wake still exists; do not create a duplicate.
                pass
        else:
            count = int((project["deadline_at"] - time.time()) // (minutes * 60))
            if count < 1:
                raise StateError("剩余窗口不足一个接续间隔；继续当前工作或保存断点，不暗中延长授权")
            prompt = (f"{marker}\n本工程的有界接续，不是新任务。先加载agent-engineering-cybernetics skill，"
                      f"执行 hermes cybernetics recover {project_id}；读取返回的BLACKBOARD.md、checkpoint.json和events.jsonl。"
                      f"预期run_id={project['last_run_id']}，deadline_at={project['deadline_at']}。"
                      "核对工程/run/状态与现场；不是当前run或不再running则不派工，取消本工程接续。"
                      "仍有已授权可执行项必须继续，优先主线；主线受阻推进独立支线。"
                      "用户沉默、阶段完成、巡检次数都不是收尾理由；等待要有真实恢复条件。"
                      "未达全部验收不得宣称完成；不盲重放不确定副作用。更新黑板与实测证据再判断继续/交接。")
            job = session_wake.create(project["session_id"], prompt, f"every {minutes}m", count)
        observed = session_wake.get(job["id"])
        if not observed or observed["session_id"] != project["session_id"]:
            raise StateError("接续写后核验失败；先核查store，不盲重建")
        ids = project["wake_ids"]
        if job["id"] not in ids:
            ids.append(job["id"])
            con.execute("UPDATE projects SET wake_ids_json=?,version=version+1,updated_at=? WHERE id=?",
                        (json.dumps(ids), int(time.time()), project_id))
            _event(con, project_id, "wake_attached", json.dumps({"id": job["id"], "run_id": row["last_run_id"]}), int(time.time()))
        result = {"project": _serialize(con, _row(con, project_id)), "wake": observed,
                  "backend_recent": session_wake.backend_recent(), "execution_verified": False}
    return result


# --- T3 P0 Fix: Persistent reservation management for cross-process idempotency ---

def get_persistent_reservation(con, project_id: str, idempotency_key: str) -> dict | None:
    """Return the one live reservation or raise when historical rows are ambiguous."""
    conflict = con.execute(
        "SELECT reason FROM reservation_conflicts WHERE project_id=? AND idempotency_key=?",
        (project_id, idempotency_key),
    ).fetchone()
    if conflict:
        raise StateError(f"预留记录存在历史重复冲突，禁止自动重放/结算：{conflict['reason']}")
    rows = con.execute(
        "SELECT * FROM reservations WHERE project_id=? AND idempotency_key=? AND legacy_duplicate=0",
        (project_id, idempotency_key),
    ).fetchall()
    if len(rows) > 1:
        raise StateError("预留记录唯一性约束损坏；拒绝歧义读写")
    return dict(rows[0]) if rows else None


def create_persistent_reservation(con, project_id: str, request_id: str, idempotency_key: str,
                                   route: str, estimated_cost_cny: float | None,
                                   billing_class: str = "pay_per_use", pool: str = "",
                                   authorization_grant_id: str = "") -> dict:
    """Create one reservation in the caller's BEGIN IMMEDIATE transaction."""
    reservation_id = f"rsv_{uuid.uuid4().hex[:16]}"
    now = int(time.time())
    cost_undecided = estimated_cost_cny is None
    con.execute(
        """INSERT INTO reservations
           (id, project_id, request_id, idempotency_key, route, estimated_cost_cny,
            cost_undecided, created_at, billing_class, pool, authorization_grant_id)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (reservation_id, project_id, request_id, idempotency_key, route,
         estimated_cost_cny, 1 if cost_undecided else 0, now, billing_class, pool,
         authorization_grant_id),
    )
    return {
        "id": reservation_id, "project_id": project_id, "request_id": request_id,
        "idempotency_key": idempotency_key, "route": route,
        "estimated_cost_cny": estimated_cost_cny, "cost_undecided": cost_undecided,
        "billing_class": billing_class, "pool": pool,
        "authorization_grant_id": authorization_grant_id, "settled": False,
    }


def settle_persistent_reservation(con, project_id: str, idempotency_key: str,
                                   reservation_id: str, request_id: str,
                                   actual_cost_cny: float) -> dict | None:
    """Settle exactly one reservation; rowcount is the atomicity assertion."""
    now = int(time.time())
    cursor = con.execute(
        """UPDATE reservations
           SET actual_cost_cny=?, settled=1, cost_undecided=0, settled_at=?, version=version+1
           WHERE id=? AND project_id=? AND request_id=? AND idempotency_key=?
             AND settled=0 AND legacy_duplicate=0 AND billing_class='pay_per_use'""",
        (actual_cost_cny, now, reservation_id, project_id, request_id, idempotency_key),
    )
    if cursor.rowcount != 1:
        return None
    row = con.execute("SELECT * FROM reservations WHERE id=?", (reservation_id,)).fetchone()
    return dict(row) if row else None


def reconcile_spent_from_reservations(con, project_id: str) -> float:
    """Compute committed cents from settled actuals + unsettled known estimates."""
    row = con.execute(
        """SELECT
             COALESCE(SUM(CASE WHEN settled=1 AND actual_cost_cny IS NOT NULL THEN actual_cost_cny ELSE 0 END), 0.0)
             + COALESCE(SUM(CASE WHEN settled=0 AND cost_undecided=0 AND estimated_cost_cny IS NOT NULL THEN estimated_cost_cny ELSE 0 END), 0.0)
             AS total
           FROM reservations WHERE project_id=?""",
        (project_id,),
    ).fetchone()
    total = float(row["total"]) if row and row["total"] is not None else 0.0
    return round(total + 1e-9, 2)
