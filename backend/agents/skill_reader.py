"""Per-dispatch, read-only Skill folder tool for local runners (stdio MCP)."""

import base64
import json
import ntpath
import os
import re
import stat
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath


SERVER = "workbenchskills"
TOOL = "browse_skill"
REQUEST = re.compile(r"\[\[READ_SKILL (\d{1,18}) ([^\r\n]+)\]\]")
PAGE_BYTES = 24 * 1024
PAGE_ENTRIES = 100
SCHEMA = {"type": "object", "properties": {
    "path": {"type": "string", "description": "Absolute assigned Skill directory or a path inside it."},
    "offset": {"type": "integer", "minimum": 0, "description": "Pass next_offset from the preceding result."}},
    "required": ["path"], "additionalProperties": False}


@contextmanager
def grant(roots):
    with tempfile.TemporaryDirectory(prefix="room-skill-") as directory:
        lease = Path(directory) / "folders.json"
        lease.write_text(json.dumps(roots), encoding="utf8")
        yield {"command": sys.executable, "args": ["-I", "-X", "utf8", str(Path(__file__).resolve()), str(lease)]}


def browse(roots, args):
    value = args.get("path")
    offset = args.get("offset", 0)
    if set(args) - {"path", "offset"} or not isinstance(value, str) or type(offset) is not int or offset < 0:
        raise ValueError("需要绝对路径和非负整数偏移量")
    path = Path(value)
    if (not path.is_absolute() or value.startswith(("\\\\", "//")) or ".." in path.parts
            or any(":" in p or p.endswith((".", " ")) or
                   (ntpath.isreserved(p) if hasattr(ntpath, "isreserved") else PureWindowsPath(p).is_reserved())
                   for p in path.parts[1:])):
        raise ValueError("需要已分发目录内的普通路径")
    if not any(path.is_relative_to(root) for root in roots) or path.resolve(strict=True) != path:
        raise ValueError("路径不在本轮获准的 Skill 文件夹内")
    mode = path.stat()
    if stat.S_ISDIR(mode.st_mode):
        entries = sorted(p.name for p in path.iterdir() if not p.is_symlink() and not p.is_junction())
        if path.resolve(strict=True) != path or not os.path.samestat(mode, path.stat()):
            raise ValueError("Skill 目录已改变，请重新读取")
        end = offset + PAGE_ENTRIES
        return {"entries": entries[offset:end], "next_offset": end if end < len(entries) else None}
    if not stat.S_ISREG(mode.st_mode) or mode.st_nlink > 1:
        raise ValueError("仅可读取普通文件")
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if opened.st_nlink > 1 or not os.path.samestat(mode, opened) or path.resolve(strict=True) != path:
            raise ValueError("Skill 文件已改变，请重新读取")
        stream.seek(offset)
        data = stream.read(PAGE_BYTES + 1)
    more = len(data) > PAGE_BYTES
    data = data[:PAGE_BYTES]
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        if more and exc.reason == "unexpected end of data":
            data = data[:exc.start]
            text = data.decode("utf-8")
        else:
            return {"base64": base64.b64encode(data).decode("ascii"),
                    "next_offset": offset + len(data) if more else None}
    return {"text": text, "next_offset": offset + len(data) if more else None}


def receipt(roots, request):
    try:
        data = browse(roots, {"path": request[2], "offset": int(request[1])})
    except (OSError, ValueError, OverflowError, RuntimeError) as exc:
        data = {"error": str(exc)}
    return json.dumps(data, ensure_ascii=False)


def serve(server, tools, call, *, object_pairs_hook=None):
    """Run a dispatch-local MCP server over the native client's stdio pipes."""
    for line in sys.stdin:
        try:
            msg = json.loads(line, object_pairs_hook=object_pairs_hook)
        except ValueError as exc:
            print(json.dumps(dict(jsonrpc="2.0", id=None, error=dict(code=-32700, message=str(exc)))), flush=True)
            continue
        if "id" not in msg:
            continue
        reply = {"jsonrpc": "2.0", "id": msg["id"]}
        method, params = msg.get("method"), msg.get("params") or {}
        if method == "initialize":
            reply["result"] = {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                               "serverInfo": {"name": server, "version": "1"}}
        elif method == "ping":
            reply["result"] = {}
        elif method == "tools/list":
            reply["result"] = {"tools": tools}
        elif method == "tools/call" and any(t["name"] == params.get("name") for t in tools):
            try:
                data = json.dumps(call(params["name"], params.get("arguments", {})), ensure_ascii=False)
                failed = False
            except (OSError, ValueError, TypeError, AttributeError, OverflowError, RuntimeError) as exc:
                data, failed = str(exc), True
            reply["result"] = {"content": [{"type": "text", "text": data}], "isError": failed}
        else:
            reply["error"] = {"code": -32601, "message": "Unsupported method or tool"}
        print(json.dumps(reply, ensure_ascii=True), flush=True)


if __name__ == "__main__":
    lease = Path(sys.argv[1])

    def read(name, args):
        return browse([Path(p) for p in json.loads(lease.read_text("utf8"))], args)

    serve(SERVER, [dict(name=TOOL, inputSchema=SCHEMA, annotations=dict(readOnlyHint=True, openWorldHint=False),
                        description="List an assigned Skill folder or read a file in it. Follow next_offset for more.")], read)
