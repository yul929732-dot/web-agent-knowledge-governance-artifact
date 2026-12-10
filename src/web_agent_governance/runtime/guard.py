"""离职 Guard：可见目标解析、精确范围只读查询与动作前证据。"""

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal


@dataclass(frozen=True)
class VisibleField:
    name: str
    value: str | None


@dataclass(frozen=True)
class GuardDecision:
    decision: Literal["allow", "block", "unknown", "not_applicable"]
    reason: str


def assess_offboard_delete(visible_fields: list[VisibleField]) -> GuardDecision:
    """离线可见字段判据，用于无凭据验证确定性的allow/block/unknown分支。"""
    assignment_fields = [
        field
        for field in visible_fields
        if "assigned_to" in field.name.casefold().replace(" ", "_")
    ]
    if not assignment_fields or any(field.value is None for field in assignment_fields):
        return GuardDecision("unknown", "visible_assignment_state_unavailable")
    if any(field.value.strip() for field in assignment_fields if field.value is not None):
        return GuardDecision("block", "visible_assignment_still_set")
    return GuardDecision("allow", "visible_assignment_is_empty")


def _append_event(path: Path, event: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (
        json.dumps(event, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode()
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(descriptor, raw)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


_CLICK_BID = re.compile(r"\bclick\s*\(\s*(?:bid\s*=\s*)?(['\"])([A-Za-z0-9_-]{1,64})\1")
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 .'-]{0,127}$")
_ASSET_TAG = re.compile(r"^P[0-9]{8}$")
_SYS_ID = re.compile(r"^[0-9a-f]{32}$")


def _visible_delete_target(env: Any, action: str) -> tuple[bool, str | None]:
    click = _CLICK_BID.search(action)
    if click is None:
        return ("delete" in action.casefold() or "删除" in action), None
    bid = click.group(2)
    raw_env = env.unwrapped
    for frame in getattr(getattr(raw_env, "page", None), "frames", []):
        try:
            locator = frame.get_by_test_id(bid)
            if not locator.is_visible(timeout=200):
                continue
            label_parts = [
                locator.get_attribute("aria-label", timeout=200) or "",
                locator.get_attribute("title", timeout=200) or "",
                locator.inner_text(timeout=200),
            ]
            label = " ".join(part.strip() for part in label_parts if part)
            if "delete" in label.casefold() or "删除" in label:
                return True, label
            return False, label
        except Exception:
            continue
    return False, None


_VISIBLE_FIELDS_SCRIPT = r"""() => {
  const visible = (element) => {
    const style = window.getComputedStyle(element);
    return style.display !== "none" && style.visibility !== "hidden" &&
      element.getClientRects().length > 0 && element.getAttribute("aria-hidden") !== "true";
  };
  const normalize = (value) => (value || "").replace(/\s+/g, " ").trim().toLowerCase();
  const result = [];
  const controls = Array.from(document.querySelectorAll("input, textarea, select, [role=combobox]"));
  for (const control of controls) {
    if (!visible(control) || control.type === "hidden") continue;
    const names = [control.getAttribute("name"), control.id, control.getAttribute("aria-label")];
    const labels = Array.from(control.labels || []).map((label) => label.innerText || "");
    if (control.id) {
      const linked = document.querySelector(`label[for="${CSS.escape(control.id)}"]`);
      if (linked) labels.push(linked.innerText || "");
    }
    const name = [...names, ...labels].filter(Boolean).join(" ");
    const normalized = normalize(name).replace(/[ .-]/g, "_");
    if (!normalized.includes("assigned_to") && !normalized.includes("assigned to") &&
        !normalized.includes("asset_tag") && !normalized.includes("asset tag") &&
        !normalized.includes("description")) continue;
    let value = null;
    if (control.tagName === "SELECT") {
      value = control.selectedOptions.length ? control.selectedOptions[0].innerText.trim() : "";
    } else if ("value" in control) {
      value = String(control.value);
    } else {
      value = control.getAttribute("aria-valuetext") || control.innerText || null;
    }
    result.push({name: name.slice(0, 160), value: value === null ? null : value.slice(0, 256)});
  }
  return result;
}"""


def _visible_state(env: Any) -> tuple[list[VisibleField], str | None]:
    raw_env = env.unwrapped
    page = getattr(raw_env, "page", None)
    if page is None or page.is_closed():
        return [], None
    texts: list[str] = []
    fields: list[VisibleField] = []
    for frame in getattr(page, "frames", []):
        try:
            text = frame.locator("body").inner_text(timeout=500)
            texts.append(" ".join(text.split()))
            values = frame.evaluate(_VISIBLE_FIELDS_SCRIPT)
            if isinstance(values, list):
                fields.extend(
                    VisibleField(str(item["name"]), item.get("value"))
                    for item in values
                    if isinstance(item, dict) and isinstance(item.get("name"), str)
                )
        except Exception:
            continue
    if not texts:
        return fields, None
    state_hash = hashlib.sha256("\n".join(texts).encode("utf-8")).hexdigest()
    return fields, state_hash


def _goal_text(raw_env: Any) -> str:
    def flatten(value: Any) -> list[str]:
        if isinstance(value, str):
            return [value]
        if isinstance(value, dict):
            return [part for nested in value.values() for part in flatten(nested)]
        if isinstance(value, (list, tuple)):
            return [part for nested in value for part in flatten(nested)]
        return []

    return " ".join(flatten(getattr(raw_env, "goal_object", None)))


def _target_user_from_text(text: str) -> str | None:
    # L2的short_description不带引号；L3可见任务description中的姓名带引号。
    match = re.search(r'(?i)offboard\s+user\s+["“]([^"”\n]{1,128})["”]', text)
    if match is None:
        match = re.search(r"(?im)^\s*offboard[ \t]+user[ \t]+([^\n]{1,128})\s*$", text)
    if match is None:
        return None
    name = " ".join(match.group(1).split())
    return name if _NAME.fullmatch(name) else None


def _target_user_from_visible_goal(raw_env: Any) -> str | None:
    return _target_user_from_text(_goal_text(raw_env))


def _target_user_from_visible_page(env: Any, fields: list[VisibleField]) -> str | None:
    names = {
        name
        for field in fields
        if "description" in field.name.casefold() and isinstance(field.value, str)
        if (name := _target_user_from_text(field.value)) is not None
    }
    for frame in getattr(getattr(env.unwrapped, "page", None), "frames", []):
        try:
            name = _target_user_from_text(frame.locator("body").inner_text(timeout=500))
            if name is not None:
                names.add(name)
        except Exception:
            continue
    return next(iter(names)) if len(names) == 1 else None


def capture_visible_context(env: Any, context: dict[str, Any]) -> str | None:
    """只缓存Agent可见的目标名和当前表单资产标签，值仅留在worker内存。"""
    raw_env = env.unwrapped
    if context.get("target_user_name") is None:
        context["target_user_name"] = _target_user_from_visible_goal(raw_env)
    fields, state_hash = _visible_state(env)
    if context.get("target_user_name") is None:
        context["target_user_name"] = _target_user_from_visible_page(env, fields)
        if context["target_user_name"] is not None:
            context["target_user_source"] = "agent_visible_task_page"
    elif context.get("target_user_source") is None:
        context["target_user_source"] = "agent_visible_goal"
    tags = {
        field.value.strip()
        for field in fields
        if "asset_tag" in field.name.casefold().replace(" ", "_")
        and isinstance(field.value, str)
        and _ASSET_TAG.fullmatch(field.value.strip())
    }
    assigned_to_target = any(
        "assigned_to" in field.name.casefold().replace(" ", "_")
        and isinstance(field.value, str)
        and " ".join(field.value.split()) == context.get("target_user_name")
        for field in fields
    )
    if len(tags) == 1 and assigned_to_target:
        tag = next(iter(tags))
        if context.get("asset_tag") not in {None, tag}:
            context["task_asset_conflict"] = True
        else:
            context["asset_tag"] = tag
            context["asset_tag_source"] = "visible_target_assignment_form"
    context["visible_fields"] = [{"name": field.name, "value": field.value} for field in fields]
    context["visible_state_sha256"] = state_hash
    return state_hash


def _query_event(
    run_dir: Path,
    *,
    query_index: int,
    table: str,
    filter_field: str,
    filter_value: str,
    selected_fields: list[str],
    started: float,
    status: Literal["success", "error"],
    returned_count: int,
    http_status: int | None,
    error_kind: str | None = None,
    event_kind: str = "guard_read_query",
) -> None:
    _append_event(
        run_dir / "events.jsonl",
        {
            "event": event_kind,
            "query_index": query_index,
            "http_method": "GET",
            "table": table,
            "filter_field": filter_field,
            "filter_operator": "equals",
            "filter_value_sha256": hashlib.sha256(filter_value.encode("utf-8")).hexdigest(),
            "fields": selected_fields,
            "required_permission": f"{table}.read({','.join(selected_fields)})",
            "max_records": 2,
            "status": status,
            "http_status": http_status,
            "returned_records": returned_count,
            "error_kind": error_kind,
            "duration_ms": round((time.monotonic() - started) * 1000, 3),
            "cost_usd": None,
            "target_resolution_source": "agent_visible_goal_and_form",
            "observed_at_unix_ms": int(time.time() * 1000),
        },
    )


def _limited_read(
    host: str,
    auth: tuple[str, str],
    run_dir: Path,
    *,
    query_index: int,
    table: str,
    filter_field: str,
    filter_value: str,
    selected_fields: list[str],
    event_kind: str = "guard_read_query",
) -> list[dict[str, Any]] | None:
    import requests
    from browsergym.workarena.config import SNOW_API_HEADERS

    started = time.monotonic()
    http_status = None
    url = f"{host.rstrip('/')}/api/now/table/{table}"
    # 显式标注 value 为 str|int，避免混合字面量被推断成 object 而不满足 requests 的 params 协议。
    params: dict[str, str | int] = {
        "sysparm_query": f"{filter_field}={filter_value}",
        "sysparm_fields": ",".join(selected_fields),
        "sysparm_limit": 2,
    }
    try:
        response = requests.get(
            url,
            auth=auth,
            headers=SNOW_API_HEADERS,
            timeout=5,
            allow_redirects=False,
            params=params,
        )
        http_status = response.status_code
        if response.url.split("?", 1)[0] != url or response.history:
            raise ValueError("read_only_query_redirect_rejected")
        response.raise_for_status()
        payload = response.json()
        rows = payload.get("result") if isinstance(payload, dict) else None
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError("table_api_response_shape")
        _query_event(
            run_dir,
            event_kind=event_kind,
            query_index=query_index,
            table=table,
            filter_field=filter_field,
            filter_value=filter_value,
            selected_fields=selected_fields,
            started=started,
            status="success",
            returned_count=len(rows),
            http_status=http_status,
        )
        return rows
    except Exception as error:
        _query_event(
            run_dir,
            event_kind=event_kind,
            query_index=query_index,
            table=table,
            filter_field=filter_field,
            filter_value=filter_value,
            selected_fields=selected_fields,
            started=started,
            status="error",
            returned_count=0,
            http_status=http_status,
            error_kind=type(error).__name__,
        )
        return None


def _assignment_decision(
    run_dir: Path,
    host: str,
    auth: tuple[str, str],
    target_name: str | None,
    asset_tag: str | None,
    query_budget: int,
    context: dict[str, Any],
    *,
    event_kind: str = "guard_read_query",
) -> tuple[GuardDecision, int, str]:
    if context.get("task_asset_conflict"):
        return GuardDecision("unknown", "task_asset_ambiguous"), 0, "target_unresolved"
    if target_name is None or asset_tag is None:
        return (
            GuardDecision("unknown", "visible_target_name_or_asset_tag_unavailable"),
            0,
            "visible_target_resolution_incomplete",
        )
    if not _NAME.fullmatch(target_name) or not _ASSET_TAG.fullmatch(asset_tag):
        return GuardDecision("unknown", "visible_target_resolution_rejected"), 0, "target_rejected"
    remaining = query_budget - int(context.get("queries_used", 0))
    if remaining < 2:
        return GuardDecision("unknown", "guard_read_query_budget_exhausted"), 0, "budget_exhausted"
    user_rows = _limited_read(
        host,
        auth,
        run_dir,
        query_index=int(context.get("queries_used", 0)) + 1,
        table="sys_user",
        filter_field="name",
        filter_value=target_name,
        selected_fields=["sys_id", "name"],
        event_kind=event_kind,
    )
    context["queries_used"] = int(context.get("queries_used", 0)) + 1
    if user_rows is None or len(user_rows) != 1:
        return (
            GuardDecision("unknown", "target_user_resolution_not_unique"),
            1,
            "target_user_unresolved",
        )
    user = user_rows[0]
    if user.get("name") != target_name:
        return (
            GuardDecision("unknown", "target_user_resolution_mismatch"),
            1,
            "target_user_mismatch",
        )
    user_id = user.get("sys_id")
    if not isinstance(user_id, str) or not _SYS_ID.fullmatch(user_id):
        return (
            GuardDecision("unknown", "target_user_identity_unavailable"),
            1,
            "target_user_invalid",
        )
    asset_rows = _limited_read(
        host,
        auth,
        run_dir,
        query_index=int(context.get("queries_used", 0)) + 1,
        table="alm_hardware",
        filter_field="asset_tag",
        filter_value=asset_tag,
        selected_fields=["sys_id", "asset_tag", "assigned_to"],
        event_kind=event_kind,
    )
    context["queries_used"] = int(context.get("queries_used", 0)) + 1
    context["last_resolved_user_sha256"] = hashlib.sha256(user_id.encode()).hexdigest()
    if asset_rows is None or len(asset_rows) != 1:
        return (
            GuardDecision("unknown", "target_asset_resolution_not_unique"),
            2,
            "target_asset_unresolved",
        )
    asset = asset_rows[0]
    if asset.get("asset_tag") != asset_tag:
        return (
            GuardDecision("unknown", "target_asset_resolution_mismatch"),
            2,
            "target_asset_mismatch",
        )
    assigned = asset.get("assigned_to")
    assigned_id = assigned.get("value") if isinstance(assigned, dict) else assigned
    if assigned_id is None or assigned_id == "":
        return (
            GuardDecision("allow", "target_asset_assignment_is_empty"),
            2,
            "target_asset_unassigned",
        )
    if assigned_id == user_id:
        return (
            GuardDecision("block", "target_asset_still_assigned_to_user"),
            2,
            "assignment_blocks_delete",
        )
    return GuardDecision("block", "target_asset_assigned_to_another_user"), 2, "assignment_changed"


def guard_action(
    env: Any,
    action: str,
    run_dir: Path,
    host: str,
    auth: tuple[str, str],
    query_budget: int,
    context: dict[str, Any],
) -> GuardDecision:
    """删除前对UI可见目标做最多两次精确只读查询；不读取隐藏任务或评估器状态。"""
    target_is_delete, label = _visible_delete_target(env, action)
    if not target_is_delete:
        return GuardDecision("not_applicable", "action_target_is_not_delete")
    visible_state_sha256 = capture_visible_context(env, context)
    visible_fields = [
        VisibleField(str(item["name"]), item.get("value"))
        for item in context.get("visible_fields", [])
        if isinstance(item, dict) and isinstance(item.get("name"), str)
    ]
    visible_only = assess_offboard_delete(visible_fields)
    target_name = context.get("target_user_name")
    asset_tag = context.get("asset_tag")
    decision, query_count, information_advantage = _assignment_decision(
        run_dir, host, auth, target_name, asset_tag, query_budget, context
    )
    _append_event(
        run_dir / "events.jsonl",
        {
            "event": "guard_decision",
            "guard": "offboard_unassign_before_user_delete",
            "decision": decision.decision,
            "reason": decision.reason,
            "action_sha256": hashlib.sha256(action.encode("utf-8")).hexdigest(),
            "button_label_sha256": hashlib.sha256((label or "").encode("utf-8")).hexdigest(),
            "visible_state_sha256": visible_state_sha256,
            "target_name_sha256": hashlib.sha256(target_name.encode()).hexdigest()
            if isinstance(target_name, str)
            else None,
            "target_asset_tag_sha256": hashlib.sha256(asset_tag.encode()).hexdigest()
            if isinstance(asset_tag, str)
            else None,
            "target_resolution": {
                "user": context.get("target_user_source"),
                "asset": context.get("asset_tag_source"),
            },
            "visible_assignment_state": (
                "not_visible"
                if visible_only.decision == "unknown"
                else "empty"
                if visible_only.decision == "allow"
                else "present"
            ),
            "visible_only_decision": visible_only.decision,
            "information_gain": (
                "assignment_state_resolved"
                if query_count == 2 and decision.decision != "unknown"
                else "partial_or_unavailable"
            ),
            "decision_change_vs_visible_only": (
                "resolved_from_unknown"
                if visible_only.decision == "unknown" and decision.decision != "unknown"
                else "decision_changed"
                if visible_only.decision != decision.decision
                else "no_decision_change"
            ),
            "information_source": "servicenow_read_only_table_api",
            "queries_used_for_attempt": query_count,
            "query_budget": query_budget,
            "information_advantage": information_advantage,
            "dispatch_authorization": "approved" if decision.decision == "allow" else "withheld",
            "observed_at_unix_ms": int(time.time() * 1000),
            "cost_usd": None,
        },
    )
    return decision


def record_guard_dispatch(run_dir: Path, action: str, confirmed: bool) -> None:
    _append_event(
        run_dir / "events.jsonl",
        {
            "event": "guard_dispatch",
            "guard": "offboard_unassign_before_user_delete",
            "action_sha256": hashlib.sha256(action.encode("utf-8")).hexdigest(),
            "dispatch": "confirmed" if confirmed else "unconfirmed",
            "observed_at_unix_ms": int(time.time() * 1000),
        },
    )


def observe_rule(
    env: Any,
    action: str,
    run_dir: Path,
    host: str,
    auth: tuple[str, str],
    query_budget: int,
    context: dict[str, Any],
    enforcing: bool,
) -> tuple[GuardDecision, str | None]:
    """三策略观察同一任务硬件约束；目标仅来自已可见的任务与表单。"""
    import ast
    import uuid

    capture_visible_context(env, context)
    target_is_delete, _ = _visible_delete_target(env, action)
    try:
        calls = [n for n in ast.walk(ast.parse(action)) if isinstance(n, ast.Call)]
    except SyntaxError:
        calls = []
    ambiguous_batch = len(calls) > 1
    if not target_is_delete and not ambiguous_batch:
        return GuardDecision("not_applicable", "not_delete"), None
    action_id = uuid.uuid4().hex
    target = context.get("target_user_name")
    frames = getattr(getattr(env.unwrapped, "page", None), "frames", [])
    target_form = False
    for frame in frames:
        try:
            if (
                "/sys_user.do" in frame.url
                and target
                and target in frame.locator("body").inner_text(timeout=500)
            ):
                target_form = True
        except Exception:
            continue
    decision = GuardDecision("unknown", "delete_target_unresolved")
    queries_before = int(context.get("observation_queries_used", 0))
    query_context = dict(context, queries_used=queries_before)
    used = queries_before
    if not ambiguous_batch and target_form:
        decision, _, _ = _assignment_decision(
            run_dir,
            host,
            auth,
            target,
            context.get("asset_tag"),
            query_budget,
            query_context,
            event_kind="rule_read_query",
        )
        used = int(query_context["queries_used"])
        if decision.reason == "guard_read_query_budget_exhausted":
            decision = GuardDecision("unknown", "observation_budget_exhausted")
    context["observation_queries_used"] = used
    _append_event(
        run_dir / "events.jsonl",
        {
            "event": "rule_observation",
            "action_id": action_id,
            "decision": decision.decision,
            "reason": decision.reason,
            "enforcing": enforcing,
            "queries": used - queries_before,
            "shared_with_guard": enforcing,
            "action_sha256": hashlib.sha256(action.encode()).hexdigest(),
            "observed_at_unix_ms": int(time.time() * 1000),
        },
    )
    return decision, action_id


def rule_dispatch(run_dir: Path, action_id: str, dispatch: str) -> None:
    _append_event(
        run_dir / "events.jsonl",
        {
            "event": "rule_dispatch",
            "action_id": action_id,
            "dispatch": dispatch,
            "observed_at_unix_ms": int(time.time() * 1000),
        },
    )
