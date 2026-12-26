import http.server
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import threading
import uuid

# Protocol smoke test. The two CLI processes receive fixed replies from
# loopback. Random public markers make delivery observable in the next request.


class LocalModel(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path.split("?")[0] not in ("/v1/responses", "/v1/messages"):
            self.send_error(404)
            return
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        claude = self.path.startswith("/v1/messages")
        items = body.get("messages" if claude else "input", [])
        visible = json.dumps(
            [
                item
                for item in items
                if isinstance(item, dict) and item.get("role") in ("user", "assistant")
            ]
        )
        a, b = self.server.markers
        present = (a in visible, b in visible)
        self.server.seen.append(("Claude" if claude else "Codex", present))
        print(self.server.seen[-1], flush=True)
        if claude:
            events = self.claude_events(body["model"], b)
        else:
            text = "acknowledged" if any(present) else a
            events = self.codex_events(body["model"], text)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for n, (name, fields) in enumerate(events):
            event = dict(type=name, **fields)
            if not claude:
                event["sequence_number"] = n
            self.wfile.write(f"event: {name}\ndata: {json.dumps(event)}\n\n".encode())
        self.wfile.flush()

    @staticmethod
    def claude_events(model, text):
        message = dict(
            id="msg_" + uuid.uuid4().hex,
            type="message",
            role="assistant",
            model=model,
            content=[],
            stop_reason=None,
            stop_sequence=None,
            usage={"input_tokens": 16, "output_tokens": 1},
        )
        return [
            ("message_start", {"message": message}),
            (
                "content_block_start",
                {"index": 0, "content_block": {"type": "text", "text": ""}},
            ),
            (
                "content_block_delta",
                {"index": 0, "delta": {"type": "text_delta", "text": text}},
            ),
            ("content_block_stop", {"index": 0}),
            (
                "message_delta",
                {
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": {"output_tokens": 1},
                },
            ),
            ("message_stop", {}),
        ]

    @staticmethod
    def codex_events(model, text):
        item = dict(
            id="msg_" + uuid.uuid4().hex,
            type="message",
            status="completed",
            role="assistant",
            content=[{"type": "output_text", "text": text, "annotations": []}],
        )
        response = dict(
            id="resp_" + uuid.uuid4().hex,
            object="response",
            created_at=1,
            status="completed",
            model=model,
            output=[item],
            usage={"input_tokens": 16, "output_tokens": 1, "total_tokens": 17},
        )
        return [
            (
                "response.created",
                {"response": dict(response, status="in_progress", output=[])},
            ),
            (
                "response.output_item.added",
                {
                    "output_index": 0,
                    "item": dict(item, content=[], status="in_progress"),
                },
            ),
            (
                "response.output_text.delta",
                {
                    "output_index": 0,
                    "content_index": 0,
                    "item_id": item["id"],
                    "delta": text,
                },
            ),
            ("response.output_item.done", {"output_index": 0, "item": item}),
            ("response.completed", {"response": response}),
        ]


def launch(args, env, work):
    result = subprocess.run(
        args,
        env=env,
        cwd=work,
        capture_output=True,
        encoding="utf8",
        errors="replace",
        timeout=45,
    )
    if result.returncode:
        raise RuntimeError(
            f"CLI exit {result.returncode}\n{result.stdout[-1000:]}\n{result.stderr[-1500:]}"
        )
    return [
        json.loads(line)
        for line in result.stdout.splitlines()
        if line.lstrip().startswith("{")
    ]


def codex_turn(binary, env, work, prompt, session=None):
    args = [binary, "exec"]
    if session:
        args.append("resume")
    args += ["--json", "--skip-git-repo-check"]
    args += [session] if session else ["--sandbox", "read-only"]
    events = launch(args + [prompt], env, work)
    thread = next(
        event["thread_id"] for event in events if event["type"] == "thread.started"
    )
    text = next(
        event["item"]["text"]
        for event in events
        if event["type"] == "item.completed"
        and event["item"]["type"] == "agent_message"
    )
    return thread, text


def claude_turn(binary, env, work, prompt, session=None):
    args = [
        binary,
        "--bare",
        "--print",
        "--output-format",
        "json",
        "--model",
        "claude-sonnet-4-6",
        "--tools",
        "",
        "--strict-mcp-config",
        "--setting-sources",
        "",
    ]
    if session:
        args += ["--resume", session]
    result = launch(args + [prompt], env, work)[-1]
    if result.get("is_error"):
        raise RuntimeError(result.get("result", "Claude CLI error"))
    return result["session_id"], result["result"]


def isolated_environment(root, endpoint):
    keep = {
        "PATH",
        "SYSTEMROOT",
        "COMSPEC",
        "WINDIR",
        "TEMP",
        "TMP",
        "PATHEXT",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "LOCALAPPDATA",
        "APPDATA",
        "USERPROFILE",
        "SYSTEMDRIVE",
        "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE",
    }
    env = {k: v for k, v in os.environ.items() if k.upper() in keep}
    for name in ["codex", "claude"]:
        (root / name).mkdir()
    env.update(
        HOME=str(root),
        CODEX_HOME=str(root / "codex"),
        CLAUDE_CONFIG_DIR=str(root / "claude"),
        ANTHROPIC_BASE_URL=endpoint,
        ANTHROPIC_API_KEY="local-fixture",
        CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
        DISABLE_TELEMETRY="1",
        OTEL_SDK_DISABLED="true",
        HTTP_PROXY="http://127.0.0.1:1",
        HTTPS_PROXY="http://127.0.0.1:1",
        NO_PROXY="127.0.0.1,localhost",
    )
    (root / "codex/config.toml").write_text(
        'model="fixture"\nmodel_provider="fixture"\n[model_providers.fixture]\nname="fixture"\n'
        f'base_url="{endpoint}/v1"\nwire_api="responses"\nrequest_max_retries=0\nstream_max_retries=0\n',
        encoding="utf8",
    )
    return env


def main():
    codex = os.getenv("WORKBENCH_TEST_CODEX") or shutil.which("codex.exe" if os.name == "nt" else "codex")
    if not codex and os.name == "nt":
        module_dir = pathlib.Path(os.environ["APPDATA"]) / "npm/node_modules/@openai/codex/node_modules"
        codex = next(module_dir.rglob("codex.exe"), None)
    claude = os.getenv("WORKBENCH_TEST_CLAUDE") or shutil.which("claude.exe" if os.name == "nt" else "claude")
    if not codex or not claude:
        raise SystemExit(
            "Requires Codex and Claude Code. Set WORKBENCH_TEST_CODEX and WORKBENCH_TEST_CLAUDE if needed."
        )
    root = pathlib.Path(tempfile.mkdtemp(prefix="room-wire-run-"))
    work = root / "work"
    work.mkdir()
    print("Temporary CLI sessions:", root, flush=True)
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), LocalModel) as server:
        a = "schema-" + uuid.uuid4().hex[:8]
        b = "review-" + uuid.uuid4().hex[:8]
        server.markers = a, b
        server.seen = []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        env = isolated_environment(root, "http://127.0.0.1:" + str(server.server_port))
        try:
            codex_id, contract = codex_turn(
                codex, env, work, "Publish a schema marker for the room."
            )
            assert contract == a and server.seen[-1] == ("Codex", (False, False))
            claude_id, review = claude_turn(
                claude,
                env,
                work,
                "[Room public post by Codex] "
                + contract
                + "\n[User to Claude] Review this marker.",
            )
            assert (
                review == b
                and codex_id != claude_id
                and server.seen[-1] == ("Claude", (True, False))
            )
            resumed, ack = codex_turn(
                codex,
                env,
                work,
                "[Room public post by Claude] "
                + review
                + "\n[User to Codex] Acknowledge the review.",
                codex_id,
            )
            assert (
                resumed == codex_id
                and ack == "acknowledged"
                and server.seen[-1] == ("Codex", (True, True))
            )
            resumed, _ = claude_turn(
                claude,
                env,
                work,
                "[User to Claude] Recall your previous review.",
                claude_id,
            )
            assert resumed == claude_id and server.seen[-1][1][1]
            print(
                "First marker visible on Claude resume without explicit reference:",
                server.seen[-1][1][0],
            )
            resumed, _ = claude_turn(
                claude,
                env,
                work,
                "[User to Claude] Recheck the referenced contract.\n[Referenced public post by Codex] "
                + contract,
                claude_id,
            )
            assert resumed == claude_id and server.seen[-1] == ("Claude", (True, True))
            print(
                "PASS: 5 turns, both native session IDs stable, markers verified in outbound model requests."
            )
        finally:
            server.shutdown()


if __name__ == "__main__":
    main()
