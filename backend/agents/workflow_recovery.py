"""Read native receipts after a workbench interruption; never resume a model here."""

import json
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from backend.agents import drivers, native_history


def task_alive(task):
    if task["native_tree"]:
        return not drivers.tree_exited(json.loads(task["native_tree"]))
    return process_alive(json.loads(task["params"]).get("_native_pid"))


def process_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.GetExitCodeProcess.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return ctypes.get_last_error() != 87  # Access denied is not proof of exit.
        try:
            code = wintypes.DWORD()
            return not kernel.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def records(client, home, work, sid):
    if client == "claude":
        paths = [native_history.claude_file(home, work, sid)]
    elif client == "gpt":
        with closing(sqlite3.connect(native_history.codex_state(home).as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("SELECT cwd,rollout_path FROM threads WHERE id=?", (sid,)).fetchone()
        paths = [Path(row[1])] if row and native_history.same_path(row[0], work) else []
        if paths and os.name == "nt" and re.fullmatch(r"\\\\\?\\[A-Za-z]:", paths[0].drive):
            # The Codex index uses an extended DOS path while its home uses a normal drive path.
            paths = [Path(str(paths[0])[4:])]
    elif client == "gemini":
        paths = list(native_history.gemini_files(home, work, sid))
    else:
        return
    for path in paths:
        if not path:
            continue
        native_history.within(path, home)
        with path.open(encoding="utf-8-sig") as stream:
            if path.suffix == ".json":
                data = json.load(stream)
                if data.get("sessionId") == sid:
                    yield from data.get("messages", [])
            else:
                for line in stream:
                    try:
                        yield json.loads(line)
                    except ValueError:
                        continue  # A crash can leave a partial last line.


def evidence(mirror, call_ids, *, marker=None):
    """Correlate receipts to the dispatched user turn when a native session is reused."""
    completed, final, ended, failed, turn_id = {}, None, False, False, None
    matched = False
    for raw in records(mirror["client"], Path(mirror["home"]), Path(mirror["work"]), mirror["native"]):
        record = raw.get("payload", raw)
        if not isinstance(record, dict):
            continue
        kind = record.get("type")
        record_turn = record.get("turn_id", record.get("turnId"))
        message = record.get("message", record)
        if not isinstance(message, dict):
            message = record
        content = message.get("content", record.get("message", "") if kind == "user_message" else [])
        user_text = ""
        if message.get("role") == "user" or kind in ("user", "user_message"):
            if isinstance(content, str):
                user_text = content
            elif isinstance(content, list):
                user_text = "\n".join(str(b.get("text", "")) for b in content if isinstance(b, dict)
                                      and b.get("type") in (None, "text", "input_text"))
        new_turn = kind in ("task_started", "turn_started") or (raw.get("type") == "turn_context" and record_turn != turn_id)
        if new_turn or user_text:
            if record_turn or new_turn or ended or failed:
                turn_id = record_turn
            matched = bool(marker and marker in user_text)
            final, ended, failed = None, False, False
        same_turn = not record_turn or turn_id == record_turn
        if marker and not (matched and same_turn):
            continue
        if same_turn and (kind in ("turn_aborted", "turn_failed", "task_failed", "error")
                          or kind == "result" and (record.get("subtype") != "success" or record.get("is_error"))):
            final, ended, failed = None, False, True
        elif same_turn and not failed:
            if kind == "result" and record.get("subtype") == "success":
                final, ended = record.get("result"), True
            elif kind in ("task_complete", "turn_complete"):
                ended = True
        call_id = record.get("call_id")
        if kind == "patch_apply_end" and call_id in call_ids and type(record.get("success")) is bool:
            completed[call_id] = "completed" if record["success"] else "failed"
        if kind == "mcp_tool_call_end" and call_id in call_ids and isinstance(record.get("result"), dict):
            result = record["result"]
            if "Err" in result:
                completed[call_id] = "failed"
            elif isinstance(result.get("Ok"), dict):
                completed[call_id] = "failed" if result["Ok"].get("isError") is True else "completed"
        if kind == "function_call_output" and call_id in call_ids:
            output = record.get("output", "")
            try:
                parsed = json.loads(output) if isinstance(output, str) else output
            except ValueError:
                parsed = None
            if isinstance(parsed, dict) and type(parsed.get("exit_code")) is int:
                completed[record["call_id"]] = "completed" if parsed["exit_code"] == 0 else "failed"
            elif isinstance(output, str) and output.startswith("Success. Updated the following files:"):
                completed[record["call_id"]] = "completed"
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_result" and block.get("tool_use_id") in call_ids:
                completed[block["tool_use_id"]] = "failed" if block.get("is_error") else "completed"
            if same_turn and not failed and message.get("role") == "assistant" and block.get("type") in ("output_text", "text"):
                if ended:
                    final, ended = None, False
                text = block.get("text", "")
                if text.strip().rsplit("\n", 1)[-1].startswith("[[WORKFLOW_RESULT "):
                    final = text
        for tool in record.get("toolCalls") or []:
            if not isinstance(tool, dict) or tool.get("id") not in call_ids:
                continue
            status = drivers.workflow_tool_status(tool.get("status"))
            if status == "completed" and isinstance(tool.get("result"), list):
                for part in tool["result"]:
                    frame = part.get("functionResponse") if isinstance(part, dict) else None
                    if not isinstance(frame, dict) or frame.get("id", tool["id"]) != tool["id"]:
                        continue
                    response = frame.get("response")
                    if isinstance(response, dict) and (response.get("error") or response.get("isError") is True or
                            not drivers.read_succeeded(status, response.get("exitCode", response.get("exit_code")))):
                        status = "failed"
                        break
            if status in ("failed", "denied", "completed"):
                completed[tool["id"]] = status
    return completed, final if ended and (not marker or matched) else None
