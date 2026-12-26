"""Exercise the installed CLIs over loopback, including a real Claude Read tool call."""

import http.server
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.request import Request, urlopen
from unittest.mock import patch

from backend import room_app
from backend.agents import antigravity, drivers, native_history, runner_catalog, session_storage
from backend.paths import SESSION_DIR
from backend.projects import library, project_sync
from tests.verify_room import LocalModel, isolated_environment


class Fixture(LocalModel):
    def do_GET(self):
        if self.path.partition("?")[0] != "/v1beta/models" or self.headers.get("x-goog-api-key") != self.server.gemini_key:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"models": [
            {"name": "models/gemini-fixture-discovered", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/embedding-fixture", "supportedGenerationMethods": ["embedContent"]},
        ]}).encode())

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        markers = {m for m in self.server.markers if m in json.dumps(body)}
        if self.path.startswith("/borrow/"):
            authenticated = (
                self.headers.get("Authorization") == "Bearer fixture-borrow"
                or self.headers.get("x-api-key") == "fixture-borrow"
            )
            self.server.borrowed_receipts.append((self.path, body.get("model"), authenticated))
        if "/models/" in self.path:
            if self.headers.get("x-goog-api-key") != self.server.gemini_key:
                self.send_error(403, "Unexpected fixture key")
                return
            model = self.path.split("/models/")[1].split(":")[0]
            thinking = body.get("generationConfig", {}).get("thinkingConfig", {})
            effort = thinking.get("thinkingBudget", thinking.get("thinkingLevel"))
        elif "/messages" in self.path:
            model, effort = body["model"], body.get("output_config", {}).get("effort")
        else:
            model, effort = body["model"], body.get("reasoning", {}).get("effort")
        self.server.requests.append((markers, model, effort))
        scripted = None
        # Gemini also sends the input to non-streaming routing helpers.
        if getattr(self.server, "receipt_replies", None) and ("/models/" not in self.path or "streamGenerateContent" in self.path):
            messages = body.get("contents") or body.get("messages") or body.get("input") or []
            if messages:
                current = json.dumps(messages[-1], ensure_ascii=False)
                if self.server.receipt_marker in current or r"\n本次工具回执\n" in current:
                    self.server.receipt_inputs.append(current)
                    scripted = self.server.receipt_replies.pop(0)
        if "/models/" in self.path:
            data = {
                "candidates": [
                    {
                        "index": 0,
                        "content": {
                            "role": "model",
                            "parts": [{"text": scripted or "Gemini public reply"}],
                        },
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 12,
                    "candidatesTokenCount": 4,
                    "totalTokenCount": 16,
                },
            }
            streaming = "streamGenerateContent" in self.path
            self.send_response(200)
            self.send_header(
                "Content-Type", "text/event-stream" if streaming else "application/json"
            )
            self.end_headers()
            payload = json.dumps(data)
            self.wfile.write(
                (f"data: {payload}\n\n" if streaming else payload).encode()
            )
            return

        if "/messages" in self.path:
            if scripted:
                events = self.claude_events(model, scripted)
            elif self.server.reviewing:
                for message in body.get("messages", []):
                    for block in message.get("content", []):
                        if isinstance(block, dict) and block.get("type") == "tool_result" and not block.get("is_error"):
                            self.server.review_results[block["tool_use_id"]] = json.dumps(block.get("content"))
                if self.server.review_requests:
                    name, arguments = self.server.review_requests.pop(0)
                    tools = {tool.get("name") for tool in body.get("tools", [])}
                    # Some CLI builds expose file search only through Bash. Still require
                    # separate results proving file discovery, content search and Read.
                    search = {"Glob": "ls *.txt", "Grep": "grep -n . backend.txt"}
                    if name in search and name not in tools and "Bash" in tools:
                        events = self.tool_events(model, "Bash", {"command": search[name]}, request=name)
                    else:
                        events = self.tool_events(model, name, arguments)
                else:
                    events = self.claude_events(body["model"], "Review finished")
            elif not self.server.write_requested:
                self.server.write_requested = True
                events = self.tool_events(
                    body["model"],
                    "Write",
                    {
                        "file_path": str(
                            self.server.source_path.with_name("index.html")
                        ),
                        "content": "<main>frontend-fixture</main>",
                    },
                )
            else:
                events = self.claude_events(body["model"], "Frontend reply")
        elif scripted:
            events = self.codex_events(model, scripted)
        else:
            events = self.codex_events(body["model"], "Backend reply")
            if not self.server.patch_requested:
                self.server.patch_requested = True
                item = {
                    "type": "custom_tool_call",
                    "id": "ctc_fixture",
                    "call_id": "call_fixture",
                    "name": "apply_patch",
                    "status": "completed",
                    "input": f"*** Begin Patch\n*** Add File: backend.txt\n+{self.server.secret}\n*** End Patch",
                }
                events[1][1]["item"] = dict(item, input="", status="in_progress")
                events.pop(2)
                events[2][1]["item"] = item
                events[3][1]["response"]["output"] = [item]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for index, (name, parts) in enumerate(events):
            payload = dict(type=name, **parts)
            if not "/messages" in self.path:
                payload["sequence_number"] = index
            self.wfile.write(f"event: {name}\ndata: {json.dumps(payload)}\n\n".encode())

    @classmethod
    def tool_events(cls, model, name, arguments, *, request=None):
        events = cls.claude_events(model, "")
        events[1] = (
            "content_block_start",
            {
                "index": 0,
                "content_block": {
                    "type": "tool_use",
                    "id": "toolu_" + (request or name),
                    "name": name,
                    "input": {},
                },
            },
        )
        events[2] = (
            "content_block_delta",
            {
                "index": 0,
                "delta": {
                    "type": "input_json_delta",
                    "partial_json": json.dumps(arguments),
                },
            },
        )
        events[4][1]["delta"]["stop_reason"] = "tool_use"
        return events


@contextmanager
def code_workspace():
    # A Windows restricted-token CLI needs the normal inherited directory ACL.
    # tempfile.mkdtemp creates a directory restricted to the current principal.
    folder = Path(tempfile.gettempdir()).resolve() / ("debate-code-" + uuid.uuid4().hex)
    folder.mkdir()
    try:
        yield folder
    finally:
        if (folder / ".agent").exists():
            shutil.rmtree(project_sync.local_file(folder, ".agent"))
        if (folder / ".gemini").exists():
            (folder / ".gemini/settings.json").unlink(missing_ok=True)
            (folder / ".gemini").rmdir()
        for name in ("backend.txt", "index.html", "AGENTS.md", "CLAUDE.md"):
            (folder / name).unlink(missing_ok=True)
        folder.rmdir()


def verify_http_config(root, work, fixture):
    def runner(actor, role, prompt, session, cwd, callback, cancel, **options):
        if actor == "claude" or actor == "gpt" and role == "direct":
            return drivers.run_agent(actor, role, prompt, session, cwd, callback, cancel, **options)
        return (
            "提案\n[[PLAN_READY]]" if role == "intake" else "定稿\n[[SCOPE:BACKEND]]\n[[CONSENSUS]]"
        ), "gemini-test"

    before_probe = len(fixture.requests)
    service = room_app.RoomService(root / "db", runner=runner, native_store=False)
    with room_app.make_server(service, port=0) as httpd:

        def api(path, data=None, method=None):
            req = Request(
                f"http://127.0.0.1:{httpd.server_port}/api/" + path,
                data=json.dumps(data).encode() if data is not None else None,
                method=method,
                headers={"Content-Type": "application/json"},
            )
            with urlopen(req, timeout=30) as r:
                return json.load(r)

        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory(dir=work) as directory:
                project = api("projects", {"name": "验收", "path": str(Path(directory).resolve())})
                # This fixture exercises the classic Gemini-to-Claude handoff and its markers.
                rid = api(f"projects/{project['id']}/chats", {"title": "配置验收", "participants": []})["id"]
                assert len(fixture.requests) == before_probe, "Project setup sent a model request"
                assert [m["id"] for m in api("agents/gemini/models")["models"]] == ["gemini-fixture-discovered"]
                choices = api("agents/claude/models")["models"]
                for message, family, effort in (
                    ("只讨论。订单接口", "sonnet", "low"),
                    ("开始答辩", "opus", "high"),
                ):
                    model = next(m["id"] for m in choices if m["id"].split("[")[0] == family and effort in m["efforts"])
                    marker = uuid.uuid4().hex
                    fixture.markers.append(marker)
                    api(
                        "agents/claude",
                        {"model": model, "effort": effort, "role_prompt": marker},
                        "PATCH",
                    )
                    api(f"chats/{rid}/messages", {"text": message, "client_request_id": marker})
                    deadline = time.monotonic() + 90
                    while time.monotonic() < deadline:
                        snap = api(f"chats/{rid}")
                        if snap["runs"] and all(r["status"] == "completed" for r in snap["runs"]):
                            break
                        if any(r["error"] for r in snap["runs"]):
                            raise AssertionError(snap["runs"][-1])
                        time.sleep(0.1)
                    else:
                        raise TimeoutError("The HTTP chat did not finish its discussion")
                    turn = next(r for r in reversed(snap["runs"]) if r["actor"] == "claude")
                    saved = api(f"runs/{turn['id']}")
                    wire = [(m, e) for markers, m, e in fixture.requests if marker in markers]
                    assert saved["model_requested"] == model and saved["effort_used"] == effort, saved
                    assert family in saved["model_used"] and (saved["model_used"], effort) in wire, (saved, wire)
                    assert saved["model_source"] == "cli_event", saved
                fixture.borrowed_receipts = []
                with patch.dict(os.environ, {"ROOM_TEST_PROVIDER_KEY": "fixture-borrow"}):
                    for cli, protocol, model in (
                        ("gpt", "openai_compatible", "gpt-6.2-sol"),
                        ("claude", "anthropic", "claude-sonnet-4-6"),
                    ):
                        p = api(
                            "providers",
                            dict(
                                name=cli,
                                protocol=protocol,
                                base_url=f"http://127.0.0.1:{fixture.server_port}/borrow",
                                secret_ref="env:ROOM_TEST_PROVIDER_KEY",
                            ),
                        )
                        a = api(
                            "agents",
                            dict(
                                name="borrow-" + cli,
                                source_kind="api",
                                provider_id=p["id"],
                                borrow_runner=cli,
                                model=model,
                            ),
                        )
                        pid = "borrow-" + cli
                        api(f"chats/{rid}/participants", dict(id=pid, agent_id=a["id"], in_discussion=False))
                        api(
                            f"chats/{rid}/participants/{pid}/command",
                            dict(text="Check configured model transport", client_request_id=uuid.uuid4().hex),
                        )
                        deadline = time.monotonic() + 70
                        while time.monotonic() < deadline:
                            turn = next(r for r in reversed(api(f"chats/{rid}")["runs"]) if r["actor"] == pid)
                            if turn["status"] == "completed":
                                break
                            if turn["error"]:
                                raise AssertionError(turn["error"])
                            time.sleep(0.1)
                        else:
                            raise TimeoutError("Borrowed CLI did not finish")
                        assert any(m == model and ok for _, m, ok in fixture.borrowed_receipts), (
                            cli,
                            fixture.borrowed_receipts,
                        )
                    api(f"chats/{rid}/participants", dict(id="wire-gemini", agent_id="gemini", in_discussion=False))
                    service.runner = drivers.run_agent
                    try:
                        for seat in ("borrow-gpt", "borrow-claude", "wire-gemini"):
                            verify_receipt_process(api, rid, seat, fixture)
                    finally:
                        service.runner = runner
                print(
                    "PASS: both native CLI runners reached their per-agent gateway with the selected model and credential."
                )
            print(
                "PASS: two HTTP configuration changes; Claude wire model and effort match their SQLite node runs."
            )
        finally:
            httpd.shutdown()
            service.close()


def verify_receipt_process(api, rid, seat, fixture):
    events = api(f"chats/{rid}")["events"]
    original = next(e for e in events if e["kind"] == "user")
    fixture.receipt_replies = ["[[LIST_MESSAGES 1]]", f"[[READ_MESSAGE {original['id']} 1]]", "Receipts received"]
    fixture.receipt_inputs = []
    fixture.receipt_marker = uuid.uuid4().hex
    processes = []
    start_process = drivers._start_cli

    def record(*args):
        proc = start_process(*args)
        processes.append(proc)
        return proc

    with patch.object(drivers, "_start_cli", side_effect=record):
        sent = api(f"chats/{rid}/participants/{seat}/command",
                   dict(text="Verify workbench receipts " + fixture.receipt_marker, client_request_id=uuid.uuid4().hex,
                        overrides={"permissions": "discuss_only"}))
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            runs = api(f"chats/{rid}")["runs"]
            turn = next((r for r in runs if r["source_id"] == sent["seq"]), None)
            if turn and turn["status"] == "completed":
                break
            if turn and turn["error"]:
                raise AssertionError(turn["error"])
            time.sleep(0.1)
        else:
            raise TimeoutError(f"{seat} receipt loop did not finish")
    prompts = fixture.receipt_inputs
    assert len(prompts) == 3 and "本次工具回执" in prompts[1] and original["text"] in prompts[2], (seat, len(prompts))
    assert len(processes) == 1, f"3 model turns launched {len(processes)} {seat} processes"
    assert processes[0].poll() is not None, f"Completed run retained its {seat} process"
    print(f"PASS: {seat} delivered list and message receipts without file permissions in 3 model turns and 1 CLI process, then exited.")


def verify_antigravity_stream(root, work, fixture):
    if not antigravity.launcher():
        print("SKIP: Antigravity CLI is not installed.")
        return
    endpoint = f"http://127.0.0.1:{fixture.server_port}"
    model = f"gemini-api://{endpoint}/models/gemini-2.5-pro"
    home = root / "agy-home"
    config = home / ".gemini/antigravity-cli/settings.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"modelProvider": "gemini", "customModels": [{"modelName": model, "label": "fixture"}]}),
                      encoding="utf8")
    start_cli = drivers._start_cli
    processes = []

    def loopback(argv, cwd, env):
        # Redirect only this test process to the local model after verifying the real account command.
        pos = argv.index("--settings") + 1
        settings = json.loads(argv[pos])
        assert settings["modelProvider"] == "" and settings["useG1Credits"] is False and "GEMINI_API_KEY" not in env
        argv[pos] = json.dumps(dict(settings, modelProvider="gemini"))
        env = dict(env, GEMINI_API_KEY=fixture.gemini_key, GOOGLE_GEMINI_BASE_URL=endpoint)
        proc = start_cli(argv, cwd, env)
        processes.append(proc)
        return proc

    markers = [uuid.uuid4().hex for _ in range(4)]
    fixture.markers.extend(markers)
    options = {"connection_mode": "account", "model": model}
    cancel = threading.Event()
    guard = threading.Timer(60, cancel.set)
    guard.start()
    session = None
    try:
        with patch.dict(os.environ, {k: str(home) for k in ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA",
                                                            "XDG_CONFIG_HOME", "XDG_DATA_HOME")}), \
             patch.object(antigravity, "_probe", side_effect=AssertionError("Unexpected interactive registration")), \
             patch.object(drivers, "_start_cli", side_effect=loopback):
            source = dict(agent_id="gemini", runner="gemini", kind="cli", connection="account", route="test")
            job = dict(source=source, room_id="room", chat_id=7, visibility="public")
            session_storage.prepare(SimpleNamespace(workspace=lambda _: work), job, None, options)
            profile = Path(source["_session_home"])
            assert profile.is_relative_to(home) and (profile / "settings.json").samefile(config)
            history = (profile / "conversations").resolve(strict=True)
            assert history.is_relative_to(work / SESSION_DIR / "antigravity")
            with drivers.dispatch_runner(drivers.run_agent, "gemini") as send:
                for marker in markers:
                    start = len(fixture.requests)
                    text, sid = send("gemini", "worktree", marker, session, work, lambda *_: None, cancel, settings=options)
                    assert text == "Gemini public reply" and sid and (session is None or sid == session)
                    assert any(marker in seen for seen, _, _ in fixture.requests[start:])
                    session = sid
            assert len(processes) == 1 and processes[0].poll() is not None
            assert (history / (session + ".db")).is_file()
            assert not (config.parent / "conversations" / (session + ".db")).exists()
            marker = uuid.uuid4().hex
            fixture.markers.append(marker)
            with drivers.dispatch_runner(drivers.run_agent, "gemini") as send:
                text, sid = send("gemini", "worktree", marker, session, work, lambda *_: None, cancel, settings=options)
                assert (text, sid) == ("Gemini public reply", session)
                assert any({marker, markers[0]} <= seen for seen, _, _ in fixture.requests)
    finally:
        guard.cancel()
    assert len(processes) == 2 and processes[-1].poll() is not None
    print("PASS: Antigravity delivered 4 turns in one process; a new process resumed its original conversation over loopback.")


def main():
    missing = [a for a, value in drivers.availability().items() if not value["available"]]
    if missing:
        raise SystemExit("Install the required CLIs: " + ", ".join(missing))
    with tempfile.TemporaryDirectory(
        prefix="debate-wires-"
    ) as temp, code_workspace() as work:
        root = Path(temp).resolve()
        with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server, closing(sqlite3.connect(":memory:")) as db:
            db.executescript(library.SCHEMA)
            service = SimpleNamespace(root=root, workspace=lambda _: work, condition=threading.Lock(), db=db)
            sessions = library.Library(service, native_history.NativeStore())
            homes = {}
            server.reviewing = True
            server.write_requested = False
            server.patch_requested = False
            server.source_path = work / "backend.txt"
            server.review_requests = [
                ("Glob", {"pattern": "*.txt", "path": str(work)}),
                ("Grep", {"pattern": ".+", "glob": "backend.txt", "path": str(work), "output_mode": "content"}),
                ("Read", {"file_path": str(server.source_path)}),
            ]
            server.review_results = {}
            server.secret = uuid.uuid4().hex
            endpoint = f"http://127.0.0.1:{server.server_port}"
            env = isolated_environment(root, endpoint)
            config = root / "codex/config.toml"
            config.write_text(
                config.read_text("utf8").replace('model="fixture"', 'model="gpt-6.2-sol"')
                + '\n[windows]\nsandbox="unelevated"\n',
                encoding="utf8",
            )
            # GEMINI_CLI_HOME points at a temporary home, with settings under .gemini.
            home = root / "home"
            directory = home / ".gemini"
            directory.mkdir(parents=True)
            (directory / "settings.json").write_text(
                json.dumps(
                    {
                        "security": {"auth": {"selectedType": "gemini-api-key"}},
                        "privacy": {"usageStatisticsEnabled": False},
                    }
                ),
                encoding="utf8",
            )
            env.update(
                GEMINI_CLI_TRUSTED_FOLDERS_PATH=str(root / "trusted-projects.json"),
                GEMINI_CLI_HOME=str(home),
                GEMINI_API_KEY="local-test-only",
                GEMINI_FORCE_FILE_STORAGE="true",
                GOOGLE_GEMINI_BASE_URL=endpoint,
                HOME=str(home),
                USERPROFILE=str(home),
            )
            server.gemini_key = env["GEMINI_API_KEY"]
            events = []

            def record_event(kind, value):
                events.append((kind, value))
                if kind == "native_approval":
                    # The loopback model only requests the fixture's file operations.
                    return value["options"].index("允许本次")
            (root / "trusted-projects.json").write_text(
                json.dumps({str(work): "TRUST_FOLDER"}), encoding="utf8"
            )

            server.markers = [uuid.uuid4().hex for _ in range(3)]
            server.requests = []
            original_marker, separate_marker, resumed_marker = server.markers
            instructions_marker = uuid.uuid4().hex
            server.markers.append(instructions_marker)

            def run(actor, role, previous=None, marker=original_marker):
                print(f"{actor} · {role}", flush=True)
                server.requests.clear()
                model, effort = {
                    "gpt": ("gpt-6.2-sol", "high"),
                    "claude": ("claude-sonnet-4-6", "low"),
                    "gemini": ("gemini-2.5-pro", 1024),
                }[actor]
                if marker == separate_marker and actor == "gpt":
                    model, effort = "gpt-6.2-astra", "max"
                if marker == separate_marker and actor == "gemini":
                    model, effort = "gemini-3.8-flash", "LOW"
                cancel = threading.Event()
                guard = threading.Timer(90, cancel.set)
                guard.start()
                try:
                    options = {"model": model, "native_effort": effort}
                    if actor == "gpt" and marker == separate_marker:
                        options["permission"] = "workspace_terminal"
                    binding = 2 * ("gemini", "gpt", "claude").index(actor) + 1 + (marker == separate_marker)
                    source = dict(agent_id=actor, runner=actor, kind="cli", connection="cli", route=actor)
                    job = dict(source=source, room_id="room", chat_id=binding, visibility="public")
                    session_storage.prepare(service, job, previous, options)
                    profile = Path(source["_session_home"])
                    assert profile.is_relative_to(root), f"{actor} escaped the isolated fixture"
                    history = (profile / session_storage.HISTORY[actor]).resolve(strict=True)
                    assert history.is_relative_to(work / SESSION_DIR / actor), history
                    if previous:
                        assert profile == homes[previous], f"{actor} switched profile on resume"
                    with drivers.dispatch_runner(drivers.run_agent, actor) as dispatch:
                        result = dispatch(actor, role, f"Return a concise public response. Reference {marker}.",
                                          previous, work, record_event, cancel, settings=options)
                finally:
                    guard.cancel()
                sid = result[1]
                sessions.remember(db, binding, source, sid, work)
                homes[sid] = profile
                requests = [seen for seen, _, _ in server.requests if marker in seen]
                assert requests, f"{actor} did not receive the current message"
                actual = [(m, e) for seen, m, e in server.requests if marker in seen]
                assert (model, effort) in actual, (actor, model, effort, actual)
                assert any(
                    instructions_marker in seen for seen in requests
                ), f"{actor} missed shared instructions"
                if marker == separate_marker:
                    assert all(original_marker not in seen for seen in requests), f"{actor} mixed chats"
                if marker == resumed_marker:
                    assert any(
                        original_marker in seen for seen in requests
                    ), f"{actor} lost original history"
                    assert all(
                        separate_marker not in seen for seen in requests
                    ), f"{actor} resumed the wrong chat"
                return result

            def new_chat(actor, role, original):
                _, fresh = run(actor, role, marker=separate_marker)
                assert fresh and fresh != original, f"{actor} reused the old native chat"
                assert homes[fresh] != homes[original], f"{actor} reused the old profile"

                def exists(sid):
                    home = homes[sid]
                    if actor == "claude":
                        return native_history.claude_file(home, work, sid) is not None
                    if actor == "gemini":
                        return any(native_history.gemini_files(home, work, sid))
                    uri = native_history.codex_state(home).as_uri() + "?mode=ro"
                    with closing(sqlite3.connect(uri, uri=True)) as db:
                        row = db.execute("SELECT rollout_path FROM threads WHERE id=?", (sid,)).fetchone()
                    if row is None:
                        return False
                    return Path(row[0]).resolve(strict=True).is_relative_to(work / SESSION_DIR / actor)

                assert exists(original) and exists(fresh), f"{actor} did not preserve both chats"
                sessions.store.delete(actor, homes[fresh], work, fresh)
                assert exists(original) and not exists(fresh), f"{actor} did not delete only the new chat"

            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                with patch.dict(os.environ, env, clear=True):
                    project_sync.shared_instructions(work, "verify", instructions_marker)
                    project_sync.prepare(work, "claude", {}, {}, {})
                    project_sync.prepare(
                        work,
                        "gemini",
                        {},
                        {"gemini-2.5-pro": {"low": 1024}, "gemini-3.8-flash": {"low": "LOW"}},
                        {},
                    )
                    answer, gemini_id = run("gemini", "intake")
                    assert answer == "Gemini public reply" and gemini_id
                    del os.environ["GEMINI_API_KEY"]
                    server.gemini_key = "fixture-" + uuid.uuid4().hex
                    with patch.object(runner_catalog, "_verify_gemini_api_key"):
                        runner_catalog.configure_gemini_api_key(server.gemini_key)
                    assert runner_catalog.login_status("gemini") == "configured"
                    new_chat("gemini", "intake", gemini_id)
                    assert run("gemini", "synthesis", gemini_id, resumed_marker) == (answer, gemini_id)
                    print("PASS: native Gemini credential store supplied the new API key on the original session.")
                    answer, codex_id = run("gpt", "backend")
                    assert answer == "Backend reply" and codex_id
                    assert server.source_path.read_text("utf8").strip() == server.secret
                    new_chat("gpt", "backend", codex_id)
                    assert run("gpt", "backend", codex_id, resumed_marker) == (answer, codex_id)
                    answer, claude_id = run("claude", "review")
                    assert answer == "Review finished" and claude_id
                    for name, expected in (("Glob", "backend.txt"), ("Grep", server.secret), ("Read", server.secret)):
                        assert expected in server.review_results.get("toolu_" + name, ""), name + " did not return the expected file evidence"
                    assert ("read", "backend.txt") in events
                    reads = [v for k, v in events if k == "tool" and isinstance(v, dict) and v["name"] == "Read"]
                    assert any(r["status"] == "调用" and r["paths"] == ["backend.txt"] for r in reads)
                    assert any(r["status"] == "返回" and r["paths"] == ["backend.txt"] for r in reads)
                    new_chat("claude", "review", claude_id)
                    server.reviewing = False
                    assert run("claude", "frontend", claude_id, resumed_marker) == (
                        "Frontend reply",
                        claude_id,
                    )
                    assert (work / "index.html").read_text(
                        encoding="utf8"
                    ).strip() == "<main>frontend-fixture</main>"
                    print(
                        "PASS: 9 CLI turns with per-project storage, two isolated chats per CLI, three selective deletions and three originals resumed; Codex patch, Claude file search, content search, Read and Write."
                    )
                    verify_http_config(root, work, server)
                    verify_antigravity_stream(root, work, server)
            finally:
                server.shutdown()


if __name__ == "__main__":
    main()
