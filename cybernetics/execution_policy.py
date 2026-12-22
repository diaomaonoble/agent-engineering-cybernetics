"""Project-level execution policy: cash cap, authorization and atomic reservation.

T3 P0 Fixes:
1. Persistent cross-process idempotency via SQLite reservations table
2. True settlement with SQLite write and actual cost tracking
3. Unknown costs: reject if no credible upper bound, or maintain undecided until settled
4. Default deny: empty allowed_routes = reject all routes
5. Amount validation: reject NaN, Infinity, negative values
6. Stale reservation: recheck project status before returning cached result
"""
from __future__ import annotations
import hmac
import importlib.util
import json
import math
import os
import sys
import threading
import time
import uuid
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

def _bootstrap_hermes_import_path():
    """Resolve Hermes from the assigned workspace/install, never a machine path."""
    candidates = []
    workspace = os.environ.get("WORKSPACE_ROOT")
    if workspace:
        root = Path(workspace).expanduser().resolve()
        candidates.append(root)
        candidates.append(root / "hermes-agent")
        candidates.extend(parent / "hermes-agent" for parent in root.parents)
    plugin_root = Path(__file__).resolve()
    candidates.append(plugin_root.parents[2] / "hermes-agent")
    for candidate in candidates:
        if (candidate / "hermes_cli").is_dir():
            resolved = str(candidate)
            if resolved not in sys.path:
                sys.path.insert(0, resolved)
            return candidate
    # A normal package installation may already expose hermes_cli on sys.path.
    if importlib.util.find_spec("hermes_cli") is None:
        raise ImportError("Cannot locate hermes-agent; set WORKSPACE_ROOT or install the package")
    return None

_bootstrap_hermes_import_path()

_spec = importlib.util.spec_from_file_location('cybernetics_state', str(Path(__file__).parent / 'state.py'))

_state = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_state)


class ExecutionPolicyError(ValueError):
    pass


# In-process cache only for speed; persistent truth is in SQLite
_reservations = {}
_reservations_lock = threading.Lock()


def _money_cents(value: Any) -> int | None:
    """Return exact minor currency units; reject booleans and sub-cent precision."""
    if value is None:
        return None
    if isinstance(value, bool) or isinstance(value, (str, bytes)):
        raise ValueError("金额必须是数值且精确到分")
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError("金额格式无效") from exc
    if not amount.is_finite() or amount < 0:
        raise ValueError("金额必须是有限非负数")
    cents = amount * 100
    if cents != cents.to_integral_value():
        raise ValueError("金额最多精确到0.01元")
    return int(cents)


def _is_valid_amount(value: Any) -> bool:
    """Validate a nonnegative finite amount with at most two decimal places."""
    if value is None:
        return True
    try:
        _money_cents(value)
        return True
    except ValueError:
        return False


def _auth_secret() -> bytes:
    secret = os.environ.get("HERMES_CYBERNETICS_AUTH_HMAC_KEY", "")
    if len(secret.encode("utf-8")) < 32:
        raise ExecutionPolicyError(
            "缺少受信授权验证密钥；按量及固定预付路线均拒绝，不会自动生成密钥"
        )
    return secret.encode("utf-8")


def _canonical_claims(payload: dict) -> bytes:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def _verified_grant(envelope, expected_project_id=None):
    """Verify an externally signed, time-bounded authorization envelope."""
    if isinstance(envelope, str):
        try:
            envelope = json.loads(envelope)
        except (TypeError, json.JSONDecodeError) as exc:
            raise ExecutionPolicyError("授权凭证不是有效JSON") from exc
    if not isinstance(envelope, dict) or set(envelope) != {"payload", "signature"}:
        raise ExecutionPolicyError("授权凭证结构无效")
    payload, signature = envelope["payload"], envelope["signature"]
    if not isinstance(payload, dict) or not isinstance(signature, str):
        raise ExecutionPolicyError("授权凭证缺少签名声明")
    try:
        expected = hmac.new(_auth_secret(), _canonical_claims(payload), "sha256").hexdigest()
    except (TypeError, ValueError) as exc:
        raise ExecutionPolicyError("授权声明无法规范化") from exc
    if not hmac.compare_digest(signature, expected):
        raise ExecutionPolicyError("授权签名验证失败")

    required = ("grant_id", "project_id", "confirmed_by", "confirmation_id", "source",
                "version", "issued_at", "expires_at", "cash_cap_cny", "routes")
    if any(key not in payload for key in required):
        raise ExecutionPolicyError("授权凭证缺少必需字段")
    for key in ("grant_id", "project_id", "confirmed_by", "confirmation_id", "source"):
        value = payload[key]
        if not isinstance(value, str) or not value.strip():
            raise ExecutionPolicyError(f"授权字段无效：{key}")
    if expected_project_id is not None and payload["project_id"] != expected_project_id:
        raise ExecutionPolicyError("授权凭证不属于此项目")
    for key in ("version", "issued_at", "expires_at"):
        if type(payload[key]) is not int or payload[key] < 0:
            raise ExecutionPolicyError(f"授权字段无效：{key}")
    now = int(time.time())
    if payload["issued_at"] > now + 60 or payload["expires_at"] <= now or payload["expires_at"] <= payload["issued_at"]:
        raise ExecutionPolicyError("授权尚未生效或已过期")
    routes = payload["routes"]
    if not isinstance(routes, dict) or not routes:
        raise ExecutionPolicyError("授权路由映射必须为非空对象")
    normalized_routes = {}
    has_metered = False
    for route, details in routes.items():
        if not isinstance(route, str) or not route.strip() or not isinstance(details, dict):
            raise ExecutionPolicyError("授权路由声明无效")
        pool = details.get("pool")
        billing_class = details.get("billing_class")
        if not isinstance(pool, str) or not pool.strip() or billing_class not in {"pay_per_use", "fixed_prepaid"}:
            raise ExecutionPolicyError(f"授权路由缺少可信供应池/计费类别：{route}")
        normalized = {"pool": pool.strip(), "billing_class": billing_class}
        if billing_class == "pay_per_use":
            has_metered = True
        else:
            entitlement = details.get("entitlement_id")
            valid_until = details.get("valid_until")
            if not isinstance(entitlement, str) or not entitlement.strip() or type(valid_until) is not int:
                raise ExecutionPolicyError(f"固定预付路线缺少订阅权利证明：{route}")
            if valid_until <= now or valid_until > payload["expires_at"]:
                raise ExecutionPolicyError(f"固定预付路线权利已过期或超出授权期限：{route}")
            normalized.update({"entitlement_id": entitlement.strip(), "valid_until": valid_until})
        if set(details) - ({"pool", "billing_class", "entitlement_id", "valid_until"}):
            raise ExecutionPolicyError(f"授权路由包含未知字段：{route}")
        normalized_routes[route] = normalized
    cap = payload["cash_cap_cny"]
    if cap is not None:
        if not _is_valid_amount(cap) or _money_cents(cap) > 100_000_000:
            raise ExecutionPolicyError("授权现金cap无效（须在0至1000000.00元且精确到分）")
    elif has_metered:
        raise ExecutionPolicyError("按量路线没有现金cap；拒绝消费")
    return payload, normalized_routes


def _load_authorization(con, project):
    row = con.execute(
        "SELECT * FROM project_authorizations WHERE project_id=?", (project["id"],)
    ).fetchone()
    if not row or row["revoked_at"] is not None:
        raise ExecutionPolicyError("项目无可验证的活动用户授权；拒绝消费")
    envelope = {"payload": json.loads(row["claims_json"]), "signature": row["signature"]}
    payload, routes = _verified_grant(envelope, project["id"])
    if (payload["grant_id"] != row["grant_id"] or payload["version"] != row["grant_version"]
            or payload["issued_at"] != row["issued_at"] or payload["expires_at"] != row["expires_at"]):
        raise ExecutionPolicyError("持久授权记录与签名声明不一致")
    if payload["expires_at"] <= int(time.time()):
        raise ExecutionPolicyError("项目用户授权已过期；拒绝新消费")
    stored_routes = json.loads(project.get("allowed_routes_json", "[]"))
    if stored_routes != sorted(routes) or _money_cents(project.get("cash_cap_cny")) != _money_cents(payload["cash_cap_cny"]):
        raise ExecutionPolicyError("项目授权配置与签名凭证不一致；拒绝消费")
    return payload, routes



def _check_project_active(project):
    """Recheck project is active before any reservation or reuse."""
    if project["status"] not in {"running"}:
        raise ExecutionPolicyError(
            f"项目不在运行中（当前状态：{project['status']}）；暂停/过期工程不接受新请求"
        )
    if project.get('deadline_at') and time.time() >= project['deadline_at']:
        raise ExecutionPolicyError(f'项目窗口已到期；不延长授权')


def _check_cash_cap(project, cost):
    """Check a pay-per-use estimate against the cap in integer cents."""
    cap = project.get("cash_cap_cny")
    if cap is None:
        raise ExecutionPolicyError("项目未设置现金cap；禁止新增按量API消费")
    if cost is None:
        raise ExecutionPolicyError("未知费用无独立可信上界；拒绝请求")
    try:
        cost_cents = _money_cents(cost)
        cap_cents = _money_cents(cap)
        spent_cents = _money_cents(project.get("cash_spent_cny", 0.0))
    except ValueError as exc:
        raise ExecutionPolicyError(f"金额精度或范围无效：{exc}") from exc
    remaining_cents = cap_cents - spent_cents
    if cost_cents > remaining_cents:
        raise ExecutionPolicyError(
            f"预估费用{cost}CNY超过剩余额度{remaining_cents / 100:.2f}CNY；拒绝请求"
        )
    return remaining_cents / 100


def _check_allowed_routes(project, route):
    """Default deny: empty allowed_routes = reject ALL routes."""
    allowed = project.get('allowed_routes', [])
    if not allowed:
        raise ExecutionPolicyError(
            f"路由{route}未在授权白名单中；项目未设置任何授权路由（allowed_routes=[]）；默认拒绝"
        )
    if route not in allowed:
        raise ExecutionPolicyError(f"路由{route}不在授权范围内；未授权路线不得使用")


def _get_reservation_key(project_id, idempotency_key):
    return f'{project_id}:{idempotency_key}'


def reserve_for_request(project_id, request_id, estimated_cost_cny, route, idempotency_key):
    """Atomically verify authority, deduplicate and reserve one idempotent request."""
    if not isinstance(project_id, str) or not project_id.strip():
        raise ExecutionPolicyError("无效项目ID")
    if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 500:
        raise ExecutionPolicyError("无效请求ID")
    if not isinstance(idempotency_key, str) or not idempotency_key.strip() or len(idempotency_key) > 500:
        raise ExecutionPolicyError("无效幂等键")
    if not isinstance(route, str) or not route.strip():
        raise ExecutionPolicyError(f"无效路由：{route}")
    if not _is_valid_amount(estimated_cost_cny):
        raise ExecutionPolicyError(f"预估费用无效：{estimated_cost_cny}（须非负、有限且精确到分）")
    if estimated_cost_cny is not None:
        estimated_cost_cny = _money_cents(estimated_cost_cny) / 100

    res_key = _get_reservation_key(project_id, idempotency_key)
    with _state._connect() as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            row = _state._row(con, project_id)
            project = _state._serialize(con, row)
            _check_project_active(project)
            claims, routes = _load_authorization(con, project)
            route_claim = routes.get(route)
            if route_claim is None:
                raise ExecutionPolicyError(f"路由{route}无签名授权；默认拒绝")

            billing_class = route_claim["billing_class"]
            committed = _state.reconcile_spent_from_reservations(con, project_id)
            project["cash_spent_cny"] = committed
            if billing_class == "pay_per_use":
                existing = _state.get_persistent_reservation(con, project_id, idempotency_key)
                if existing is None:
                    remaining = _check_cash_cap(project, estimated_cost_cny)
                else:
                    if project.get("cash_cap_cny") is None:
                        raise ExecutionPolicyError("项目未设置现金cap；拒绝重放预留")
                    remaining = round(project["cash_cap_cny"] - committed, 2)
            else:
                if estimated_cost_cny is None or _money_cents(estimated_cost_cny) != 0:
                    raise ExecutionPolicyError("固定预付授权只接受签名权利范围内的零现金额度请求")
                if route_claim["valid_until"] <= int(time.time()):
                    raise ExecutionPolicyError("固定预付权益已到期；拒绝请求")
                remaining = None

            existing = _state.get_persistent_reservation(con, project_id, idempotency_key)
            if existing:
                same_cost = (_money_cents(existing.get("estimated_cost_cny"))
                             == _money_cents(estimated_cost_cny))
                if (existing.get("request_id") != request_id or not same_cost
                        or existing.get("route") != route
                        or existing.get("billing_class") != billing_class
                        or existing.get("pool") != route_claim["pool"]
                        or existing.get("authorization_grant_id") != claims["grant_id"]):
                    raise ExecutionPolicyError("幂等键冲突：请求、金额、路由、供应池或授权版本与原预留不一致")
                con.commit()
                return {
                    "reserved": True, "remaining_cny": remaining,
                    "cost_undecided": bool(existing.get("cost_undecided")),
                    "reservation_id": existing["id"],
                    "estimated_cost_cny": existing.get("estimated_cost_cny"),
                    "settled": bool(existing.get("settled")), "idempotent_return": True,
                    "billing_class": billing_class, "pool": route_claim["pool"],
                }

            reservation = _state.create_persistent_reservation(
                con, project_id, request_id, idempotency_key, route, estimated_cost_cny,
                billing_class=billing_class, pool=route_claim["pool"],
                authorization_grant_id=claims["grant_id"],
            )
            now = int(time.time())
            if billing_class == "pay_per_use":
                new_spent = round(committed + estimated_cost_cny, 2)
                cursor = con.execute(
                    "UPDATE projects SET cash_spent_cny=?,version=version+1,updated_at=? WHERE id=?",
                    (new_spent, now, project_id),
                )
                if cursor.rowcount != 1:
                    raise ExecutionPolicyError("项目账本更新不是唯一行；已回滚预留")
                _state._event(con, project_id, "cash_reserved", json.dumps({
                    "reservation_id": reservation["id"], "request_id": request_id,
                    "cost": estimated_cost_cny, "route": route,
                    "idempotency_key": idempotency_key, "billing_class": billing_class,
                    "pool": route_claim["pool"], "authorization_grant_id": claims["grant_id"],
                }), now)
                next_remaining = remaining - estimated_cost_cny
            else:
                cursor = con.execute(
                    "UPDATE projects SET version=version+1,updated_at=? WHERE id=?",
                    (now, project_id),
                )
                if cursor.rowcount != 1:
                    raise ExecutionPolicyError("项目版本更新不是唯一行；已回滚预留")
                _state._event(con, project_id, "prepaid_route_authorized", json.dumps({
                    "reservation_id": reservation["id"], "request_id": request_id,
                    "route": route, "pool": route_claim["pool"],
                    "entitlement_id": route_claim["entitlement_id"],
                    "authorization_grant_id": claims["grant_id"],
                }), now)
                next_remaining = None
            con.commit()
            result = {
                "reserved": True, "remaining_cny": next_remaining,
                "cost_undecided": False, "reservation_id": reservation["id"],
                "estimated_cost_cny": estimated_cost_cny, "settled": False,
                "idempotent_return": False, "billing_class": billing_class,
                "pool": route_claim["pool"],
            }
            with _reservations_lock:
                _reservations[res_key] = result
            return result
        except ExecutionPolicyError:
            con.rollback()
            raise
        except _state.StateError as exc:
            con.rollback()
            raise ExecutionPolicyError(f"预留状态无效：{exc}") from exc
        except Exception as exc:
            con.rollback()
            raise ExecutionPolicyError(f"预留失败：{exc}") from exc


def settle_request(project_id, request_id, actual_cost_cny, confirmation, idempotency_key,
                   reservation_id=None):
    """Atomically settle exactly the identified pay-per-use reservation."""
    if not isinstance(request_id, str) or not request_id.strip():
        raise ExecutionPolicyError("结算请求ID无效")
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise ExecutionPolicyError("结算必须提供幂等键")
    if not _is_valid_amount(actual_cost_cny):
        raise ExecutionPolicyError("实际费用必须是有限非负且精确到分的数值")
    actual_cents = _money_cents(actual_cost_cny)
    if actual_cents is None or actual_cents == 0:
        raise ExecutionPolicyError("实际费用为0是可疑的；未知费用必须保持未决，不能置0释放")
    actual_cost_cny = actual_cents / 100
    if not isinstance(reservation_id, str) or not reservation_id.strip():
        raise ExecutionPolicyError("结算必须提供原预留reservation_id")
    with _state._connect() as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            row = _state._row(con, project_id)
            reservation = _state.get_persistent_reservation(con, project_id, idempotency_key)
            if not reservation:
                raise ExecutionPolicyError("未找到对应的预留记录")
            if reservation.get("request_id") != request_id:
                raise ExecutionPolicyError("结算request_id与原预留不一致；拒绝错配结算")
            if reservation_id is not None and reservation.get("id") != reservation_id:
                raise ExecutionPolicyError("结算reservation_id与原预留不一致")
            if reservation.get("billing_class") != "pay_per_use":
                raise ExecutionPolicyError("固定预付路线没有按量现金结算记录")
            if reservation.get("settled"):
                raise ExecutionPolicyError(f"该预留已结算过，不能重复结算：{reservation['id']}")

            settled = _state.settle_persistent_reservation(
                con, project_id, idempotency_key, reservation["id"], request_id, actual_cost_cny
            )
            if settled is None:
                raise ExecutionPolicyError("结算UPDATE行数不是1；事务已回滚")
            committed = _state.reconcile_spent_from_reservations(con, project_id)
            cursor = con.execute(
                "UPDATE projects SET cash_spent_cny=?,version=version+1,updated_at=? WHERE id=?",
                (committed, int(time.time()), project_id),
            )
            if cursor.rowcount != 1:
                raise ExecutionPolicyError("项目账本更新行数不是1；事务已回滚")
            _state._event(con, project_id, "cash_settled", json.dumps({
                "reservation_id": reservation["id"], "idempotency_key": idempotency_key,
                "request_id": reservation["request_id"], "actual_cost": actual_cost_cny,
                "confirmation": confirmation, "rowcount": 1,
            }), int(time.time()))
            con.commit()
            return {
                "settled": True, "project_id": project_id,
                "idempotency_key": idempotency_key, "request_id": reservation["request_id"],
                "actual_cost_cny": actual_cost_cny, "confirmation": confirmation,
                "reservation_id": reservation["id"], "rowcount": 1,
            }
        except ExecutionPolicyError:
            con.rollback()
            raise
        except _state.StateError as exc:
            con.rollback()
            raise ExecutionPolicyError(f"结算失败：{exc}") from exc
        except Exception as exc:
            con.rollback()
            raise ExecutionPolicyError(f"结算异常：{exc}") from exc


def get_remaining_budget(project_id):
    """Get remaining budget based on cash_spent_cny (reconciled at settlement time)."""
    try:
        project = _state.get(project_id)
    except _state.StateError as e:
        raise ExecutionPolicyError(f'无法加载工程状态：{e}') from e
    cap = project.get('cash_cap_cny')
    if cap is None:
        return 0.0
    # Use cash_spent_cny directly - it's updated at reserve time and reconciled at settle time
    return cap - project.get('cash_spent_cny', 0.0)


def set_project_authorization(project_id, signed_grant, expected_version=None):
    """Persist a signed grant from an external trusted authorization issuer.

    The plugin verifies only; it never creates a production signing key or grant.
    """
    payload, routes = _verified_grant(signed_grant, project_id)
    claims_json = _canonical_claims(payload).decode("utf-8")
    route_names = sorted(routes)
    now = int(time.time())
    with _state._connect() as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            row = _state._row(con, project_id)
            if expected_version is not None and row["version"] != expected_version:
                raise ExecutionPolicyError("项目版本已变化，请刷新后重试")
            existing = con.execute(
                "SELECT grant_version FROM project_authorizations WHERE project_id=?", (project_id,)
            ).fetchone()
            if existing and payload["version"] <= existing["grant_version"]:
                raise ExecutionPolicyError("授权版本必须单调递增；拒绝旧凭证重放")
            committed = _state.reconcile_spent_from_reservations(con, project_id)
            cap = payload["cash_cap_cny"]
            if cap is not None and _money_cents(cap) < _money_cents(committed):
                raise ExecutionPolicyError("新cap低于已结算与未结算承诺总额；拒绝缩额")
            cursor = con.execute(
                "UPDATE projects SET cash_cap_cny=?,cash_spent_cny=?,allowed_routes_json=?,"
                "version=version+1,updated_at=? WHERE id=?",
                (cap, committed, json.dumps(route_names, separators=(",", ":")), now, project_id),
            )
            if cursor.rowcount != 1:
                raise ExecutionPolicyError("项目授权更新行数不是1")
            con.execute(
                "INSERT INTO project_authorizations(project_id,grant_id,claims_json,signature,grant_version,issued_at,expires_at,revoked_at) "
                "VALUES(?,?,?,?,?,?,?,NULL) ON CONFLICT(project_id) DO UPDATE SET "
                "grant_id=excluded.grant_id,claims_json=excluded.claims_json,signature=excluded.signature,"
                "grant_version=excluded.grant_version,issued_at=excluded.issued_at,expires_at=excluded.expires_at,revoked_at=NULL",
                (project_id, payload["grant_id"], claims_json, signed_grant["signature"] if isinstance(signed_grant, dict) else json.loads(signed_grant)["signature"],
                 payload["version"], payload["issued_at"], payload["expires_at"]),
            )
            _state._event(con, project_id, "budget_authorization_set", json.dumps({
                "grant_id": payload["grant_id"], "version": payload["version"],
                "source": payload["source"], "confirmation_id": payload["confirmation_id"],
                "expires_at": payload["expires_at"], "cash_cap_cny": cap,
                "routes": {name: routes[name] for name in route_names},
            }, ensure_ascii=False, sort_keys=True), now)
            con.commit()
            return _state._serialize(con, _state._row(con, project_id))
        except ExecutionPolicyError:
            con.rollback()
            raise
        except _state.StateError as exc:
            con.rollback()
            raise ExecutionPolicyError(f"设置可信授权失败：{exc}") from exc
        except Exception as exc:
            con.rollback()
            raise ExecutionPolicyError(f"设置可信授权失败：{exc}") from exc


def revoke_project_authorization(project_id, reason="revoked"):
    """Revoke authority fail-closed; revocation never needs spend permission."""
    if not isinstance(reason, str) or not reason.strip():
        reason = "revoked"
    now = int(time.time())
    with _state._connect() as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            row = _state._row(con, project_id)
            grant = con.execute(
                "SELECT grant_id,revoked_at FROM project_authorizations WHERE project_id=?", (project_id,)
            ).fetchone()
            if not grant:
                raise ExecutionPolicyError("没有可撤销的持久授权")
            if grant["revoked_at"] is None:
                con.execute(
                    "UPDATE project_authorizations SET revoked_at=? WHERE project_id=? AND revoked_at IS NULL",
                    (now, project_id),
                )
                cursor = con.execute(
                    "UPDATE projects SET cash_cap_cny=NULL,allowed_routes_json='[]',version=version+1,updated_at=? WHERE id=?",
                    (now, project_id),
                )
                if cursor.rowcount != 1:
                    raise ExecutionPolicyError("撤销授权时项目更新行数不是1")
                _state._event(con, project_id, "budget_authorization_revoked", json.dumps({
                    "grant_id": grant["grant_id"], "reason": reason,
                }, ensure_ascii=False), now)
            con.commit()
            return _state._serialize(con, _state._row(con, project_id))
        except ExecutionPolicyError:
            con.rollback()
            raise
        except _state.StateError as exc:
            con.rollback()
            raise ExecutionPolicyError(f"撤销授权失败：{exc}") from exc


def set_project_cash_cap(project_id, cap_cny, authorized_source=None, expected_version=None):
    """Legacy mutator retained for compatibility but cannot grant spending authority."""
    raise ExecutionPolicyError("现金cap不能由调用参数或authorized_source字符串设置；须提交可验证签名授权凭证")


def set_allowed_routes(project_id, routes, authorized_source=None, expected_version=None):
    """Legacy mutator retained for compatibility but cannot grant route authority."""
    raise ExecutionPolicyError("授权路由不能由调用参数或authorized_source字符串设置；须提交可验证签名授权凭证")
