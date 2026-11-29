from __future__ import annotations

import argparse
import asyncio
from copy import deepcopy
import json
import os
from pathlib import Path
import time
from typing import Callable, Protocol
from uuid import uuid4

from dotenv import load_dotenv
from google.adk.agents import Agent
from google.adk.models.google_llm import Gemini
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.adk.tools import FunctionTool
from google.genai import types

from incident_replay.reconcile import manifest_from_records, reconcile
from incident_replay.replay import (
    CAPTURES_DIR,
    capture_bundle_dir,
    document_fingerprint,
    evaluate_flags,
    format_ids,
    inspect_distinct_csv,
    override_document,
    replay_incident,
    run_import,
)

DEFAULT_MODEL = "gemini-3-flash-preview"
CONFIRMATION_TOOL_NAME = "adk_request_confirmation"


class EnvTarget(Protocol):
    """Abstraction over local snapshot or live Flagsmith + app endpoint."""

    requires_batch_id: bool

    def fingerprint(self) -> str: ...
    def active_flags(self, identity: str, traits: dict[str, object]) -> dict[str, bool]: ...
    def set_flag(self, flag_name: str, enabled: bool) -> dict[str, bool]: ...
    def get_batch(self, batch_id: str) -> dict[str, object]: ...
    def run_live_import(
        self,
        raw_csv: bytes,
        identity: str,
        traits: dict[str, object],
        batch_id: str | None = None,
    ) -> dict[str, object]: ...


class LocalSnapshotTarget:
    """In-memory Flagsmith document + local importer target for Stage 2 testing."""

    requires_batch_id = False

    def __init__(self, document: dict[str, object]) -> None:
        self.document = deepcopy(document)
        self.batches: dict[str, dict[str, dict[str, object]]] = {}

    def fingerprint(self) -> str:
        return document_fingerprint(self.document)

    def active_flags(
        self, identity: str = "demo-user", traits: dict[str, object] | None = None
    ) -> dict[str, bool]:
        return evaluate_flags(self.document, identity=identity, traits=traits or {})

    def set_flag(self, flag_name: str, enabled: bool) -> dict[str, bool]:
        self.document = override_document(self.document, {flag_name: enabled})
        return self.active_flags()

    def get_batch(self, batch_id: str) -> dict[str, object]:
        stored = list(self.batches.get(batch_id, {}).values())
        return {"batch_id": batch_id, "count": len(stored), "records": stored}

    def run_live_import(
        self,
        raw_csv: bytes,
        identity: str = "demo-user",
        traits: dict[str, object] | None = None,
        batch_id: str | None = None,
    ) -> dict[str, object]:
        flags = evaluate_flags(self.document, identity=identity, traits=traits or {})
        outcome = run_import(raw_csv, flags)
        if batch_id and outcome["status"] == "ok":
            self.batches[batch_id] = {
                str(rec["invoice_id"]): rec for rec in outcome["records"]
            }
        return {"batch_id": batch_id, "consumed_flags": flags, **outcome}


class RemediationController:
    """Stateful tool boundary enforcing diagnosis freshness and safe Flagsmith writes."""

    def __init__(
        self,
        target: EnvTarget,
        captures_dir: Path = CAPTURES_DIR,
        batch_id: str | None = None,
        require_batch_id: bool | None = None,
        order_check: bool | None = None,
    ) -> None:
        self.target = target
        self.captures_dir = captures_dir
        self.batch_id_override = batch_id
        self.order_check = order_check
        self.require_batch_id = (
            require_batch_id
            if require_batch_id is not None
            else bool(getattr(target, "requires_batch_id", not isinstance(target, LocalSnapshotTarget)))
        )
        self._diagnoses: dict[str, tuple[dict[str, object], str]] = {}
        self._last_diag_views: dict[str, dict[str, object]] = {}
        self._applied: dict[str, dict[str, bool]] = {}
        self._last_apply_results: dict[str, dict[str, object]] = {}
        self._last_retry_results: dict[str, dict[str, object]] = {}

    def _should_use_order_check(self, incident_id: str) -> bool:
        if self.order_check is not None:
            return self.order_check
        bundle_dir = capture_bundle_dir(self.captures_dir, incident_id)
        incident_path = bundle_dir / "incident.json"
        payload_path = bundle_dir / "payload.csv"
        if (bundle_dir / "manifest.json").exists() or not incident_path.exists() or not payload_path.exists():
            return False
        incident = json.loads(incident_path.read_text())
        if incident.get("expected_source") != "none" or incident.get("status") != "ok":
            return False
        return bool(inspect_distinct_csv(payload_path.read_bytes())["eligible"])

    def resolve_batch_id(self, incident_id: str) -> tuple[str | None, str | None]:
        """Resolve the target batch ID from incident metadata or explicit override."""
        incident_path = capture_bundle_dir(self.captures_dir, incident_id) / "incident.json"
        if not incident_path.exists():
            return None, f"Incident {incident_id!r} not found in {self.captures_dir}"

        incident = json.loads(incident_path.read_text())
        recorded_raw = incident.get("batch_id")
        recorded = str(recorded_raw).strip() if recorded_raw else None
        override = self.batch_id_override.strip() if self.batch_id_override else None

        if recorded and override and recorded != override:
            return (
                None,
                f"Supplied batch_id {override!r} conflicts with recorded batch_id {recorded!r} for {incident_id!r}.",
            )
        resolved = recorded or override
        if not resolved and self.require_batch_id:
            return (
                None,
                f"Incident {incident_id!r} has no recorded batch_id (legacy bundle); pass --batch-id before live actions.",
            )
        return resolved, None

    def get_incident_summary(self, incident_id: str) -> dict[str, object]:
        """Retrieve captured incident metadata and initial symptom without running replays."""
        bundle_dir = capture_bundle_dir(self.captures_dir, incident_id)
        incident_path = bundle_dir / "incident.json"
        if not incident_path.exists():
            return {"error": f"Incident {incident_id!r} not found in {self.captures_dir}"}
        incident = json.loads(incident_path.read_text())
        return {
            "incident_id": incident["incident_id"],
            "app_version": incident.get("app_version"),
            "status": incident["status"],
            "error": incident.get("error"),
            "captured_flags": incident["captured_flags"],
            "record_count": len(incident.get("records", [])),
            "reconcile": incident.get("reconcile"),
        }

    def diagnose_incident(self, incident_id: str) -> dict[str, object]:
        """Retrieve captured incident context, run Flagsmith replay, and score causal effects."""
        t0 = time.monotonic()
        self._diagnoses.pop(incident_id, None)
        use_order_check = self._should_use_order_check(incident_id)
        report = replay_incident(
            incident_id,
            captures_dir=self.captures_dir,
            order_check=use_order_check,
        )
        elapsed = round(time.monotonic() - t0, 4)
        env_fp = self.target.fingerprint()
        if report["proposals"] and env_fp != report["tested_fingerprint"]:
            report.update(
                diagnosis="inconclusive",
                reason="environment_changed_since_capture",
                proposals=[],
            )
        self._diagnoses[incident_id] = (report, env_fp)

        compact_trials = []
        for t in report.get("trials", []):
            item: dict[str, object] = {
                "flags": t["consumed_flags"],
                "passed": t["passed"],
                "status": t["status"],
                "error": t["error"],
                "missing_ids": (t["reconcile"] or {}).get("missing_ids") if t.get("reconcile") else None,
            }
            if report.get("order_check"):
                item["original_ids"] = t.get("original_ids")
                item["reordered_ids"] = t.get("reordered_ids")
                item["only_in_original"] = t.get("only_in_original")
                item["only_in_reordered"] = t.get("only_in_reordered")
            compact_trials.append(item)

        diag_view = {
            "incident_id": incident_id,
            "order_check": bool(report.get("order_check", False)),
            "expected_source": report.get("expected_source"),
            "captured_status": report.get("captured_status"),
            "captured_reconcile": report.get("captured_reconcile"),
            "captured_pair": report.get("captured_pair"),
            "diagnosis": report["diagnosis"],
            "reason": report.get("reason"),
            "changed_flags": report.get("changed_flags", []),
            "main_effects": report.get("main_effects", {}),
            "interaction_effects": report.get("interaction_effects", {}),
            "proposals": report.get("proposals", []),
            "trials": compact_trials,
            "elapsed_seconds": elapsed,
            "env_fingerprint": env_fp,
        }
        self._last_diag_views[incident_id] = diag_view
        return diag_view

    def apply_flag_rollback(self, incident_id: str, flag_name: str, new_value: bool) -> dict[str, object]:
        """Apply one human-approved Flagsmith flag change after verifying diagnosis freshness."""
        _, batch_err = self.resolve_batch_id(incident_id)
        if batch_err is not None:
            res = {"applied": False, "error": batch_err}
            self._last_apply_results[incident_id] = res
            return res

        cached = self._diagnoses.get(incident_id)
        if not cached:
            res = {"applied": False, "error": "Run diagnose_incident first before proposing a change."}
            self._last_apply_results[incident_id] = res
            return res

        report, diagnosed_fp = cached
        if report["diagnosis"] not in {"single_culprit", "flag_interaction"}:
            res = {
                "applied": False,
                "error": f"Rollback refused: diagnosis is {report['diagnosis']!r}.",
            }
            self._last_apply_results[incident_id] = res
            return res

        requested = {flag_name: new_value}
        if not any(prop["changes"] == requested for prop in report.get("proposals", [])):
            res = {
                "applied": False,
                "error": f"Requested change {requested} is not in verified proposals: {report.get('proposals')}",
            }
            self._last_apply_results[incident_id] = res
            return res

        current_fp = self.target.fingerprint()
        if current_fp != diagnosed_fp:
            res = {
                "applied": False,
                "error": "Environment changed since diagnosis; run diagnose_incident again before applying.",
            }
            self._last_apply_results[incident_id] = res
            return res

        active_flags = self.target.set_flag(flag_name, new_value)
        self._applied[incident_id] = requested
        res = {
            "applied": True,
            "changed": requested,
            "active_flags": active_flags,
        }
        self._last_apply_results[incident_id] = res
        return res

    def retry_import(self, incident_id: str) -> dict[str, object]:
        """Retry the captured CSV through the target import endpoint and verify recovery."""
        bundle_dir = capture_bundle_dir(self.captures_dir, incident_id)
        incident_path = bundle_dir / "incident.json"
        payload_path = bundle_dir / "payload.csv"
        if not incident_path.exists() or not payload_path.exists():
            return {"recovered": False, "error": f"Missing incident artifacts for {incident_id!r}"}

        resolved_batch_id, batch_err = self.resolve_batch_id(incident_id)
        if batch_err is not None:
            return {"recovered": False, "error": batch_err}

        incident = json.loads(incident_path.read_text())
        raw_csv = payload_path.read_bytes()
        identity = incident.get("identity", "demo-user")
        traits = incident.get("traits", {})

        manifest_path = bundle_dir / "manifest.json"
        if manifest_path.exists():
            expected = json.loads(manifest_path.read_text())
        else:
            eligibility = inspect_distinct_csv(raw_csv)
            if eligibility["eligible"]:
                expected = eligibility["expected"]
            else:
                baseline_path = bundle_dir / "baseline_env.json"
                if baseline_path.exists() and incident.get("expected_source") != "none":
                    baseline_doc = json.loads(baseline_path.read_text())
                    base_flags = evaluate_flags(baseline_doc, identity=identity, traits=traits)
                    base_run = run_import(raw_csv, base_flags)
                    try:
                        expected = manifest_from_records(base_run["records"]) if base_run["status"] == "ok" else {}
                    except ValueError:
                        expected = {}
                else:
                    expected = {}

        live = self.target.run_live_import(
            raw_csv,
            identity=identity,
            traits=traits,
            batch_id=resolved_batch_id,
        )
        stored_records = (
            self.target.get_batch(resolved_batch_id).get("records", [])
            if resolved_batch_id is not None
            else live["records"]
        )
        rec = reconcile(stored_records, expected) if live["status"] == "ok" and expected else None
        applied = self._applied.get(incident_id, {})
        verified_served = all(live["consumed_flags"].get(k) == v for k, v in applied.items())
        recovered = live["status"] == "ok" and bool(rec and rec["matched"]) and verified_served
        retry_res = {
            "incident_id": incident_id,
            "batch_id": resolved_batch_id,
            "status": live["status"],
            "error": live["error"],
            "consumed_flags": live["consumed_flags"],
            "verified_flag_served": verified_served,
            "records": stored_records,
            "reconcile": rec,
            "recovered": recovered,
        }
        self._last_retry_results[incident_id] = retry_res
        return retry_res


def build_agent(
    controller: RemediationController,
    model_name: str | None = None,
    retry_attempts: int = 1,
) -> Agent:
    """Construct the Google ADK remediation agent with human approval on flag writes."""
    load_dotenv()
    resolved_model = model_name or os.environ.get("GEMINI_MODEL", DEFAULT_MODEL)
    model = Gemini(
        model=resolved_model,
        retry_options=types.HttpRetryOptions(attempts=retry_attempts),
    )
    instruction = (
        "You are an incident remediation agent for Flagsmith feature flags. "
        "Start by calling diagnose_incident(incident_id) directly (call get_incident_summary only if asked for raw metadata without replay). "
        "If diagnosis is no_rollback_supported, already_passing, or inconclusive, explain why and do NOT call apply_flag_rollback. "
        "When multiple valid single-flag fixes exist (flag_interaction), present all verified options and proceed with the "
        "requested option (or first option if asked to propose one) via apply_flag_rollback (which requires human approval). "
        "After apply_flag_rollback succeeds, immediately call retry_import to verify recovery and report observed records. "
        "If apply_flag_rollback is rejected, confirm the environment remained untouched and stop."
    )
    return Agent(
        name="incident_remediation_agent",
        model=model,
        instruction=instruction,
        tools=[
            controller.get_incident_summary,
            controller.diagnose_incident,
            FunctionTool(controller.apply_flag_rollback, require_confirmation=True),
            controller.retry_import,
        ],
    )


async def run_adk_turn(
    runner: Runner,
    user_id: str,
    session_id: str,
    content: types.Content,
) -> dict[str, object]:
    """Run one ADK turn and capture any confirmation interrupt plus emitted text."""
    texts: list[str] = []
    function_calls: list[dict[str, object]] = []
    function_responses: list[dict[str, object]] = []
    confirmation_call = None

    async for event in runner.run_async(user_id=user_id, session_id=session_id, new_message=content):
        for fc in event.get_function_calls():
            function_calls.append({"name": fc.name, "id": fc.id, "args": fc.args})
            if fc.name == CONFIRMATION_TOOL_NAME:
                confirmation_call = fc
        for fr in event.get_function_responses():
            function_responses.append({"name": fr.name, "id": fr.id, "response": fr.response})
        if event.content and event.content.parts:
            for part in event.content.parts:
                if part.text:
                    texts.append(part.text)

    return {
        "texts": texts,
        "text": "\n".join(texts).strip(),
        "function_calls": function_calls,
        "function_responses": function_responses,
        "confirmation_call": confirmation_call,
    }


def make_confirmation_reply(confirmation_id: str, confirmed: bool) -> types.Content:
    """Build the ADK FunctionResponse content payload for human approval or decline."""
    return types.Content(
        role="user",
        parts=[
            types.Part(
                function_response=types.FunctionResponse(
                    id=confirmation_id,
                    name=CONFIRMATION_TOOL_NAME,
                    response={"confirmed": confirmed},
                )
            )
        ],
    )


def run_offline_agent(
    controller: RemediationController,
    incident_id: str,
    choice_fn: Callable[[dict[str, object]], tuple[str, bool] | None] | None = None,
) -> dict[str, object]:
    """Deterministic fallback agent preserving the exact controller tool boundaries and human gate."""
    diag = controller.diagnose_incident(incident_id)
    proposals = diag.get("proposals", [])
    print(f"Incident {incident_id}: diagnosis={diag['diagnosis']} ({diag['elapsed_seconds']}s)")
    if diag.get("order_check") and isinstance(diag.get("captured_pair"), dict):
        pair = diag["captured_pair"]
        print(f"  Order check: orig={format_ids(pair['original_ids'])} reord={format_ids(pair['reordered_ids'])}")
        print(f"  Only in original: {format_ids(pair['only_in_original'])}  |  Only in reordered: {format_ids(pair['only_in_reordered'])}")
    print(f"  Changed flags: {diag.get('changed_flags')}")
    print(f"  Main effects:  {diag.get('main_effects')}  |  Interactions: {diag.get('interaction_effects')}")

    if not proposals:
        if diag.get("reason"):
            print(f"  Reason: {diag['reason']}")
        print("  No Flagsmith rollback proposed.")
        return {"diagnosis": diag, "applied": None, "retry": None}

    for idx, prop in enumerate(proposals, start=1):
        print(f"  Option {idx}: set {prop['changes']} (keeps enabled: {prop['kept_enabled']})")

    if choice_fn is not None:
        selection = choice_fn(diag)
    else:
        raw = input("  Choose option number to apply (or Enter/0 to decline): ").strip()
        if not raw or raw == "0":
            selection = None
        else:
            picked = proposals[int(raw) - 1]["changes"]
            flag_name, new_value = next(iter(picked.items()))
            selection = (flag_name, new_value)

    if selection is None:
        print("  Declined. Flagsmith environment left untouched.")
        return {"diagnosis": diag, "applied": {"applied": False, "declined": True}, "retry": None}

    flag_name, new_value = selection
    applied = controller.apply_flag_rollback(incident_id, flag_name, new_value)
    print(f"  Apply result: {applied}")
    if not applied.get("applied"):
        return {"diagnosis": diag, "applied": applied, "retry": None}

    retry = controller.retry_import(incident_id)
    print(
        f"  Live retry: batch_id={retry.get('batch_id')} recovered={retry.get('recovered')} "
        f"served={retry.get('verified_flag_served')} records={format_ids([r['invoice_id'] for r in retry.get('records', [])])}"
    )
    return {"diagnosis": diag, "applied": applied, "retry": retry}


def _summarize_diag_text(diag: dict[str, object]) -> str:
    """Produce a concise operator summary from structured controller diagnosis output."""
    diagnosis = diag.get("diagnosis")
    changed = ", ".join(diag.get("changed_flags") or []) or "none"
    proposals = diag.get("proposals") or []
    if diagnosis == "already_passing":
        return "Captured configuration already passes all checks. No Flagsmith change is needed."
    if diagnosis == "no_rollback_supported":
        return f"Changed flags ({changed}) were replayed, but no configuration passes. Evidence does not support a rollback."
    if diagnosis == "inconclusive":
        return f"Diagnosis is inconclusive ({diag.get('reason') or 'insufficient evidence'}). No Flagsmith change proposed."
    if diagnosis == "ineligible_for_order_check":
        return f"Input is ineligible for paired row-order check ({diag.get('reason')})."
    if not proposals:
        return f"Diagnosis finished ({diagnosis}) with no rollback proposals."
    opts = "; ".join(f"set {p['changes']} (keeps {p['kept_enabled']})" for p in proposals)
    return f"Diagnosis: {diagnosis} across [{changed}]. Verified repair options: {opts}."


class AgentSessionManager:
    """Manages web HITL remediation sessions with ADK confirmation and 429 fallback."""

    def __init__(self, captures_dir: Path = CAPTURES_DIR) -> None:
        self.captures_dir = captures_dir
        self._sessions: dict[str, dict[str, object]] = {}

    async def start_session(
        self,
        incident_id: str,
        *,
        target: EnvTarget,
        batch_id: str | None = None,
        order_check: bool | None = None,
        prefer_adk: bool = True,
        adk_turn_fn: Callable[..., object] = run_adk_turn,
    ) -> dict[str, object]:
        env_path = capture_bundle_dir(self.captures_dir, incident_id) / "current_env.json"
        if not env_path.exists():
            return {"status": "error", "error": f"Missing capture bundle: {env_path.parent}"}

        controller = RemediationController(
            target=target,
            captures_dir=self.captures_dir,
            batch_id=batch_id,
            order_check=order_check,
        )
        resolved_batch_id, batch_err = controller.resolve_batch_id(incident_id)
        if batch_err is not None:
            return {"status": "blocked", "error": batch_err}
        if hasattr(target, "batch_id") and resolved_batch_id is not None:
            target.batch_id = resolved_batch_id

        load_dotenv()
        has_api_key = bool(os.environ.get("GEMINI_API_KEY", "").strip())
        session_id = f"sess-{uuid4().hex[:10]}"
        mode = "deterministic"
        fallback_reason: str | None = None
        agent_summary = ""
        runner: Runner | None = None
        confirmation_id: str | None = None
        pending_action: dict[str, object] | None = None
        adk_session_id = f"web-{session_id}"

        if prefer_adk and has_api_key:
            try:
                agent = build_agent(controller, retry_attempts=1)
                session_service = InMemorySessionService()
                runner = Runner(agent=agent, app_name="incident_replay", session_service=session_service)
                await session_service.create_session(
                    app_name="incident_replay", user_id="operator", session_id=adk_session_id
                )
                prompt = (
                    f"Investigate incident {incident_id}. Run diagnosis_incident first, explain all verified options "
                    "clearly if more than one rollback fixes the incident, and if a safe rollback exists, propose the "
                    "first verified option via apply_flag_rollback."
                )
                turn = await adk_turn_fn(
                    runner,
                    user_id="operator",
                    session_id=adk_session_id,
                    content=types.Content(role="user", parts=[types.Part(text=prompt)]),
                )
                mode = "adk_live"
                agent_summary = str(turn.get("text") or "")
                fc = turn.get("confirmation_call")
                if fc is not None:
                    confirmation_id = str(fc.id)
                    orig = (fc.args or {}).get("originalFunctionCall", {})
                    args = orig.get("args") or {}
                    if "flag_name" in args and "new_value" in args:
                        pending_action = {
                            "flag_name": str(args["flag_name"]),
                            "new_value": bool(args["new_value"]),
                        }
            except Exception as err:
                mode = "deterministic_fallback"
                fallback_reason = f"{type(err).__name__}: {err}"
                runner = None
                confirmation_id = None
        elif prefer_adk and not has_api_key:
            mode = "deterministic_fallback"
            fallback_reason = "GEMINI_API_KEY not configured on server"

        diag_view = controller._last_diag_views.get(incident_id)
        if diag_view is None:
            diag_view = controller.diagnose_incident(incident_id)

        proposals = diag_view.get("proposals") or []
        if not proposals:
            status = "no_action_needed"
        else:
            status = "awaiting_approval"
            if pending_action is None:
                first_changes = proposals[0]["changes"]
                fname, fval = next(iter(first_changes.items()))
                pending_action = {"flag_name": str(fname), "new_value": bool(fval)}

        if not agent_summary:
            agent_summary = _summarize_diag_text(diag_view)

        record: dict[str, object] = {
            "session_id": session_id,
            "incident_id": incident_id,
            "batch_id": resolved_batch_id,
            "status": status,
            "mode": mode,
            "fallback_reason": fallback_reason,
            "agent_summary": agent_summary,
            "diagnosis": diag_view,
            "proposals": proposals,
            "pending_action": pending_action,
            "applied": None,
            "retry": None,
            "controller": controller,
            "runner": runner,
            "adk_session_id": adk_session_id,
            "confirmation_id": confirmation_id,
            "adk_turn_fn": adk_turn_fn,
        }
        self._sessions[session_id] = record
        return self._public_view(record)

    async def decide_session(
        self,
        session_id: str,
        *,
        approved: bool,
        flag_name: str | None = None,
        new_value: bool | None = None,
    ) -> dict[str, object]:
        record = self._sessions.get(session_id)
        if record is None:
            return {"status": "error", "error": f"Unknown session {session_id!r}"}
        if record["status"] != "awaiting_approval":
            return {"status": "error", "error": f"Session {session_id!r} is already {record['status']!r}"}

        controller: RemediationController = record["controller"]  # type: ignore[assignment]
        incident_id = str(record["incident_id"])
        pending: dict[str, object] = record["pending_action"] or {}  # type: ignore[assignment]
        chosen_flag = flag_name if flag_name is not None else str(pending.get("flag_name", ""))
        chosen_val = new_value if new_value is not None else bool(pending.get("new_value", False))

        if not approved:
            if record["mode"] == "adk_live" and record["runner"] is not None and record["confirmation_id"]:
                try:
                    adk_turn_fn = record["adk_turn_fn"]
                    turn = await adk_turn_fn(  # type: ignore[operator]
                        record["runner"],
                        user_id="operator",
                        session_id=str(record["adk_session_id"]),
                        content=make_confirmation_reply(str(record["confirmation_id"]), False),
                    )
                    if turn.get("text"):
                        record["agent_summary"] = str(turn["text"])
                except Exception as err:
                    record["mode"] = "deterministic_fallback"
                    record["fallback_reason"] = f"Turn-2 ADK decline fallback ({type(err).__name__}: {err})"
            record["status"] = "declined"
            record["applied"] = {"applied": False, "declined": True}
            return self._public_view(record)

        matches_adk_pending = (
            chosen_flag == str(pending.get("flag_name", ""))
            and chosen_val == bool(pending.get("new_value", False))
        )
        if (
            record["mode"] == "adk_live"
            and record["runner"] is not None
            and record["confirmation_id"]
            and matches_adk_pending
        ):
            try:
                adk_turn_fn = record["adk_turn_fn"]
                turn = await adk_turn_fn(  # type: ignore[operator]
                    record["runner"],
                    user_id="operator",
                    session_id=str(record["adk_session_id"]),
                    content=make_confirmation_reply(str(record["confirmation_id"]), True),
                )
                if turn.get("text"):
                    record["agent_summary"] = str(turn["text"])
            except Exception as err:
                record["mode"] = "deterministic_fallback"
                record["fallback_reason"] = f"Turn-2 ADK resume fallback ({type(err).__name__}: {err})"

        applied = controller._last_apply_results.get(incident_id)
        if applied is None:
            applied = controller.apply_flag_rollback(incident_id, chosen_flag, chosen_val)
        record["applied"] = applied

        if not applied.get("applied"):
            record["status"] = "blocked"
            return self._public_view(record)

        retry = controller._last_retry_results.get(incident_id)
        if retry is None:
            retry = controller.retry_import(incident_id)
        record["retry"] = retry
        record["status"] = "recovered" if retry.get("recovered") else "completed"
        if record["mode"] != "adk_live":
            record["agent_summary"] = (
                f"Applied {applied.get('changed')} via Flagsmith Management API, retried /import, "
                f"and read back batch {retry.get('batch_id')} (recovered={retry.get('recovered')})."
            )
        return self._public_view(record)

    def get_session(self, session_id: str) -> dict[str, object] | None:
        record = self._sessions.get(session_id)
        return self._public_view(record) if record is not None else None

    @staticmethod
    def _public_view(record: dict[str, object]) -> dict[str, object]:
        return {
            "session_id": record["session_id"],
            "incident_id": record["incident_id"],
            "batch_id": record["batch_id"],
            "status": record["status"],
            "mode": record["mode"],
            "fallback_reason": record["fallback_reason"],
            "agent_summary": record["agent_summary"],
            "diagnosis": record["diagnosis"],
            "proposals": record["proposals"],
            "pending_action": record["pending_action"],
            "applied": record["applied"],
            "retry": record["retry"],
        }


async def run_interactive_cli(
    incident_id: str,
    captures_dir: Path = CAPTURES_DIR,
    target: EnvTarget | None = None,
    offline_agent: bool = False,
    batch_id: str | None = None,
    order_check: bool | None = None,
) -> int:
    """Run an interactive ADK (or deterministic fallback) remediation session for an incident."""
    env_path = capture_bundle_dir(captures_dir, incident_id) / "current_env.json"
    if not env_path.exists():
        print(f"Missing capture bundle: {captures_dir / incident_id}")
        return 2

    resolved_target = target or LocalSnapshotTarget(json.loads(env_path.read_text()))
    controller = RemediationController(
        target=resolved_target,
        captures_dir=captures_dir,
        batch_id=batch_id,
        order_check=order_check,
    )
    resolved_batch_id, batch_err = controller.resolve_batch_id(incident_id)
    if batch_err is not None:
        print(f"Blocked before live action: {batch_err}")
        return 2
    if hasattr(resolved_target, "batch_id") and resolved_batch_id is not None:
        resolved_target.batch_id = resolved_batch_id

    if offline_agent:
        run_offline_agent(controller, incident_id)
        return 0

    agent = build_agent(controller)
    session_service = InMemorySessionService()
    runner = Runner(agent=agent, app_name="incident_replay", session_service=session_service)
    session_id = f"cli-{incident_id}"
    await session_service.create_session(app_name="incident_replay", user_id="operator", session_id=session_id)

    prompt = (
        f"Investigate incident {incident_id}. Run diagnosis first, summarize the evidence, "
        "and if a safe rollback exists, propose the first verified option via apply_flag_rollback."
    )
    try:
        turn = await run_adk_turn(
            runner,
            user_id="operator",
            session_id=session_id,
            content=types.Content(role="user", parts=[types.Part(text=prompt)]),
        )
    except Exception as err:
        print(f"ADK call failed ({err}); falling back to deterministic offline approval loop.\n")
        run_offline_agent(controller, incident_id)
        return 0

    if turn["text"]:
        print(turn["text"])

    while turn["confirmation_call"] is not None:
        fc = turn["confirmation_call"]
        orig = (fc.args or {}).get("originalFunctionCall", {})
        print("\n[HUMAN APPROVAL REQUIRED]")
        print(f"  Tool: {orig.get('name')}  Args: {orig.get('args')}")
        choice = input("  Approve this Flagsmith change? [y/N]: ").strip().lower()
        approved = choice in {"y", "yes"}
        try:
            turn = await run_adk_turn(
                runner,
                user_id="operator",
                session_id=session_id,
                content=make_confirmation_reply(fc.id, approved),
            )
            if turn["text"]:
                print("\n" + turn["text"])
        except Exception as err:
            print(f"\nADK resume failed ({err}); completing decision via deterministic controller.")
            if not approved:
                print("  Declined. Flagsmith environment left untouched.")
                return 0
            if incident_id not in controller._applied:
                args_map = orig.get("args") or {}
                applied = controller.apply_flag_rollback(
                    incident_id, str(args_map.get("flag_name", "")), bool(args_map.get("new_value", False))
                )
                print(f"  Apply result: {applied}")
                if not applied.get("applied"):
                    return 0
            if incident_id not in controller._last_retry_results:
                retry = controller.retry_import(incident_id)
                print(
                    f"  Live retry: batch_id={retry.get('batch_id')} recovered={retry.get('recovered')} "
                    f"served={retry.get('verified_flag_served')} records={format_ids([r['invoice_id'] for r in retry.get('records', [])])}"
                )
            return 0
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Stage 2/3 remediation agent for an incident.")
    parser.add_argument("incident_id", help="Incident ID inside captures/")
    parser.add_argument("--captures-dir", type=Path, default=CAPTURES_DIR)
    parser.add_argument("--live", action="store_true", help="Use live self-hosted Flagsmith + FastAPI target")
    parser.add_argument("--config", type=Path, default=Path(".flagsmith.local.json"))
    parser.add_argument("--batch-id", help="Target batch_id when retrying live /import")
    parser.add_argument(
        "--order-check",
        action="store_true",
        default=None,
        help="Run paired row-order diagnosis via shared replay logic",
    )
    parser.add_argument("--offline-agent", action="store_true", help="Use deterministic tool loop without Gemini API")
    args = parser.parse_args()

    target: EnvTarget | None = None
    if args.live:
        from incident_replay.flagsmith_client import LiveFlagsmithTarget, load_flagsmith_config

        target = LiveFlagsmithTarget(load_flagsmith_config(args.config), batch_id=args.batch_id)

    return asyncio.run(
        run_interactive_cli(
            args.incident_id,
            captures_dir=args.captures_dir,
            target=target,
            offline_agent=args.offline_agent,
            batch_id=args.batch_id,
            order_check=args.order_check,
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
