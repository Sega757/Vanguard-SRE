#!/usr/bin/env python3
"""vanguard_bridge_agent.py — Hardened Python Execution Plane connector (protocol v2.1).

Place alongside Vanguard SRE core modules:
  arbiter.py, audit.py, blobstore.py, bridge_adapter.py, effects.py,
  transponder.py, verifier.py, workspace.py

Run (Linux / WSL2):
  pip install websockets
  VANGUARD_CONTROL_PLANE_WS="ws://localhost:3000/ws/bridge" \
  VANGUARD_BRIDGE_HMAC_SECRET="your-shared-secret" \
  VANGUARD_WORKSPACE_DIR="./workspace" \
  python3 vanguard_bridge_agent.py
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import importlib
import json
import math
import os
import secrets
import signal
import sys
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

try:
    import websockets
except ImportError:
    print(
        "Ошибка: установите пакет websockets (pip install websockets).",
        file=sys.stderr,
    )
    sys.exit(1)

AGENT_VERSION = "2.1.2"
PROTOCOL_VERSION = "2.1"
COMPANION_MODULES = (
    "arbiter",
    "transponder",
    "workspace",
    "verifier",
    "audit",
    "blobstore",
    "effects",
    "bridge_adapter",
)

CONTROL_PLANE_WS = os.environ.get("VANGUARD_CONTROL_PLANE_WS", "ws://localhost:3000/ws/bridge")
HMAC_SECRET = os.environ.get("VANGUARD_BRIDGE_HMAC_SECRET", "").strip().encode("utf-8")
WORKSPACE_DIR = Path(os.environ.get("VANGUARD_WORKSPACE_DIR", "./workspace")).resolve()
INVARIANT_SPEC_PATH = os.environ.get("VANGUARD_INVARIANT_SPEC", "").strip() or None
HEARTBEAT_INTERVAL_SEC = max(5, int(os.environ.get("VANGUARD_HEARTBEAT_SEC", "15")))
APPROVAL_TIMEOUT_SEC = float(os.environ.get("VANGUARD_APPROVAL_TIMEOUT_SEC", "300"))
MAX_SKEW_SEC = 30

SendFn = Callable[[dict[str, Any]], Awaitable[None]]


def _normalize_canonical(obj: Any) -> Any:
    if isinstance(obj, bool) or obj is None or isinstance(obj, (str, int)):
        return obj
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError("Non-finite float (NaN/Infinity) is forbidden in canonical JSON")
        return int(obj) if obj.is_integer() else obj
    if isinstance(obj, (list, tuple)):
        return [_normalize_canonical(x) for x in obj]
    if isinstance(obj, dict):
        return {str(k): _normalize_canonical(v) for k, v in obj.items()}
    raise TypeError(f"Unsupported type in canonical JSON: {type(obj).__name__}")


def canonical_json(obj: Any) -> str:
    """Каноническая сериализация JSON, побайтово совместимая с server/protocolSchema.ts."""
    normalized = _normalize_canonical(obj)
    return json.dumps(
        normalized,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


def sign_envelope(payload: dict[str, Any], secret: bytes | None = None) -> dict[str, Any]:
    key = HMAC_SECRET if secret is None else secret
    if not key:
        raise ValueError("VANGUARD_BRIDGE_HMAC_SECRET is required (fail-closed)")
    ts = int(time.time() * 1000)
    nonce = secrets.token_hex(12)
    body = canonical_json({"timestamp": ts, "nonce": nonce, "payload": payload})
    sig = hmac.new(key, body.encode("utf-8"), hashlib.sha256).hexdigest()
    return {
        "timestamp": ts,
        "nonce": nonce,
        "signature": sig,
        "payload": payload,
    }


def verify_envelope(
    raw: dict[str, Any],
    seen_nonces: dict[str, float],
    secret: bytes | None = None,
) -> dict[str, Any]:
    key = HMAC_SECRET if secret is None else secret
    if not key:
        raise ValueError("VANGUARD_BRIDGE_HMAC_SECRET is required (fail-closed)")

    ts = int(raw.get("timestamp", 0))
    nonce = str(raw.get("nonce", ""))
    sig = str(raw.get("signature", "")).lower()
    payload = raw.get("payload")

    if not isinstance(payload, dict) or len(nonce) < 8:
        raise ValueError("Invalid bridge envelope structure")
    if len(sig) != 64:
        raise ValueError("Invalid HMAC-SHA256 signature length")

    now = time.time()
    skew = abs(now - (ts / 1000.0))
    if skew > MAX_SKEW_SEC:
        raise ValueError(f"Envelope timestamp outside {MAX_SKEW_SEC}s replay window (skew={skew:.1f}s)")

    if len(seen_nonces) > 1000:
        expired = [k for k, exp in seen_nonces.items() if exp < now]
        for k in expired:
            del seen_nonces[k]

    if nonce in seen_nonces:
        raise ValueError("Replay detected: duplicate nonce")

    expected_body = canonical_json({"timestamp": ts, "nonce": nonce, "payload": payload})
    expected_sig = hmac.new(key, expected_body.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected_sig):
        raise ValueError("HMAC-SHA256 signature verification failed")

    seen_nonces[nonce] = now + (MAX_SKEW_SEC * 2)
    return payload


def detect_companion_modules() -> tuple[list[str], dict[str, Any]]:
    script_dir = Path(__file__).resolve().parent
    if str(script_dir) not in sys.path:
        sys.path.insert(0, str(script_dir))

    detected_names: list[str] = []
    loaded: dict[str, Any] = {}
    for mod_name in COMPANION_MODULES:
        candidate = script_dir / f"{mod_name}.py"
        if candidate.exists():
            detected_names.append(f"{mod_name}.py")
            try:
                loaded[mod_name] = importlib.import_module(mod_name)
            except Exception as exc:
                print(f"[BRIDGE] Модуль {mod_name}.py найден, но не импортирован: {exc}", file=sys.stderr)
    return detected_names, loaded


class LocalExecutionBridge:
    def __init__(self) -> None:
        self.detected_modules, self.loaded_modules = detect_companion_modules()
        self.adapter: Any = None
        self.last_anchor_commit: str | None = None
        self.active_tasks: dict[str, asyncio.Task[None]] = {}

        adapter_mod = self.loaded_modules.get("bridge_adapter")
        if adapter_mod and hasattr(adapter_mod, "BridgeCoreAdapter"):
            self.adapter = adapter_mod.BridgeCoreAdapter(
                workspace_dir=WORKSPACE_DIR,
                hmac_secret=HMAC_SECRET,
                invariant_spec_path=INVARIANT_SPEC_PATH,
                approval_timeout_sec=APPROVAL_TIMEOUT_SEC,
            )
            self.last_anchor_commit = self.adapter.last_anchor_commit
        else:
            raise RuntimeError(
                "bridge_adapter.py не загружен. Запустите агент в Linux/WSL2 рядом с модулями Execution Plane."
            )

    def bind_transport(self, loop: asyncio.AbstractEventLoop, send_fn: SendFn) -> None:
        self.adapter.bind_transport(loop, send_fn)

    async def _run_task_background(
        self,
        session_id: str,
        cmd: dict[str, Any],
        send_fn: SendFn,
    ) -> None:
        prompt = str(cmd.get("prompt", ""))
        try:
            result = await asyncio.to_thread(self.adapter.execute_task, session_id, prompt)
            self.last_anchor_commit = self.adapter.last_anchor_commit

            await send_fn(
                {
                    "type": "DAG_NODE",
                    "sessionId": session_id,
                    "node": {
                        "sid": result["sid"],
                        "pid": cmd.get("anchorSid"),
                        "kind": result["kind"],
                        "tool": result["tool"],
                        "label": result["label"],
                        "effectClass": result["effectClass"],
                        "fingerprint": result["fingerprint"],
                        "verdict": result["verdict"],
                        "failureClass": result["failureClass"],
                        "errorSig": result["errorSig"],
                        "anchor": bool(result["anchor"]),
                        "pruned": bool(result["pruned"]),
                        "dryRun": False,
                        "commitHash": result["commitHash"],
                        "blobHash": result["blobHash"],
                        "latencyMs": int(result["latencyMs"]),
                        "createdAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    },
                }
            )
            await send_fn(
                {
                    "type": "VERIFIER_VERDICT",
                    "sessionId": session_id,
                    "sid": result["sid"],
                    "verdict": result["verdict"],
                    "failureClass": result["failureClass"],
                    "summary": result["summary"],
                }
            )
        except asyncio.CancelledError:
            print(f"[BRIDGE] Задача в сессии {session_id} прервана по EMERGENCY_ABORT.", file=sys.stderr)
            raise
        except Exception as exc:
            print(f"[BRIDGE] Ошибка выполнения TASK_DISPATCH ({session_id}): {exc}", file=sys.stderr)
            await send_fn(
                {
                    "type": "VERIFIER_VERDICT",
                    "sessionId": session_id,
                    "sid": f"err_{secrets.token_hex(4)}",
                    "verdict": "FAILED",
                    "failureClass": "ENV",
                    "summary": f"Execution Plane error: {exc}",
                }
            )
        finally:
            if self.active_tasks.get(session_id) is asyncio.current_task():
                self.active_tasks.pop(session_id, None)

    async def handle_command(self, cmd: dict[str, Any], send_fn: SendFn) -> None:
        ctype = cmd.get("type")
        session_id = str(cmd.get("sessionId", "session_default"))

        if ctype == "PING":
            payload: dict[str, Any] = {
                "type": "PONG",
                "ts": int(time.time() * 1000),
                "workspace": str(WORKSPACE_DIR),
                "modules": self.detected_modules,
            }
            if cmd.get("pingSentAt") is not None:
                payload["pingSentAt"] = int(cmd["pingSentAt"])
            await send_fn(payload)
            return

        if ctype == "ARBITER_POLICY":
            self.adapter.update_policy(cmd.get("policy", {}))
            await send_fn(
                {
                    "type": "BRIDGE_ACK",
                    "sessionId": session_id,
                    "message": "Политика Арбитра обновлена в реальном Python Execution Plane.",
                }
            )
            return

        if ctype == "EMERGENCY_ABORT":
            reason = str(cmd.get("reason", "Operator emergency abort"))
            running = self.active_tasks.pop(session_id, None)
            if running and not running.done():
                running.cancel()
            restored_commit = await asyncio.to_thread(self.adapter.emergency_abort, session_id)
            self.last_anchor_commit = restored_commit
            await send_fn(
                {
                    "type": "EMERGENCY_ABORT_ACK",
                    "sessionId": session_id,
                    "restoredCommit": restored_commit,
                    "reason": reason,
                }
            )
            return

        if ctype == "TASK_DISPATCH":
            if session_id in self.active_tasks and not self.active_tasks[session_id].done():
                await send_fn(
                    {
                        "type": "BRIDGE_ACK",
                        "sessionId": session_id,
                        "message": "Предыдущая задача в этой сессии ещё выполняется; запрос отклонён.",
                    }
                )
                return
            task = asyncio.create_task(self._run_task_background(session_id, cmd, send_fn))
            self.active_tasks[session_id] = task
            return

        if ctype == "APPROVAL_DECISION":
            effect_id = str(cmd.get("effectId", ""))
            decision = str(cmd.get("decision", "REJECT"))
            expected_anchor = cmd.get("expectedAnchorHash")
            _ok, message = self.adapter.resolve_approval(
                effect_id=effect_id,
                decision=decision,
                expected_anchor_hash=str(expected_anchor) if expected_anchor else None,
            )
            await send_fn(
                {
                    "type": "BRIDGE_ACK",
                    "sessionId": session_id,
                    "effectId": effect_id,
                    "decision": decision,
                    "message": message,
                }
            )

    def close(self) -> None:
        if self.adapter is not None:
            self.adapter.close_all()


async def heartbeat_loop(
    bridge: LocalExecutionBridge,
    send_fn: SendFn,
    stop_event: asyncio.Event,
) -> None:
    while not stop_event.is_set():
        await asyncio.sleep(HEARTBEAT_INTERVAL_SEC)
        if stop_event.is_set():
            break
        await send_fn(
            {
                "type": "HEARTBEAT",
                "ts": int(time.time() * 1000),
                "protocolVersion": PROTOCOL_VERSION,
                "modules": bridge.detected_modules,
            }
        )


async def run_agent() -> None:
    if not HMAC_SECRET:
        print(
            "[FATAL] VANGUARD_BRIDGE_HMAC_SECRET не задан. Запуск заблокирован политикой fail-closed.",
            file=sys.stderr,
        )
        sys.exit(2)

    bridge = LocalExecutionBridge()
    seen_nonces: dict[str, float] = {}
    stop_event = asyncio.Event()
    backoff_sec = 2
    loop = asyncio.get_running_loop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    print(
        f"[BRIDGE] Инициализация Vanguard Bridge v{AGENT_VERSION} (протокол {PROTOCOL_VERSION}) · "
        f"модули: {', '.join(bridge.detected_modules)}"
    )

    try:
        while not stop_event.is_set():
            hb_task: asyncio.Task[None] | None = None
            try:
                print(f"[BRIDGE] Подключение к Control Plane: {CONTROL_PLANE_WS}")
                async with websockets.connect(CONTROL_PLANE_WS, ping_interval=20, ping_timeout=10) as ws:
                    send_lock = asyncio.Lock()

                    async def send_signed(payload: dict[str, Any]) -> None:
                        frame = json.dumps(sign_envelope(payload), ensure_ascii=False)
                        async with send_lock:
                            await ws.send(frame)

                    bridge.bind_transport(loop, send_signed)

                    await send_signed(
                        {
                            "type": "BRIDGE_HELLO",
                            "agentVersion": AGENT_VERSION,
                            "protocolVersion": PROTOCOL_VERSION,
                            "workspace": str(WORKSPACE_DIR),
                            "hasWorkspaceManager": True,
                            "modules": bridge.detected_modules,
                            "anchorCommit": bridge.last_anchor_commit,
                        }
                    )
                    backoff_sec = 2
                    print("[BRIDGE] Соединение установлено и аутентифицировано по HMAC-SHA256.")

                    hb_task = asyncio.create_task(heartbeat_loop(bridge, send_signed, stop_event))

                    async for message in ws:
                        if stop_event.is_set():
                            break
                        try:
                            raw = json.loads(message)
                            cmd = verify_envelope(raw, seen_nonces)
                            await bridge.handle_command(cmd, send_signed)
                        except Exception as exc:
                            print(f"[BRIDGE] Ошибка обработки пакета: {exc}", file=sys.stderr)
            except Exception as exc:
                print(
                    f"[BRIDGE] Разрыв соединения ({exc}). Повтор через {backoff_sec}с...",
                    file=sys.stderr,
                )
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=backoff_sec)
                except asyncio.TimeoutError:
                    pass
                backoff_sec = min(30, backoff_sec * 2)
            finally:
                if hb_task is not None:
                    hb_task.cancel()
    finally:
        bridge.close()


if __name__ == "__main__":
    asyncio.run(run_agent())