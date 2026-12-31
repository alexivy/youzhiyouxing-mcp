"""MCP 工具到 scripts/ 脚本的桥：支持同步与全异步子进程执行。

异步执行（run_script_json_async）避免阻塞 MCP stdio 事件循环与 ping 心跳，
并在请求被取消或超时时立即终止子进程，防止残留进程占锁。
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"


def _format_result(script: str, returncode: int, stdout: str, stderr: str) -> str:
    out = (stdout or "").strip()
    if returncode != 0:
        msg = out or (stderr or "").strip()[-500:]
        if "Cookie" in msg or "登录" in msg:
            return json.dumps({"error": "auth", "message": msg[:300]},
                              ensure_ascii=False)
        return json.dumps({"error": "script_failed",
                           "message": f"{script} 退出码 {returncode}: {msg[:300]}"},
                          ensure_ascii=False)
    return out


def run_script_json(script: str, args: list[str], timeout: int = 300,
                    source: str | None = None) -> str:
    path = SCRIPTS / script
    if not path.exists():
        return json.dumps(
            {"error": "unavailable",
             "message": f"脚本 {script} 不在 {SCRIPTS}（MCP 桥需要仓库 checkout）"},
            ensure_ascii=False)
    env = {**os.environ, "YZYX_OP_SOURCE": source} if source else None
    try:
        proc = subprocess.run(
            [sys.executable, str(path), *args],
            cwd=str(ROOT), capture_output=True, text=True, timeout=timeout,
            check=False, env=env)
    except subprocess.TimeoutExpired:
        return json.dumps({"error": "timeout",
                           "message": f"{script} 超过 {timeout}s 未完成"},
                          ensure_ascii=False)
    return _format_result(script, proc.returncode, proc.stdout, proc.stderr)


async def run_script_json_async(script: str, args: list[str], timeout: int = 300,
                                source: str | None = None) -> str:
    path = SCRIPTS / script
    if not path.exists():
        return json.dumps(
            {"error": "unavailable",
             "message": f"脚本 {script} 不在 {SCRIPTS}（MCP 桥需要仓库 checkout）"},
            ensure_ascii=False)
    env = {**os.environ, "YZYX_OP_SOURCE": source} if source else None
    proc = await asyncio.create_subprocess_exec(
        sys.executable, str(path), *args,
        cwd=str(ROOT),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
        return json.dumps({"error": "timeout",
                           "message": f"{script} 超过 {timeout}s 未完成"},
                          ensure_ascii=False)
    except asyncio.CancelledError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
        raise
    return _format_result(
        script,
        proc.returncode or 0,
        stdout_b.decode("utf-8", errors="replace"),
        stderr_b.decode("utf-8", errors="replace"),
    )
