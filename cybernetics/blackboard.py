"""Pure blackboard validation, continuation decisions, and crash-repairable files.

SQLite is authoritative. Files are local recovery projections, not a second
scheduler, a second source of truth, or a replacement for live verification.
"""
from __future__ import annotations

import copy
import json
import os
import re
import uuid
from pathlib import Path

SCHEMA_VERSION = 1
BRANCH_STATES = {"todo", "running", "waiting", "blocked", "done"}


def empty():
    return {"schema_version": SCHEMA_VERSION, "baseline": "v1", "notes": "",
            "branches": [], "acceptance": [], "last_progress_at": None}


def _text(value, label, required=False, limit=8000):
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise ValueError(f"无效{label}")
    return value.strip()


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", value):
        raise ValueError("主支线/验收ID必须是1-80位字母数字、下划线或连字符")
    return value


def _evidence(value):
    if not isinstance(value, list) or len(value) > 50:
        raise ValueError("证据必须是有界的路径/URL/记录ID列表")
    return [_text(v, "证据", True, 2000) for v in value]


def passed(case, project, board):
    return (case.get("status") == "PASS" and bool(case.get("actual", "").strip())
            and bool(case.get("evidence")) and case.get("run_id") == project.get("last_run_id")
            and case.get("baseline") == board.get("baseline"))


def normalize(data, previous, project, now):
    if not isinstance(data, dict) or len(json.dumps(data, ensure_ascii=False)) > 180000:
        raise ValueError("黑板须为不超过180000字符的JSON对象")
    allowed = set(empty())
    if set(data) - allowed:
        raise ValueError(f"未知黑板字段：{sorted(set(data) - allowed)}")
    board = empty()
    board["baseline"] = _text(data.get("baseline", "v1"), "基线版本", True, 200)
    board["notes"] = _text(data.get("notes", ""), "恢复上下文", limit=20000)
    branches = data.get("branches", [])
    cases = data.get("acceptance", [])
    if not isinstance(branches, list) or not 1 <= len(branches) <= 100:
        raise ValueError("黑板须有1-100条主支线")
    if not isinstance(cases, list) or not 1 <= len(cases) <= 300:
        raise ValueError("黑板须有1-300条验收项")
    ids = set()
    for source in branches:
        if not isinstance(source, dict):
            raise ValueError("分支须为对象")
        keys = {"id", "kind", "title", "status", "required", "depends_on", "next_action",
                "blocker", "block_kind", "resume_when", "evidence"}
        if set(source) - keys:
            raise ValueError("未知分支字段")
        b = copy.deepcopy(source)
        bid = _id(b.get("id"))
        if bid in ids:
            raise ValueError("分支ID重复")
        ids.add(bid)
        if b.get("kind") not in {"main", "side"} or b.get("status") not in BRANCH_STATES:
            raise ValueError("分支类型或状态无效")
        b["title"] = _text(b.get("title"), "分支标题", True, 1000)
        b["required"] = b.get("required", True)
        if type(b["required"]) is not bool:
            raise ValueError("required须为布尔值")
        deps = b.setdefault("depends_on", [])
        if not isinstance(deps, list) or len(deps) != len(set(deps)):
            raise ValueError("依赖必须是不重复ID列表")
        for dep in deps:
            _id(dep)
        for k in ("next_action", "blocker", "block_kind", "resume_when"):
            b[k] = _text(b.get(k, ""), k, limit=4000)
        b["evidence"] = _evidence(b.get("evidence", []))
        if b["status"] != "done" and not b["next_action"]:
            raise ValueError("未完成分支必须保留下一动作")
        if b["status"] in {"waiting", "blocked"} and not b["resume_when"]:
            raise ValueError("等待/阻塞须有恢复条件")
        if b["status"] == "blocked" and (not b["blocker"] or not b["evidence"]
                or b["block_kind"] not in {"dependency", "needs_input", "capability", "transient"}):
            raise ValueError("阻塞须有具体原因、分类及证据，不能只写‘等用户’")
        board["branches"].append(b)
    if not any(b["kind"] == "main" and b["required"] for b in board["branches"]):
        raise ValueError("至少保留一条必做主线")
    graph = {b["id"]: b["depends_on"] for b in board["branches"]}
    visited, stack = set(), set()
    def visit(bid):
        if bid not in ids or bid in stack:
            raise ValueError("依赖不存在或有环")
        if bid in visited:
            return
        stack.add(bid)
        for dep in graph[bid]:
            visit(dep)
        stack.remove(bid)
        visited.add(bid)
    for bid in ids:
        visit(bid)
    cids = set()
    for source in cases:
        if not isinstance(source, dict):
            raise ValueError("验收项须为对象")
        keys = {"id", "branch_id", "criterion", "expected", "status", "actual", "evidence", "run_id", "baseline"}
        if set(source) - keys:
            raise ValueError("未知验收字段")
        c = copy.deepcopy(source)
        cid = _id(c.get("id"))
        if cid in cids or c.get("branch_id") not in ids:
            raise ValueError("验收ID重复或未关联有效分支")
        cids.add(cid)
        for k in ("criterion", "expected"):
            c[k] = _text(c.get(k), k, True)
        for k in ("actual", "run_id", "baseline"):
            c[k] = _text(c.get(k, ""), k)
        c["evidence"] = _evidence(c.get("evidence", []))
        if c.get("status") not in {"NOT_RUN", "PASS", "FAIL"}:
            raise ValueError("验收状态只接受NOT_RUN/PASS/FAIL")
        if c["status"] == "PASS" and not passed(c, project, board):
            raise ValueError("PASS须有实测/证据且属于本run和当前基线")
        board["acceptance"].append(c)
    for b in board["branches"]:
        linked = [c for c in board["acceptance"] if c["branch_id"] == b["id"]]
        if b["required"] and not linked:
            raise ValueError("必做分支缺验收项")
        if b["status"] == "done" and (not linked or not all(passed(c, project, board) for c in linked)):
            raise ValueError("分支完成必须先通过对应验收")
    # Ordinary checkpointing cannot erase the contract to manufacture success.
    new_branches = {b["id"]: b for b in board["branches"]}
    for old in previous.get("branches", []):
        new = new_branches.get(old["id"])
        if not new or (old["required"] and not new["required"]) or old["kind"] != new["kind"]:
            raise ValueError("普通checkpoint不能删除/降级已登记主支线；范围变更需另行确认并留痕")
    new_cases = {c["id"]: c for c in board["acceptance"]}
    for old in previous.get("acceptance", []):
        new = new_cases.get(old["id"])
        if not new or any(new[k] != old[k] for k in ("criterion", "expected", "branch_id")):
            raise ValueError("不能删除或改写验收预期迎合结果")
    def progress_signature(b):
        return ([{k: v.get(k) for k in ("id", "status", "evidence")} for v in b.get("branches", [])],
                b.get("acceptance", []), b.get("baseline"))
    board["last_progress_at"] = (now if progress_signature(board) != progress_signature(previous)
                                 else previous.get("last_progress_at"))
    return board


def completion_gaps(project):
    board = project.get("blackboard") or empty()
    required = [b for b in board["branches"] if b.get("required", True)]
    if not required or not board["acceptance"]:
        return ["尚未登记主线与验收，不得收尾"]
    gaps = []
    for b in required:
        cases = [c for c in board["acceptance"] if c["branch_id"] == b["id"]]
        if b["status"] != "done":
            gaps.append(f"分支{b['id']}未完成")
        if not cases or not all(passed(c, project, board) for c in cases):
            gaps.append(f"分支{b['id']}缺本轮当前版本验收证据")
    return gaps


def continuation(project, live_wakes=()):
    status = project["status"]
    result = {"action": "CONTINUE", "may_end_turn": False, "runnable_branches": [],
              "completion_gaps": completion_gaps(project), "reason": "未完成不得无故收尾"}
    if status in {"completed", "cancelled", "paused", "expired", "draft", "awaiting_confirmation"}:
        result.update(action={"completed": "STOP", "cancelled": "STOP", "paused": "PAUSED",
                              "expired": "WINDOW_EXPIRED", "draft": "NEEDS_CONFIRMATION",
                              "awaiting_confirmation": "NEEDS_CONFIRMATION"}[status], may_end_turn=True)
        result["reason"] = "运行边界有效；窗口结束不等于工程完成，保留断点"
        return result
    board = project.get("blackboard") or empty()
    if not board["branches"] or not board["acceptance"]:
        result.update(action="PLAN_REQUIRED", reason="先持久化主支线、下一动作和验收")
        return result
    if not result["completion_gaps"]:
        result.update(action="READY_FOR_REVIEW", reason="证据结构齐备；总控须独立复核后显式完成")
        return result
    by_id = {b["id"]: b for b in board["branches"]}
    runnable = [b for b in board["branches"] if b["status"] in {"todo", "running"}
                and all(by_id[d]["status"] == "done" for d in b["depends_on"])]
    runnable.sort(key=lambda b: b["kind"] != "main")
    if runnable:
        result["runnable_branches"] = [b["id"] for b in runnable]
        result["reason"] = "仍有可执行分支，阶段汇报、用户沉默或巡检次数不能成为结束理由"
        return result
    remaining = [b for b in board["branches"] if b["status"] != "done" and b["required"]]
    def external_root(bid, seen=frozenset()):
        branch = by_id[bid]
        if bid in seen:
            return False
        seen |= {bid}
        if branch["status"] == "blocked" and branch["block_kind"] in {"needs_input", "capability"}:
            return True
        if branch["status"] == "blocked" and branch["block_kind"] == "dependency":
            return bool(branch["depends_on"]) and all(external_root(dep, seen) for dep in branch["depends_on"])
        if branch["status"] in {"todo", "running"} and branch["depends_on"]:
            return all(external_root(dep, seen) for dep in branch["depends_on"])
        return False
    if remaining and all(external_root(b["id"]) for b in remaining):
        result.update(action="BLOCKED_EXTERNAL", may_end_turn=True,
                      reason="全部剩余必做项均有明确外部阻塞与恢复条件；只能交接，不能标完成")
    elif live_wakes:
        result.update(action="WAIT_WITH_RESUME", may_end_turn=True,
                      reason="等待已登记事件，由实际同会话唤醒接续；结束本回合不结束工程")
    else:
        result.update(action="REPAIR_CONTINUITY", reason="等待缺少有效接续句柄或依赖需重排；先修复接续再结束回合")
    return result


def _atomic(path, data):
    if path.exists() and path.read_bytes() == data:
        return
    tmp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with tmp.open("wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def materialize(folder: Path, project, events):
    folder.mkdir(parents=True, exist_ok=True)
    envelope = {"schema_version": SCHEMA_VERSION, "project": project,
                "last_event_id": events[-1]["id"] if events else None}
    _atomic(folder / "checkpoint.json", (json.dumps(envelope, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    log = folder / "events.jsonl"
    journal = b"".join((json.dumps(e, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8") for e in events)
    old = log.read_bytes() if log.exists() else b""
    if not journal.startswith(old):
        os.replace(log, log.with_name(log.name + ".corrupt-" + uuid.uuid4().hex))
        old = b""
    if len(journal) > len(old) or not log.exists():
        with log.open("ab") as f:
            f.write(journal[len(old):])
            f.flush()
            os.fsync(f.fileno())
    board = project["blackboard"]
    def cell(value):
        return str(value).replace("|", "\\|").replace("\n", "<br>")
    lines = ["# 工程本地黑板", "", "自动生成；通过 cybernetics checkpoint 更新，勿直接改本投影。",
             "SQLite是权威状态，文件是压缩/重启后的恢复入口；日志追加且保留历史。", "",
             f"- project_id: {project['id']}", f"- session_id: {project['session_id']}",
             f"- run_id: {project['last_run_id']}", f"- 状态: {project['status']} / version: {project['version']}",
             f"- 窗口截止(epoch): {project['deadline_at']}", f"- 基线: {board['baseline']}",
             f"- 最近实质进展(epoch): {board['last_progress_at']}", "", "## 原始目标", project["original_goal"],
             "", "## 已确认主干", project["charter"], "", "## 恢复上下文 / 决策与未知", board["notes"],
             "", "## 主线与支线", "|ID|类型|标题|状态|必做|依赖|下一动作|阻塞/恢复条件|证据|",
             "|---|---|---|---|---|---|---|---|---|"]
    for b in board["branches"]:
        lines.append("|" + "|".join(cell(v) for v in (b["id"], b["kind"], b["title"], b["status"], b["required"],
                      ", ".join(b["depends_on"]), b["next_action"], b["blocker"] + " / " + b["resume_when"],
                      ", ".join(b["evidence"]))) + "|")
    lines += ["", "## 验收：预期与实测分开", "|ID/分支|要求/预期|状态|实测|run/基线|证据|", "|---|---|---|---|---|---|"]
    for c in board["acceptance"]:
        lines.append("|" + "|".join(cell(v) for v in (c["id"] + "/" + c["branch_id"], c["criterion"] + ": " + c["expected"],
                      c["status"], c["actual"], c["run_id"] + "/" + c["baseline"], ", ".join(c["evidence"]))) + "|")
    lines += ["", "## 关键问题 / 子Agent产物", json.dumps({"questions": project["questions"], "evidence": project["evidence"]}, ensure_ascii=False, indent=2),
              "", "## 持续推进纪律", "有已授权可执行项就继续。异步交接不等于工程完成；等待须有恢复条件与真实接续句柄。",
              "压缩/重启后先运行 recover，复查易变现场；不靠旧摘要、不重放不确定副作用。",
              "过期保留断点，显式续窗保持同一工程和问题累计；沉默不是续权限。", ""]
    _atomic(folder / "BLACKBOARD.md", "\n".join(lines).encode("utf-8"))
