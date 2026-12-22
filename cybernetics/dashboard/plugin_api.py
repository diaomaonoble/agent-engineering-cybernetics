"""Authenticated Dashboard API for opt-in project control state."""
from __future__ import annotations
import os

import importlib.util
import json
import random
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

_source = Path(__file__).resolve().parents[1] / "state.py"
_spec = importlib.util.spec_from_file_location("hermes_agent_cybernetics_state", _source)
assert _spec is not None and _spec.loader is not None
state = sys.modules.get(_spec.name)
if state is None:
    state = importlib.util.module_from_spec(_spec)
    sys.modules[_spec.name] = state
    _spec.loader.exec_module(state)

router = APIRouter()
NOTIFICATION_TARGET = os.environ.get("AEC_NOTIFY_TARGET", "")
WXHOOK_SEND_TEXT = os.environ.get("AEC_NOTIFY_WEBHOOK", "")
_notification_lock = threading.Lock()
_last_notification_at = 0.0


class Start(BaseModel):
    session_id: str = Field(min_length=1, max_length=200)
    goal: str = Field(default="", max_length=8000)


class Change(BaseModel):
    target: str
    charter: str = Field(default="", max_length=12000)
    expected_version: int | None = None


class Question(BaseModel):
    body: str = Field(min_length=1, max_length=4000)
    notify: bool = False  # explicit opt-in; local queue never implies permission to send


class Answer(BaseModel):
    answer: str = Field(min_length=1, max_length=4000)

class Evidence(BaseModel):
    branch_id: str = Field(min_length=1, max_length=100)
    artifact_path: str = Field(min_length=1, max_length=4096)
    producer: str = Field(min_length=1, max_length=200)
    summary: str = Field(min_length=1, max_length=4000)
    expected_version: int | None = None


class Verification(BaseModel):
    verifier: str = Field(min_length=1, max_length=200)
    report_path: str = Field(min_length=1, max_length=4096)
    summary: str = Field(min_length=1, max_length=4000)
    expected_version: int | None = None


class Checkpoint(BaseModel):
    blackboard: dict
    expected_version: int = Field(strict=True, ge=1)
    note: str = Field(min_length=1, max_length=4000)


class Renewal(BaseModel):
    charter: str = Field(min_length=1, max_length=12000)
    expected_version: int = Field(strict=True, ge=1)


class Wake(BaseModel):
    minutes: int = Field(default=10, strict=True, ge=1, le=600)


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except state.StateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def _send_notification(request: urllib.request.Request) -> dict:
    """Serialize notifier sends with the bridge's conservative 3-8s pacing window."""
    global _last_notification_at
    with _notification_lock:
        if _last_notification_at:
            delay = random.uniform(3, 8) - (time.monotonic() - _last_notification_at)
            if delay > 0:
                time.sleep(delay)
        _last_notification_at = time.monotonic()
        with urllib.request.urlopen(request, timeout=8) as response:
            return json.loads(response.read().decode("utf-8"))


@router.get("/session/{session_id}")
def by_session(session_id: str):
    return {"project": _call(state.by_session, session_id)}


@router.post("/projects")
def create(body: Start):
    return {"project": _call(state.create, body.session_id, body.goal)}


@router.get("/projects")
def list_all(limit: int = 30):
    return {"projects": _call(state.list_projects, limit)}


@router.get("/projects/{project_id}")
def get(project_id: str):
    return {"project": _call(state.get, project_id)}


@router.post("/projects/{project_id}/state")
def change(project_id: str, body: Change):
    return {"project": _call(state.transition, project_id, body.target,
                             charter=body.charter, expected_version=body.expected_version)}


@router.post("/projects/{project_id}/questions")
def question(project_id: str, body: Question):
    project = _call(state.add_question, project_id, body.body)
    question_id = project.pop("created_question_id")
    if not body.notify:
        return {"project": project, "notification": "local_only"}
    claimed, delivery = _call(state.claim_question_notification, project_id, question_id)
    if not claimed:
        project = _call(state.get, project_id)
    if claimed:
        if len(body.body) > 2600:
            delivery = "too_long"
        else:
            payload = {"wxid": NOTIFICATION_TARGET, "msg": (
                f"【工程关键问题】项目 {project_id[:8]} / {question_id}\n"
                f"{body.body}\n\n请在 Agent 工程控制论面板或 Hermes 主会话查看并处理。"
            )}
            request = urllib.request.Request(
                WXHOOK_SEND_TEXT,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                result = _send_notification(request)
                delivery = "hook_accepted" if result.get("errCode") == 1 else "rejected"
            except (TimeoutError, urllib.error.URLError):
                delivery = "uncertain"
            except (OSError, ValueError, json.JSONDecodeError):
                delivery = "uncertain"
        project = _call(state.finish_question_notification, project_id, question_id, delivery)
    return {"project": project, "notification": delivery}


@router.post("/projects/{project_id}/questions/{question_id}/answer")
def answer(project_id: str, question_id: str, body: Answer):
    return {"project": _call(state.answer_question, project_id, question_id, body.answer)}



@router.post("/projects/{project_id}/evidence")
def evidence(project_id: str, body: Evidence):
    return {"project": _call(state.record_evidence, project_id, **body.model_dump())}


@router.post("/projects/{project_id}/evidence/{evidence_id}/verify")
def verify(project_id: str, evidence_id: str, body: Verification):
    return {"project": _call(state.verify_evidence, project_id, evidence_id, **body.model_dump())}


@router.get("/projects/{project_id}/completion-check")
def completion_check(project_id: str):
    return _call(state.completion_check, project_id)


@router.get("/projects/{project_id}/progress")
def progress(project_id: str):
    return _call(state.progress, project_id)


@router.get("/projects/{project_id}/events")
def events(project_id: str):
    return {"events": _call(state.events, project_id)}


@router.post("/projects/{project_id}/checkpoint")
def checkpoint(project_id: str, body: Checkpoint):
    return {"project": _call(state.checkpoint, project_id, **body.model_dump())}


@router.get("/projects/{project_id}/recover")
def recover(project_id: str):
    return _call(state.recover, project_id)


@router.post("/projects/{project_id}/renew")
def renew(project_id: str, body: Renewal):
    return {"project": _call(state.renew, project_id, **body.model_dump())}


@router.post("/projects/{project_id}/wake")
def wake(project_id: str, body: Wake):
    return _call(state.ensure_wake, project_id, minutes=body.minutes)


@router.post("/projects/{project_id}/cancel-wakes")
def cancel_wakes(project_id: str):
    return _call(state.cancel_wakes, project_id)
