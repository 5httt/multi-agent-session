import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from backend.agents import drivers, local_agents
from backend.agents.codex_turns import CodexThread


class CliReceiptTests(unittest.TestCase):
    def test_literal_reader_only_accepts_file_arguments_not_shell_source_text(self):
        for command, expected in (
            ("Get-Content -LiteralPath 'folder/a.md' -Raw", ["folder/a.md"]),
            ("Get-Content -Raw -LiteralPath 'folder/a.md' -Encoding UTF8 | Select-Object -First 8", ["folder/a.md"]),
            ('pwsh -NoProfile -Command "Get-Content -Encoding UTF8 -Raw -Path a.py, b.py"', ["a.py", "b.py"]),
            ("powershell.exe -Command 'Get-Content -Raw -Encoding UTF8 src/main.py'", ["src/main.py"]),
            ('Get-Content -Path "子目录/a b.md" -TotalCount 5', ["子目录/a b.md"]),
            ("Get-Content -Raw -LiteralPath 'a''b.md', 'file[1]'", ["a'b.md", "file[1]"]),
            ('Get-Content "a,b.py", "second.py" -Encoding utf8', ["a,b.py", "second.py"]),
            ("cat -- 'folder/a b' 'c'", ["folder/a b", "c"]),
            ("echo cat README.md", []), ("cat file || echo done", []),
            ("cat $HOME/README.md", []), ("cat --help", []), ("cat 'unterminated", []),
            ("Get-Content -LiteralPath 'a'; echo ok", []),
            ("Get-Content -Raw -Path src/*.py", []),
            ("Get-Content -Raw -LiteralPath $file", []),
            ("Get-Content -LiteralPath 'a' | Write-Output b", []),
            ("Get-Content -LiteralPath 'a' | Select-String 'sample'; echo ok", []),
            ("Get-Content -LiteralPath 'a' -ErrorAction SilentlyContinue", []),
            ('Write-Output "Get-Content -Raw -LiteralPath a"', []),
            ("Get-Content -Raw -Encoding utf8", []),
            ("Get-Content @options", []),
        ):
            with self.subTest(command=command):
                self.assertEqual(drivers.command_reads(command,[{"type":"unknown"}]), expected)

    def test_registered_cli_commands_also_record_workflow_lifecycles(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / "cli.py"
            script.write_text("import sys,pathlib; print(pathlib.Path(sys.argv[1]).read_text())", encoding="utf8")
            for adapter, packets in (
                ("opencode", [dict(type="tool_use",part=dict(tool="bash",callID="x",state=dict(status=status,
                               input=dict(command="pwd")))) for status in ("running","completed")]),
                ("pi", [dict(type="tool_execution_start",toolName="edit",toolCallId="x",args=dict(path="a.py")),
                        dict(type="tool_execution_end",toolName="edit",toolCallId="x",isError=False)]),
                ("qwen", [dict(type="assistant",message={"content":[dict(type="tool_use",name="Edit",id="x",
                                                                         input=dict(file_path="a.py"))]}),
                          dict(type="user",message={"content":[dict(type="tool_result",tool_use_id="x",is_error=False)]}),
                          dict(type="result",subtype="success",result="ok")]),
            ):
                with self.subTest(adapter=adapter):
                    data = root / "packets"
                    data.write_text("\n".join(map(json.dumps, packets)),encoding="utf8")
                    events = []
                    with local_agents.dispatch(dict(kind="custom_cli",adapter=adapter,
                                                    command=[sys.executable,str(script),str(data)]),
                                               root, {"workflow_step":True}, threading.Event(), role="backend") as send:
                        send("run",None,lambda k,v:events.append((k,v)))
                    self.assertEqual([(v["call_id"],v["status"]) for k,v in events if k=="workflow_tool"],
                                     [("x","started"),("x","completed")])

    def test_command_clients_keep_terminal_details_and_only_credit_successful_reads(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "target.py").touch()
            for adapter in ("claude", "qwen", "gemini", "pi", "opencode", "gpt"):
                with self.subTest(adapter=adapter):
                    events = []
                    turn = drivers.Turn("claude" if adapter == "qwen" else adapter, "review", root,
                                        lambda k, v: events.append((k, v)))
                    for n, (command, success) in enumerate((("cat target.py", False), ("echo target.py", True),
                                                             ("cat target.py", True))):
                        call_id = str(n)
                        result = "done" if success else "failed"
                        if adapter in ("claude", "qwen"):
                            turn.receive(dict(type="assistant", message={"content": [
                                dict(type="tool_use", name="Bash", id=call_id, input=dict(command=command))]}))
                            turn.receive(dict(type="user", message={"content": [
                                dict(type="tool_result", tool_use_id=call_id, is_error=not success, content=result)]}))
                        elif adapter == "gemini":
                            turn.receive(dict(type="tool_use", tool_name="run_shell_command", tool_id=call_id,
                                              parameters=dict(command=command)))
                            turn.receive(dict(type="tool_result", tool_id=call_id,
                                              status="success" if success else "error", output=result))
                        elif adapter == "pi":
                            local_agents.cli_event(adapter, dict(type="tool_execution_start", toolCallId=call_id,
                                                   toolName="bash", args=dict(command=command)), turn)
                            local_agents.cli_event(adapter, dict(type="tool_execution_end", toolCallId=call_id,
                                                   toolName="bash", isError=not success,
                                                   result={"content": [dict(type="text", text=result)]}), turn)
                        elif adapter == "opencode":
                            local_agents.cli_event(adapter, dict(type="tool_use", part=dict(tool="bash",callID=call_id,
                                state=dict(status="completed",metadata={"exit":0 if success else 1},
                                           input=dict(command=command),output=result))), turn)
                        else:
                            turn.receive(dict(type="item.started", item=dict(id=call_id, type="command_execution",
                                command=command, commandActions=[dict(type="read",path="target.py")] if n!=1 else [])))
                            turn.receive(dict(type="item.completed", item=dict(id=call_id, type="command_execution",
                                status="completed",exitCode=0 if success else 1,aggregated_output=result)))
                        receipt = [v for k,v in events if k == "tool"][-1]
                        self.assertEqual(receipt.get("output"), result)
                        self.assertEqual(receipt.get("command"), command)
                        if not success:
                            self.assertIn(receipt["status"], ("failed", "error", "失败"))
                    self.assertEqual([v for k,v in events if k == "read"], ["target.py"])

    def test_orphan_or_unidentified_receipts_never_inherit_another_call(self):
        events = []
        turn = drivers.Turn("gemini", "review", Path.cwd(), lambda k,v: events.append((k,v)))
        turn.receive(dict(type="tool_use", tool_name="read_file", parameters=dict(file_path="README.md")))
        turn.receive(dict(type="tool_result",status="success"))
        self.assertNotIn(("read","README.md"),events)
        receipt = events[-1][1]
        self.assertIsInstance(receipt, dict)
        self.assertFalse(receipt["paths"])
        self.assertNotEqual(receipt["name"], "read_file")
        turn.receive(dict(type="tool_use",tool_id="sh",tool_name="run_shell_command",parameters=dict(
            command="echo done",commandActions=[dict(type="read",path="README.md")])))
        turn.receive(dict(type="tool_result",tool_id="sh",status="success"))
        self.assertNotIn(("read","README.md"),events)

    def test_codex_failed_command_and_mcp_result_are_not_workflow_success(self):
        events = []
        peer = object.__new__(CodexThread)
        peer.native, peer.turn_id, peer.workflow = "s", "t", True
        peer.items, peer.receipts = {}, {}
        peer.notify = lambda k,v: events.append((k,v))
        peer.notification(dict(method="item/completed",params=dict(threadId="s",turnId="t",
                               item=dict(type="commandExecution",id="missing"))))
        for item in (dict(type="commandExecution",id="c",status="completed",exitCode=1),
                     dict(type="mcpToolCall",id="m",tool="example",status="completed",result={"isError": True}),
                     dict(type="dynamicToolCall",id="d",tool="example",status="completed",success=False),
                     dict(type="webSearch",id="w",query="example"),dict(type="imageView",id="i",path="image.png")):
            peer.notification(dict(method="item/completed",params=dict(threadId="s",turnId="t",item=item)))
        self.assertEqual([(v["call_id"],v["status"]) for k,v in events],
                         [("c","failed"),("m","failed"),("d","failed"),("w","completed"),("i","completed")])
