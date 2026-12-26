"""Run native permission transports against local protocol fixtures, without model calls."""

import json
import os
import sys
import tempfile
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from backend.agents import drivers
from backend.agents.codex_turns import CodexThread
from backend.agents.native_turns import AcpSession, StreamTurns


PROGRAM = r'''
import json, sys
from pathlib import Path
kind = sys.argv[1]
sid = '00000000-1234-4000-a000-000000000012'
def emit(**m): print(json.dumps(m), flush=True)
def get(): return json.loads(sys.stdin.readline())
def update(session, **item): emit(method='session/update', params={'sessionId':session,'update':item})
def permission(session, **tool):
    emit(id=801,method='session/request_permission',params={'sessionId':session,'toolCall':tool,
         'options':[{'kind':'allow_always','optionId':'always'}, {'kind':'reject_once','optionId':'deny-this'},
                    {'kind':'allow_once','optionId':'allow-this'}]})
    return get()['result']['outcome']
prompts=0
for line in sys.stdin:
    msg=json.loads(line)
    method=msg.get('method')
    if method=='initialize': emit(id=msg['id'],result={})
    elif method=='config/read': emit(id=msg['id'],result={'config':{'mcp_servers':{'external':{}}}})
    elif method=='thread/start':
        assert 'sandbox' not in msg['params'] and 'approvalPolicy' not in msg['params']
        emit(id=msg['id'],result={'thread':{'id':sid}})
    elif method=='session/new': emit(id=msg['id'],result={'sessionId':sid})
    elif method=='session/load':
        assert msg['params']['sessionId']==sid
        emit(id=msg['id'],result={})
    elif method=='session/prompt' and kind.startswith('acp-'):
        prompts+=1
        answer=None
        if kind=='acp-identity':
            skill='mcp__workbenchskills__browse_skill'
            if prompts==1:
                update(sid,sessionUpdate='tool_call',toolCallId='skill',kind='other',name=skill)
                update(sid,sessionUpdate='tool_call_update',toolCallId='skill',name=None,status='pending')
                update('foreign',sessionUpdate='tool_call',toolCallId='outside',name=skill,kind='other')
                update(sid,sessionUpdate='tool_call',name=skill,kind='other')
            choices=[permission(sid,toolCallId='skill',kind='other'),
                     permission(sid,toolCallId='outside',kind='other',title=skill),
                     permission(sid,kind='other'),
                     permission('foreign',toolCallId='skill',kind='other'),
                     permission(sid,toolCallId='skill',kind='execute',name=skill),
                     permission(sid,toolCallId='skill',kind='other',name='mcp__another__browse_skill')]
            answer=json.dumps(choices)
        elif kind!='acp-empty':
            if kind=='acp-recover' and prompts==2:
                assert len(msg['params']['prompt'])==1 and msg['params']['prompt'][0]['text']!='discuss'
                answer='A public conclusion\n[[WORKFLOW_RESULT {"outcome":"agree","proposal_version":1}]]'
            else:
                permission(sid,toolCallId='blocked-'+str(prompts),kind='other',title='irrelevant display label')
        if answer:
            update(sid,sessionUpdate='agent_message_chunk',content={'type':'text','text':answer})
        emit(id=msg['id'],result={'stopReason':'cancelled' if kind=='acp-cancel' else 'end_turn',
                                  'usage':{'outputTokens':prompts}})
    elif method in ('turn/start','session/prompt') or msg.get('type')=='user':
        if kind=='codex':
            assert 'sandboxPolicy' not in msg['params'] and 'approvalPolicy' not in msg['params']
            emit(id=msg['id'],result={'turn':{'id':'t'}})
        for i,path in enumerate(('src/ok.txt','backend/no.txt')):
            cid='call-'+str(i)
            if kind=='codex':
                item={'id':cid,'type':'fileChange','changes':[{'path':path,'kind':{'type':'add'},'diff':'content'}]}
                emit(method='item/started',params={'threadId':sid,'turnId':'t','item':item})
                emit(id=100+i,method='item/fileChange/requestApproval',params={'threadId':sid,'turnId':'t','itemId':cid})
                answer=get()['result']['decision']=='accept'
            elif kind=='claude':
                emit(type='control_request',request_id=cid,request={'subtype':'can_use_tool','tool_use_id':cid,
                     'tool_name':'Write','input':{'file_path':path,'content':'native'}})
                answer=get()['response']['response']['behavior']=='allow'
            else:
                emit(id=100+i,method='session/request_permission',params={'sessionId':sid,'toolCall':{'toolCallId':cid,
                     'kind':'edit','rawInput':{'file_path':path},'locations':[{'path':path}]},
                     'options':[{'optionId':'once','kind':'allow_once'},{'optionId':'no','kind':'reject_once'}]})
                answer=get()['result']['outcome'].get('optionId')=='once'
            if answer:
                target=Path(path)
                target.parent.mkdir(exist_ok=True,parents=True)
                target.write_text('native')
            if kind=='codex':
                item['status']='completed' if answer else 'declined'
                emit(method='item/completed',params={'threadId':sid,'turnId':'t','item':item})
            elif kind=='claude':
                emit(type='user',session_id=sid,message={'role':'user','content':[{'type':'tool_result','tool_use_id':cid,'is_error':not answer}]})
            else:
                emit(method='session/update',params={'sessionId':sid,'update':{'sessionUpdate':'tool_call_update',
                     'toolCallId':cid,'status':'completed' if answer else 'failed'}})
        text='done\n[[WORKFLOW_RESULT {"outcome":"completed"}]]'
        if kind=='codex':
            emit(method='item/completed',params={'threadId':sid,'turnId':'t','item':{'id':'answer','type':'agentMessage','text':text}})
            emit(method='turn/completed',params={'threadId':sid,'turn':{'id':'t','status':'completed'}})
        elif kind=='claude': emit(type='result',subtype='success',result=text,session_id=sid)
        else:
            emit(method='session/update',params={'sessionId':sid,'update':{'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':text}}})
            emit(id=msg['id'],result={'stopReason':'end_turn'})
'''


class WorkflowPermissionTests(unittest.TestCase):
    def test_claude_fast_is_process_local_on_new_and_resumed_sessions(self):
        for tier, expected in (("fast", True), ("standard", False), (None, None)):
            for persistent in (False, True):
                with self.subTest(tier=tier, persistent=persistent), patch.object(drivers, "_launcher", return_value=["claude"]):
                    native = dict(mode="plan")
                    if tier:
                        native["service_tier"] = tier
                    cfg = dict(model="opus", native_effort="high", native_permissions=native)
                    session = "00000000-1234-4000-a000-000000000012" if persistent else None
                    args = drivers._args("claude", "review", session, None, cfg, persistent=persistent)
                    self.assertEqual(args[args.index("--model") + 1], "opus")
                    self.assertEqual(args[args.index("--effort") + 1], "high")
                    self.assertEqual(args[args.index("--permission-mode") + 1], "plan")
                    if expected is None:
                        self.assertNotIn("--settings", args)
                    else:
                        self.assertEqual(args.count("--settings"), 1)
                        self.assertEqual(json.loads(args[args.index("--settings") + 1]), dict(fastMode=expected))

    def test_claude_fast_preserves_other_settings_and_skips_borrowed_connections(self):
        cfg = dict(native_permissions={"service_tier": "fast"})
        with patch.object(drivers, "_launcher", return_value=["claude", "--settings", '{"disableAllHooks":true}']):
            args = drivers._args("claude", "review", None, None, cfg)
            self.assertEqual(args.count("--settings"), 1)
            self.assertEqual(json.loads(args[args.index("--settings") + 1]), dict(disableAllHooks=True, fastMode=True))
        with patch.object(drivers, "_launcher", return_value=["claude"]):
            cfg["borrow_url"] = "https://example.invalid"
            self.assertNotIn("--settings", drivers._args("claude", "review", None, None, cfg))

    def test_codex_fast_is_per_turn_checked_against_the_actual_model(self):
        script = r'''
import json, sys
sid, catalog = sys.argv[1:]
def emit(**msg): print(json.dumps(msg), flush=True)
for line in sys.stdin:
    msg = json.loads(line)
    if 'id' not in msg: continue
    method, params = msg['method'], msg['params']
    assert 'serviceTier' not in params
    if method.startswith('thread/'):
        emit(id=msg['id'], result=dict(thread={'id':sid},model='selected'))
    elif method == 'model/list':
        assert catalog != 'unused'
        if catalog == 'error':
            emit(id=msg['id'], error=dict(code=-32601,message='unsupported'))
        elif not params.get('cursor'):
            emit(id=msg['id'], result=dict(data=[dict(id='other',serviceTiers=[dict(id='priority')])],nextCursor='page2'))
        else:
            model = dict(model='selected',serviceTiers=[dict(id='ultrafast')])
            if catalog == 'fast': model['serviceTiers'].append(dict(id='priority',name='Fast'))
            emit(id=msg['id'], result=dict(data=[model]))
    elif method == 'turn/start':
        emit(id=msg['id'],result={'turn':{'id':'t'}})
        text = params.get('serviceTierForTurn','inherit') + '/' + params['effort']
        emit(method='item/completed',params={'threadId':sid,'turnId':'t','item':{'type':'agentMessage','text':text}})
        emit(method='turn/completed',params={'threadId':sid,'turn':{'id':'t','status':'completed'}})
    else:
        emit(id=msg['id'],result={})
'''
        sid = "00000000-1234-4000-a000-000000000012"
        with tempfile.TemporaryDirectory() as tmp:
            for tier, catalog, native, expected in [
                (None, "unused", None, "inherit"), ("standard", "unused", sid, "default"),
                ("fast", "fast", None, "priority"), ("fast", "fast", sid, "priority"),
                ("fast", "unsupported", None, "default"), ("fast", "error", sid, "default"),
            ]:
                with self.subTest(tier=tier, catalog=catalog, native=native), ExitStack() as stack:
                    events = []
                    def notify(key, value):
                        events.append((key, value))
                    settings = dict(native_effort="high", native_permissions={"service_tier": tier} if tier else {})
                    thread = CodexThread(stack, [sys.executable, "-u", "-c", script, sid, catalog], None, "direct",
                                         native, Path(tmp), notify, threading.Event(), settings)
                    for prompt in ("first", "followup"):
                        self.assertEqual(thread.turn(prompt, thread.native, notify)[0], expected + "/high")
                    self.assertEqual(any(k == "progress" and "标准" in v for k, v in events),
                                     tier == "fast" and expected == "default")

    def test_explicit_mode_reaches_new_and_resumed_native_sessions(self):
        sid = "00000000-1234-4000-a000-000000000012"
        program = r'''
import json,sys
kind, sid = sys.argv[1:]
for line in sys.stdin:
    msg = json.loads(line)
    if 'id' not in msg: continue
    method, params = msg['method'], msg['params']
    result = {}
    if method.startswith('thread/'):
        assert params['sandbox'] == 'workspace-write' and params['approvalPolicy'] == 'on-request'
        assert params['approvalsReviewer'] == 'auto_review'
        result = {'thread': {'id': sid}}
    elif method in ('session/new', 'session/load'):
        result = {'sessionId':sid}
        if kind == 'legacy':
            result['modes'] = {'availableModes':[{'id':'ask','name':'Ask'}], 'currentModeId':'code'}
        else:
            result['configOptions'] = [dict(type='select',category='mode',id='permissions',currentValue='code',
                options=[dict(group='Modes',options=[dict(value='ask',name='Ask')])])]
    elif method in ('session/set_config_option','session/set_mode'):
        assert params['sessionId'] == sid
        if kind == 'legacy': assert params['modeId'] == 'ask'
        else:
            assert params['configId'] == 'permissions' and params['value'] == 'ask'
            result = {'configOptions':[dict(id='permissions',currentValue='ask')]}
        print(json.dumps(dict(method='applied',params={})), flush=True)
    print(json.dumps(dict(id=msg['id'],result=result)),flush=True)
'''
        with tempfile.TemporaryDirectory() as tmp:
            for kind in ("codex", "option", "legacy"):
                for native in (None, sid):
                    with self.subTest(kind=kind, resume=bool(native)), ExitStack() as stack:
                        seen = []
                        cfg = dict(mode="workspace-write", approval="on-request", reviewer="auto_review") if kind == "codex" else dict(mode="ask")
                        args = (stack, [sys.executable, "-u", "-c", program, kind, sid], None, "direct", native,
                                Path(tmp), lambda k, v: seen.append((k,v)), threading.Event(), {"native_permissions": cfg})
                        client = (CodexThread if kind == "codex" else AcpSession)(*args)
                        self.assertEqual(client.native, sid)
                        if kind != "codex":
                            self.assertIn(("native_modes", {"ask":"Ask"}), seen)
                            with self.assertRaisesRegex(ValueError, "未提供"):
                                client.configure_mode({}, "missing", lambda *_: None)

    def test_acp_relays_original_options_and_ignores_foreign_sessions(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            choices = iter([0, 1, 2, 2, 1])
            requests = []
            def notify(kind, value):
                if kind == "native_approval":
                    requests.append(value)
                    return next(choices)
            session = AcpSession(stack, [sys.executable, "-u", "-c", PROGRAM, "acp-identity"], None,
                                 "review", None, Path(tmp), notify, threading.Event(), {}, gemini=True)
            reply, _ = session.turn("discuss", session.native, notify)
            self.assertEqual([r.get("optionId", r["outcome"]) for r in json.loads(reply)],
                             ["always", "deny-this", "allow-this", "cancelled", "allow-this", "deny-this"])
            self.assertEqual(len(requests), 5)
            self.assertTrue(all(v["options"] == ["allow_always", "reject_once", "allow_once"] for v in requests))

    def test_empty_public_reply_after_real_native_denial(self):
        for mode, role, outcome, requests in (
                ("recover", "review", "WORKFLOW_RESULT", 2), ("deny", "review", "用户拒绝", 2),
                ("deny", "single", "用户拒绝", 1), ("empty", "review", "没有公开回复", 1),
                ("cancel", "review", "cancelled", 1)):
            with self.subTest(mode=mode, role=role), tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
                events = []
                def notify(kind, value):
                    events.append((kind, value))
                    if kind == "native_approval":
                        return 1
                session = AcpSession(stack, [sys.executable, "-u", "-c", PROGRAM, "acp-" + mode], None,
                                     role, None, Path(tmp), notify, threading.Event(),
                                     dict(connection_mode="account", workflow_step=True), gemini=True)
                if mode == "recover":
                    self.assertIn(outcome, session.turn("discuss", session.native, notify)[0])
                    self.assertEqual([v["output_tokens"] for k, v in events if k == "usage"], [1, 2])
                else:
                    with self.assertRaisesRegex(RuntimeError, "Antigravity.*" + outcome):
                        session.turn("discuss", session.native, notify)
                self.assertEqual(sum(k == "request_sent" for k, _ in events), requests)

    def test_native_writes_use_user_selection_in_discussion_and_implementation(self):
        for adapter in ("codex", "claude", "gemini"):
            for role in ("single", "review"):
                with self.subTest(adapter=adapter, role=role), tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
                    root = Path(tmp)
                    events = []
                    def notify(kind, value):
                        events.append((kind, value))
                        if kind == "native_approval":
                            if "src/ok.txt" in value["detail"]:
                                return 2 if adapter == "codex" else 1
                            return 0
                    settings = dict(workflow_step=True, workflow_policy=dict(read=[], write=["src"], terminal=False))
                    args = (stack, [sys.executable, "-u", "-c", PROGRAM, adapter], dict(os.environ),
                            role, None, root, notify, threading.Event(), settings)
                    if adapter == "codex":
                        session = CodexThread(*args)
                    elif adapter == "claude":
                        session = StreamTurns("claude", *args)
                    else:
                        session = AcpSession(*args, gemini=True)
                    answer, _ = session.turn("本步骤", None, notify)
                    self.assertIn("WORKFLOW_RESULT", answer)
                    self.assertEqual(sum(k == "native_approval" for k, _ in events), 2)
                    self.assertFalse((root / "src/ok.txt").exists())
                    self.assertEqual((root / "backend/no.txt").read_text(), "native")
                    self.assertEqual([v["status"] for k, v in events if k == "workflow_tool"][-1], "completed")

    def test_codex_matches_thread_turn_and_forwards_offered_decision(self):
        import unittest.mock
        client = object.__new__(CodexThread)
        client.native, client.turn_id, client.items = "mine", "active", {}
        client.choose = unittest.mock.Mock(return_value=0)
        decision = {"acceptWithExecpolicyAmendment": {"execpolicy_amendment": ["example"]}}
        params = dict(threadId="mine", turnId="old", itemId="i", availableDecisions=[decision, "decline"])
        method = "item/commandExecution/requestApproval"
        self.assertIn("error", client.request(dict(method=method, params=params)))
        client.choose.assert_not_called()
        params["turnId"] = "active"
        self.assertEqual(client.request(dict(method=method, params=params))["result"]["decision"], decision)
        params["permissions"] = {"network": {"enabled": True}}
        client.choose.return_value = 2
        self.assertEqual(client.request(dict(method="item/permissions/requestApproval", params=params))["result"],
                         {"scope": "turn", "permissions": {}})


if __name__ == "__main__":
    unittest.main()
