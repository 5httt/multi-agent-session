"""Exercise seat selection through HTTP and a disposable ACP stdio peer."""

import sys
import unittest

from backend.agents.native_turns import AcpSession, acp_selection
from tests.test_acp_catalog import session
from tests.test_framework import FrameworkFixture


PEER = """
import json, sys

selected = dict(permission="ask", deployment="vendor/default", thinking="low")

def control(key, category, values):
    return dict(id=key, category=category, type="select", currentValue=selected[key],
                options=[dict(value=v, name=v) for v in values])

def controls():
    items = [control("permission", "mode", ["ask", "plan"]),
             control("deployment", "model", ["vendor/default", "vendor/chat", "vendor/plain"])]
    if selected["deployment"] != "vendor/plain":
        items.append(control("thinking", "thought_level", ["low", "high"]))
    return items

for line in sys.stdin:
    msg = json.loads(line)
    method, params = msg["method"], msg["params"]
    result = {}
    if method == "initialize":
        result = dict(protocolVersion=1, agentCapabilities={})
    elif method in ("session/new", "session/load"):
        opened = method
        if opened == "session/load":
            assert params["sessionId"] == "fixture"
        result = dict(sessionId="fixture", configOptions=controls())
    elif method == "session/set_config_option":
        key, value = params["configId"], params["value"]
        selected[key] = value
        # A sparse acknowledgement has no selector definition. A full list can withdraw one.
        result = dict(configOptions=controls() if value == "vendor/plain" else
                      [dict(id=key, currentValue=value)])
    elif method == "session/prompt":
        text = opened + " " + " ".join(selected.values())
        update = dict(sessionUpdate="agent_message_chunk", content=dict(type="text", text=text))
        print(json.dumps(dict(method="session/update", params=dict(sessionId="fixture", update=update))), flush=True)
        result = dict(stopReason="end_turn")
    print(json.dumps(dict(jsonrpc="2.0", id=msg["id"], result=result)), flush=True)
"""


class AgentInteractions(FrameworkFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.use_http()
        script = self.root / "peer.py"
        script.write_text(PEER, encoding="utf8")
        agent = self.api("POST", "/api/agents", dict(name="ACP test", source_kind="acp",
                         command=[sys.executable, "-I", "-B", str(script)]))
        self.api("POST", "/api/agents/" + agent["id"] + "/models/refresh", {})
        self.api("POST", "/participants", dict(id="acpseat", agent_id=agent["id"]))

    def dispatch(self):
        count = len(self.service.snapshot(self.rid)["runs"])
        self.send("@acpseat show selected options")
        return self.wait(lambda s: len(s["runs"]) > count and
                         s["runs"][-1]["status"] not in ("queued", "running"))

    def check_selected(self, expected):
        state = self.dispatch()
        run = state["runs"][-1]
        self.assertEqual(run["status"], "completed", run["error"])
        self.assertIn(expected, [e["text"] for e in state["events"]])

    def test_partial_mode_ack_keeps_model_and_effort_on_resume(self):
        # One real exchange with the peer publishes its modes to the seat settings.
        self.check_selected("session/new ask vendor/default low")
        url = "/participants/acpseat/native-permissions"
        settings = self.api("GET", url)
        self.assertIn("plan", settings["modes"])
        self.api("PATCH", url, dict(scope="seat", client=settings["client"], mode="plan"))
        self.api("PATCH", "/participants/acpseat", dict(overrides=dict(model="vendor/chat", effort="high")))
        self.check_selected("session/load plan vendor/chat high")

    def test_partial_model_ack_keeps_effort(self):
        self.api("PATCH", "/participants/acpseat", dict(overrides=dict(model="vendor/chat", effort="high")))
        self.check_selected("session/new ask vendor/chat high")

    def test_full_response_withdraws_previous_effort(self):
        self.api("PATCH", "/participants/acpseat", dict(overrides=dict(model="vendor/plain", effort="high")))
        state = self.dispatch()
        run = state["runs"][-1]
        self.assertEqual(run["status"], "failed")
        self.assertIn("未提供所选推理档位", run["error"])
        self.assertFalse(any("ask vendor/plain" in e["text"] for e in state["events"]))


class AcpSelectionUpdates(unittest.TestCase):
    def select_model(self, updates, response):
        peer = AcpSession.__new__(AcpSession)
        peer.native = "test"

        def reply(method, params, *, event):
            for sid, controls in updates:
                event(dict(method="session/update", params=dict(sessionId=sid, update=dict(
                    sessionUpdate="config_option_update", configOptions=controls))))
            return dict(configOptions=response)

        peer.call = reply
        return peer.select(session(), "model", "api-a/same")

    def test_sparse_ack_preserves_current_session_snapshot(self):
        info = session()["configOptions"]
        model = dict(info[1], currentValue="api-a/same")
        effort = dict(info[-1], currentValue="max", options=[dict(value="max")])
        result = self.select_model([("test", [model, effort]), ("other", info)],
                                   [dict(id=model["id"], currentValue="api-a/same")])
        self.assertEqual(result["configOptions"], [model, effort])

    def test_full_model_response_does_not_resurrect_withdrawn_controls_from_an_earlier_update(self):
        info = session()["configOptions"]
        model = dict(info[1], currentValue="api-a/same")
        result = self.select_model([("test", info)], [model])
        self.assertEqual(acp_selection(result, "thought_level")[2], {})

    def test_foreign_update_cannot_replace_controls_on_a_sparse_ack(self):
        result = self.select_model([("other", [])], [dict(id="remote-selector", currentValue="api-a/same")])
        self.assertEqual(acp_selection(result, "thought_level")[2], {"low": "low", "high": "high"})
        self.assertEqual(acp_selection(result, "model", "api-a/same")[:2], ("remote-selector", "api-a/same"))
