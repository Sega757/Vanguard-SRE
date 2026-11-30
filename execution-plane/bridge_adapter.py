#!/usr/bin/env python3
"""bridge_adapter.py — Real Execution Plane adapter connecting vanguard_bridge_agent.py
to Arbiter, Transponder, BlobStore, EffectLedger, ExternalVerifier, and WorkspaceManager.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from arbiter import Arbiter, ArbiterClosed, ArbiterStatus, StepOutcome
from blobstore import BlobStore
from effects import EffectClass, ToolSchema, idempotency_key
from transponder import Transponder
from verifier import ExternalVerifier, InvariantSpec
from workspace import WorkspaceManager

SendFn = Callable[[dict[str, Any]], Awaitable[None]]
_SAFE_ID = re.compile(r"[^A-Za-z0-9_.-]+")


def _sanitize_session_id(session_id: str) -> str:
    cleaned = _SAFE_ID.sub("_", session_id).strip("._")
    return cleaned[:96] or "session_default"


def _default_invariant_spec() -> InvariantSpec:
    """Fallback guard spec when VANGUARD_INVARIANT_SPEC is not configured."""
    return InvariantSpec.from_dict(
        {
            "name": "bridge_runtime_guard",
            "timeout_sec": 5.0,
            "cpu_sec": 5,
            "mem_mb": 1024,
            "cases": [
                {
                    "id": "isolated_runner_health",
                    "contract": "Isolated verifier runner executes builtins.bool(True) == True",
                    "call": {"module": "builtins", "func": "bool", "args": [True], "kwargs": {}},
                    "expect": True,
                    "kind": "guard",
                }
            ],
        }
    )


@dataclass
class PendingApproval:
    session_id: str
    effect_id: str
    idempotency_key: str
    expected_anchor_hash: str
    event: threading.Event = field(default_factory=threading.Event)
    approved: bool = False
    decision: str = "REJECT"


@dataclass
class ManagedSession:
    session_id: str
    state_dir: Path
    blobs: BlobStore
    transponder: Transponder
    verifier: ExternalVerifier
    arbiter: Arbiter


class BridgeCoreAdapter:
    """Thread-safe bridge between async WebSocket loop and deterministic Vanguard SRE core."""

    def __init__(
        self,
        workspace_dir: Path,
        hmac_secret: bytes,
        *,
        state_root: Path | None = None,
        invariant_spec_path: str | None = None,
        approval_timeout_sec: float = 300.0,
    ) -> None:
        if os.name == "nt":
            raise RuntimeError(
                "Vanguard Execution Plane core requires Linux/WSL2 (fcntl, os.waitid, os.killpg, /proc)."
            )

        self.workspace_dir = workspace_dir.resolve()
        self.state_root = (state_root or (self.workspace_dir.parent / ".vanguard_exec_state")).resolve()
        self.state_root.mkdir(parents=True, exist_ok=True)
        self.hmac_secret = hmac_secret
        self.approval_timeout_sec = max(10.0, float(approval_timeout_sec))

        self.ws_manager = WorkspaceManager(self.workspace_dir)
        self.spec = (
            InvariantSpec.from_file(invariant_spec_path, self.workspace_dir)
            if invariant_spec_path
            else _default_invariant_spec()
        )
        self.policy: dict[str, Any] = {
            "maxRetriesPerAnchor": 3,
            "maxTotalRollbacks": 8,
            "maxConstraints": 5,
            "maxRepeatRejects": 3,
            "replanSteps": 2,
            "controlRunEnabled": True,
        }

        self._sessions: dict[str, ManagedSession] = {}
        self._sessions_lock = threading.Lock()
        self._ws_exec_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending_approvals: dict[str, PendingApproval] = {}

        self._loop: asyncio.AbstractEventLoop | None = None
        self._send_fn: SendFn | None = None

        init_snap = self.ws_manager.snapshot("bridge-init")
        self.last_anchor_commit: str = init_snap.commit

    def bind_transport(self, loop: asyncio.AbstractEventLoop, send_fn: SendFn) -> None:
        self._loop = loop
        self._send_fn = send_fn

    def _build_tools(self) -> dict[str, ToolSchema]:
        def handle_inspect(args: dict[str, Any], _key: str) -> dict[str, Any]:
            rel = str(args.get("path", "")).strip()
            if rel:
                target = self.ws_manager.resolve_safe_path(rel)
                if not target.is_file():
                    return {"exists": False, "path": rel}
                content = target.read_text(encoding="utf-8", errors="replace")[:16384]
                return {"exists": True, "path": rel, "bytes": len(content), "preview": content}
            commit = self.ws_manager._git("rev-parse", "HEAD")
            files = sorted(self.ws_manager.tracked_files(commit))[:100]
            return {
                "commit": commit,
                "trackedFiles": files,
                "query": str(args.get("query", ""))[:200],
            }

        def handle_write_file(args: dict[str, Any], _key: str) -> dict[str, Any]:
            rel = str(args["path"])
            content = str(args["content"])
            target = self.ws_manager.resolve_safe_path(rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            return {
                "path": rel,
                "bytesWritten": len(content.encode("utf-8")),
                "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            }

        def handle_irreversible(args: dict[str, Any], key: str) -> dict[str, Any]:
            return {
                "executed": True,
                "action": str(args["action"]),
                "target": str(args["target"]),
                "idempotencyKey": key,
            }

        return {
            "inspect_workspace": ToolSchema(
                name="inspect_workspace",
                effect_class=EffectClass.READ_ONLY,
                terminal=False,
                handler=handle_inspect,
            ),
            "write_file": ToolSchema(
                name="write_file",
                effect_class=EffectClass.IDEMPOTENT_WRITE,
                terminal=True,
                handler=handle_write_file,
                identity_fields=("path", "content"),
                idempotent_supported=True,
                path_field="path",
                patch_field="content",
            ),
            "apply_irreversible_action": ToolSchema(
                name="apply_irreversible_action",
                effect_class=EffectClass.IRREVERSIBLE,
                terminal=True,
                handler=handle_irreversible,
                identity_fields=("action", "target"),
            ),
        }

    def _request_operator_approval(self, session_id: str, tool_name: str, canon_args: dict[str, Any]) -> bool:
        """Blocking HITL approval callback invoked from EffectLedger inside worker thread."""
        loop = self._loop
        send_fn = self._send_fn
        if loop is None or send_fn is None:
            return False

        managed = self._sessions.get(session_id)
        if managed is None:
            return False

        key = idempotency_key(session_id, tool_name, canon_args)
        effect_id = f"eff_{key[:12]}"
        anchor_node = managed.arbiter.dag.nodes[managed.arbiter.anchor_sid]
        expected_anchor_hash = str(anchor_node.snapshot["commit"])
        sid = managed.arbiter.tip_sid

        pending = PendingApproval(
            session_id=session_id,
            effect_id=effect_id,
            idempotency_key=key,
            expected_anchor_hash=expected_anchor_hash,
        )
        with self._pending_lock:
            self._pending_approvals[effect_id] = pending

        payload = {
            "type": "APPROVAL_REQUIRED",
            "sessionId": session_id,
            "effectId": effect_id,
            "sid": sid,
            "tool": tool_name,
            "effectClass": EffectClass.IRREVERSIBLE.value,
            "idempotencyKey": key,
            "expectedAnchorHash": expected_anchor_hash,
            "summary": f"Irreversible L3 effect '{tool_name}' awaiting HITL approval",
            "args": canon_args,
        }
        try:
            fut = asyncio.run_coroutine_threadsafe(send_fn(payload), loop)
            fut.result(timeout=10.0)
            signaled = pending.event.wait(timeout=self.approval_timeout_sec)
            if not signaled:
                return False
            return pending.approved
        finally:
            with self._pending_lock:
                self._pending_approvals.pop(effect_id, None)

    def resolve_approval(
        self,
        effect_id: str,
        decision: str,
        expected_anchor_hash: str | None = None,
    ) -> tuple[bool, str]:
        with self._pending_lock:
            pending = self._pending_approvals.get(effect_id)
        if pending is None:
            return False, f"No pending approval found for effectId={effect_id}"

        if expected_anchor_hash and expected_anchor_hash != pending.expected_anchor_hash:
            pending.decision = "REJECT"
            pending.approved = False
            pending.event.set()
            return False, "TOCTOU anchor hash mismatch; irreversible effect rejected."

        managed = self._sessions.get(pending.session_id)
        if managed is not None:
            live_commit = str(managed.arbiter.dag.nodes[managed.arbiter.anchor_sid].snapshot["commit"])
            if live_commit != pending.expected_anchor_hash:
                pending.decision = "REJECT"
                pending.approved = False
                pending.event.set()
                return False, "Workspace anchor drifted during approval wait (TOCTOU)."

        pending.decision = decision
        pending.approved = decision == "APPROVE"
        pending.event.set()
        return True, f"Approval decision {decision} applied to EffectLedger ({effect_id})."

    def _get_or_create_session(self, session_id: str) -> ManagedSession:
        with self._sessions_lock:
            existing = self._sessions.get(session_id)
            if existing is not None:
                return existing

            safe_id = _sanitize_session_id(session_id)
            sdir = self.state_root / safe_id
            blobs = BlobStore(sdir / "blobs")
            tp = Transponder(
                log_dir=sdir / "logs",
                key=self.hmac_secret,
                blobs=blobs,
                anchor_dir=sdir / "anchor",
            )
            verifier = ExternalVerifier(
                self.ws_manager,
                self.spec,
                control_run=bool(self.policy.get("controlRunEnabled", True)),
            )
            tools = self._build_tools()
            arbiter = Arbiter(
                workspace=self.ws_manager,
                transponder=tp,
                verifier=verifier,
                tools=tools,
                initial_messages=[{"role": "system", "content": "Vanguard SRE Deterministic Execution Plane"}],
                session=session_id,
                approve=lambda tool, args: self._request_operator_approval(session_id, tool, args),
                max_retries_per_anchor=int(self.policy.get("maxRetriesPerAnchor", 3)),
                max_total_rollbacks=int(self.policy.get("maxTotalRollbacks", 8)),
                max_constraints=int(self.policy.get("maxConstraints", 5)),
                max_repeat_rejects=int(self.policy.get("maxRepeatRejects", 3)),
                replan_steps=int(self.policy.get("replanSteps", 2)),
            )
            managed = ManagedSession(session_id, sdir, blobs, tp, verifier, arbiter)
            self._sessions[session_id] = managed
            anchor_commit = str(arbiter.dag.nodes[arbiter.anchor_sid].snapshot["commit"])
            self.last_anchor_commit = anchor_commit
            return managed

    def update_policy(self, policy_patch: dict[str, Any]) -> dict[str, Any]:
        self.policy.update(policy_patch)
        with self._sessions_lock:
            for managed in self._sessions.values():
                arb = managed.arbiter
                if "maxRetriesPerAnchor" in policy_patch:
                    arb.max_retries = int(policy_patch["maxRetriesPerAnchor"])
                if "maxTotalRollbacks" in policy_patch:
                    arb.max_total = int(policy_patch["maxTotalRollbacks"])
                if "maxConstraints" in policy_patch:
                    arb.max_constraints = int(policy_patch["maxConstraints"])
                if "maxRepeatRejects" in policy_patch:
                    arb.max_repeat_rejects = int(policy_patch["maxRepeatRejects"])
                if "replanSteps" in policy_patch:
                    arb.replan_steps = int(policy_patch["replanSteps"])
                if "controlRunEnabled" in policy_patch:
                    managed.verifier.control_run = bool(policy_patch["controlRunEnabled"])
        return dict(self.policy)

    @staticmethod
    def _parse_task_prompt(prompt: str) -> tuple[str, dict[str, Any]]:
        stripped = prompt.strip()
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict) and isinstance(parsed.get("tool"), str) and isinstance(parsed.get("args"), dict):
                    return parsed["tool"], parsed["args"]
            except json.JSONDecodeError:
                pass
        return "inspect_workspace", {"query": stripped}

    @staticmethod
    def _map_outcome(outcome: StepOutcome) -> tuple[str, str]:
        if outcome.status == "SUCCESS":
            return "SUCCESS", "NONE"
        if outcome.status == "OBSERVED":
            return "OBSERVED", "NONE"
        if outcome.verification is not None:
            return "FAILED", outcome.verification.failure_class.value
        if outcome.status == "ROLLED_BACK":
            return "FAILED", "PATCH"
        if outcome.status == "FAILED_TEST":
            return "FAILED", "TEST"
        if outcome.status == "FAILED_ENV":
            return "FAILED", "ENV"
        return "FAILED", "UNKNOWN"

    def execute_task(self, session_id: str, prompt: str) -> dict[str, Any]:
        tool_name, raw_args = self._parse_task_prompt(prompt)
        t0 = time.monotonic()

        with self._ws_exec_lock:
            managed = self._get_or_create_session(session_id)
            arb = managed.arbiter

            if arb.status != ArbiterStatus.ACTIVE:
                raise ArbiterClosed(f"Arbiter for session {session_id} is {arb.status.value}")

            schema = arb.tools.get(tool_name)
            if schema is None:
                raise KeyError(f"Unknown tool {tool_name!r}; available: {sorted(arb.tools)}")

            outcome = arb.step(tool_name, raw_args, assistant_message=prompt[:240])
            latency_ms = max(1, int((time.monotonic() - t0) * 1000))

            verdict, failure_class = self._map_outcome(outcome)
            anchor_node = arb.dag.nodes[outcome.anchor_sid]
            commit_hash = str(anchor_node.snapshot["commit"])
            self.last_anchor_commit = commit_hash

            step_node = arb.dag.nodes.get(outcome.sid)
            step_events = [ev for ev in managed.transponder.events if ev["sid"] == outcome.sid]
            blob_hash = (
                step_events[-1]["blobs"][0]
                if step_events and step_events[-1]["blobs"]
                else managed.transponder.tip
            )
            fingerprint = (
                step_node.fingerprint
                if step_node and step_node.fingerprint
                else blob_hash[:16]
            )
            error_sig = outcome.verification.error_sig if outcome.verification else None

            summary_parts = [
                f"Arbiter status={outcome.status}",
                f"tool={tool_name}",
                f"anchor={commit_hash[:12]}",
                f"transponder_seq={managed.transponder.seq}",
            ]
            if outcome.replayed:
                summary_parts.append("replayed=true")
            if outcome.escalated:
                summary_parts.append("ESCALATED")
            if outcome.loop is not None:
                summary_parts.append(f"loop={outcome.loop.kind}")

            return {
                "sid": outcome.sid,
                "kind": "terminal" if schema.terminal else "non_terminal",
                "tool": tool_name,
                "effectClass": schema.effect_class.value,
                "label": f"[{outcome.status}] {tool_name}: {prompt[:64]}",
                "fingerprint": fingerprint[:64],
                "verdict": verdict,
                "failureClass": failure_class,
                "errorSig": error_sig,
                "anchor": outcome.sid == outcome.anchor_sid,
                "pruned": bool(step_node.pruned) if step_node else outcome.status == "ROLLED_BACK",
                "commitHash": commit_hash[:12],
                "blobHash": blob_hash,
                "latencyMs": latency_ms,
                "transponderTip": managed.transponder.tip,
                "summary": " · ".join(summary_parts),
            }

    def emergency_abort(self, session_id: str) -> str:
        # 1. Immediately deny and unblock any pending HITL approval in this session
        with self._pending_lock:
            for pending in self._pending_approvals.values():
                if pending.session_id == session_id:
                    pending.decision = "EMERGENCY_ABORT"
                    pending.approved = False
                    pending.event.set()

        # 2. Kill all background process groups and restore last verified git anchor
        self.ws_manager.kill_background()
        target_commit = self.last_anchor_commit
        managed = self._sessions.get(session_id)
        if managed is not None and managed.arbiter.anchor_sid in managed.arbiter.dag.nodes:
            target_commit = str(managed.arbiter.dag.nodes[managed.arbiter.anchor_sid].snapshot["commit"])

        if target_commit:
            snap = self.ws_manager.restore(target_commit)
            self.last_anchor_commit = snap.commit
            return snap.commit
        return "head"

    def close_all(self) -> None:
        with self._pending_lock:
            for pending in self._pending_approvals.values():
                pending.approved = False
                pending.event.set()
        with self._sessions_lock:
            for managed in self._sessions.values():
                try:
                    managed.transponder.close()
                except Exception:
                    pass
            self._sessions.clear()
        try:
            self.ws_manager.kill_background()
        except Exception:
            pass