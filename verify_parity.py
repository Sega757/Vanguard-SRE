#!/usr/bin/env python3
"""Cross-language HMAC-SHA256 & Canonical JSON parity test (TS <-> Python)."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent
EXEC_DIR = ROOT / "execution-plane"
CTRL_DIR = ROOT / "control-plane"

# Позволяет проверить крипто-паритет даже до `pip install websockets`
if "websockets" not in sys.modules:
    try:
        import websockets  # noqa: F401
    except ImportError:
        sys.modules["websockets"] = types.ModuleType("websockets")

sys.path.insert(0, str(EXEC_DIR))
from vanguard_bridge_agent import canonical_json, sign_envelope, verify_envelope  # noqa: E402

SECRET_STR = "vanguard-parity-test-secret-32-bytes-0001"
SECRET_BYTES = SECRET_STR.encode("utf-8")


def run_ts(script: str, stdin_obj: dict | None = None) -> dict:
    node = shutil.which("node")
    if not node:
        raise RuntimeError("node не найден в PATH. Нужен Node.js 22+.")
    tsx_cli = CTRL_DIR / "node_modules" / "tsx" / "dist" / "cli.mjs"
    if not tsx_cli.exists():
        raise RuntimeError("Сначала выполни: cd control-plane; npm install")

    proc = subprocess.run(
        [node, str(tsx_cli), "-e", script],
        cwd=str(CTRL_DIR),
        input=json.dumps(stdin_obj, ensure_ascii=False) if stdin_obj is not None else None,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"TS runner failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}")
    return json.loads(proc.stdout.strip())


def main() -> None:
    test_payload = {
        "type": "DAG_NODE",
        "sessionId": "session_parity_1",
        "meta": {"z": 1, "a": "Кириллица и пробелы", "empty": None, "ok": True},
        "numbers": [0, 42.0, 3.14159, -7],
    }

    # 1. Побайтовый паритет Canonical JSON (включая 42.0 и undefined в TS)
    py_canon = canonical_json(test_payload)
    ts_res = run_ts(
        "import fs from 'node:fs';"
        "import { canonicalJson, signBridgeEnvelope, verifyBridgeEnvelope } from './server/protocolSchema.ts';"
        "const input = JSON.parse(fs.readFileSync(0, 'utf8'));"
        "const withUndef = { ...input.payload, ghostField: undefined };"
        "const tsCanon = canonicalJson(withUndef);"
        "const tsEnv = signBridgeEnvelope(withUndef, input.secret);"
        "const failClosedEmpty = verifyBridgeEnvelope(tsEnv, '');"
        "console.log(JSON.stringify({ tsCanon, tsEnv, failClosedEmpty }));",
        {"payload": test_payload, "secret": SECRET_STR},
    )
    assert py_canon == ts_res["tsCanon"], f"Canonical mismatch!\nPY: {py_canon}\nTS: {ts_res['tsCanon']}"
    print("[OK] 1. Canonical JSON byte-for-byte parity (float 42.0, UTF-8, TS undefined strip)")

    # 2. TS -> Python HMAC + защита от replay
    seen: dict[str, float] = {}
    verified_py = verify_envelope(ts_res["tsEnv"], seen, secret=SECRET_BYTES)
    assert verified_py["sessionId"] == "session_parity_1"
    try:
        verify_envelope(ts_res["tsEnv"], seen, secret=SECRET_BYTES)
        raise AssertionError("Python пропустил повторный nonce!")
    except ValueError as exc:
        assert "Replay" in str(exc)
    print("[OK] 2. TS -> Python HMAC-SHA256 verification & replay rejection")

    # 3. Python -> TS HMAC + защита от replay
    py_env = sign_envelope(test_payload, secret=SECRET_BYTES)
    ts_verify = run_ts(
        "import fs from 'node:fs';"
        "import { verifyBridgeEnvelope } from './server/protocolSchema.ts';"
        "const input = JSON.parse(fs.readFileSync(0, 'utf8'));"
        "const first = verifyBridgeEnvelope(input.env, input.secret);"
        "const replay = verifyBridgeEnvelope(input.env, input.secret);"
        "console.log(JSON.stringify({ first, replay }));",
        {"env": py_env, "secret": SECRET_STR},
    )
    assert ts_verify["first"]["ok"] is True, f"TS отклонил пакет из Python: {ts_verify['first']}"
    assert ts_verify["replay"]["ok"] is False, "TS пропустил повторный nonce!"
    print("[OK] 3. Python -> TS HMAC-SHA256 verification & replay rejection")

    # 4. Проверка fail-closed с обеих сторон
    assert ts_res["failClosedEmpty"]["ok"] is False, "TS принял пустой секрет!"
    try:
        verify_envelope(py_env, {}, secret=b"")
        raise AssertionError("Python принял пустой секрет!")
    except ValueError as exc:
        assert "fail-closed" in str(exc)
    print("[OK] 4. Fail-closed policy enforced on both TS and Python")

    print("\nALL BRIDGE v2.1 PARITY CHECKS PASSED.")


if __name__ == "__main__":
    main()