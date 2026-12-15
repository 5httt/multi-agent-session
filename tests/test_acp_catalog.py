"""Model discovery and selection must agree even when native ACP clients mix formats."""

import unittest
from contextlib import nullcontext
from unittest.mock import Mock, patch

from backend.agents import installations
from backend.agents.native_turns import AcpSession, acp_models, acp_selection


def session():
    return {
        "sessionId": "test",
        "configOptions": [
            dict(id="model", type="select", currentValue="fast", options=[
                dict(value="fast", name="Fast"),
            ]),
            dict(id="remote-selector", type="select", category="model", currentValue="native/default",
                 options=[
                     dict(group="a", name="Vendor A", options=[dict(value="api-a/same", name="Shared")]),
                     dict(group="b", name="Vendor B", options=[dict(value="api-b/same", name="Shared",
                         _meta={"supportsReasoning": False})]),
                 ]),
            dict(id="context_window", type="select", category="model_config", options=[dict(value="200k")]),
            dict(id="speed", type="select", category="speed", options=[dict(value="turbo")]),
            dict(id="permission", type="select", category="mode", options=[dict(value="plan")]),
            dict(id="thinking", type="select", category="thought_level", currentValue="low",
                 options=[dict(value="low"), dict(value="high")]),
        ],
        "models": {"currentModelId": "fast", "availableModels": [
            dict(modelId="api-a/same", _meta={"effortOptions": [dict(value="high", name="High")]}),
            dict(modelId="legacy", name="Provider model", _meta={"provider": "Vendor C", "token": "private"}),
        ]},
    }


class AcpCatalogTests(unittest.TestCase):
    def probe(self, info):
        client = Mock()
        client.call.return_value = info
        with patch.object(installations, "acp_probe",
                          return_value=nullcontext((client, {"agentCapabilities": {}}))):
            return installations.acp_catalog("test", ["fixture"])

    def test_merge_native_models_and_grouped_selectors_without_importing_modes(self):
        info = session()
        data = self.probe(info)
        self.assertEqual(list(data["models"]), ["fast", "api-a/same", "api-b/same", "legacy"])
        self.assertEqual(data["model_providers"], {
            "api-a/same": "Vendor A", "api-b/same": "Vendor B", "legacy": "Vendor C"})
        self.assertEqual(data["model_labels"], {
            "fast": "Fast", "api-a/same": "Shared", "api-b/same": "Shared", "legacy": "Provider model"})
        self.assertEqual(data["models"]["api-a/same"], {"high": "High"})
        self.assertEqual(data["models"]["api-b/same"], {})
        self.assertEqual(data["models"]["fast"], {"low": "low", "high": "high"})
        self.assertNotIn("private", str(data))
        self.assertEqual(acp_selection(info, "mode")[2], {"plan": "plan"})

    def test_each_model_uses_the_setter_that_declared_it(self):
        session_client = AcpSession.__new__(AcpSession)
        session_client.native = "test"
        for requested, option in (("fast", "model"), ("api-a/same", "remote-selector"), ("legacy", None)):
            with self.subTest(requested=requested):
                info = session()
                info["configOptions"][0]["currentValue"] = "another"
                config = dict(id=option, currentValue=requested)
                session_client.call = Mock(return_value=dict(configOptions=[config]) if option else {})
                session_client.select(info, "model", requested)
                if option:
                    self.assertEqual(session_client.call.call_args.args, ("session/set_config_option",
                        {"sessionId": "test", "configId": option, "value": requested}))
                else:
                    self.assertEqual(session_client.call.call_args.args, ("session/set_model",
                        {"sessionId": "test", "modelId": requested}))
        with self.assertRaisesRegex(ValueError, "未提供所选模型"):
            session_client.select(session(), "model", "plan")

    def test_malformed_optional_entries_do_not_hide_valid_models(self):
        info = {"sessionId": "test",
                "configOptions": [None, {"id": "model", "type": "select", "category": "model",
                  "options": [None, {}, {"group": "empty", "options": None}, {"value": "x"}]}],
                "models": [None, "legacy-one", {"modelId": "legacy-two", "name": "Two", "_meta": False},
                           {"id": "legacy-three", "name": "Three", "provider": {"name": "Vendor"}}]}
        self.assertEqual(acp_models(info), {"x": {}, "legacy-one": {}, "legacy-two": {}, "legacy-three": {}})
        self.assertEqual(acp_selection(info, "model")[2]["legacy-two"], "Two")
        self.assertEqual(self.probe(info)["model_providers"], {"legacy-three": "Vendor"})
        self.assertEqual(acp_models(dict(configOptions=123, models={"availableModels": None})), {})

    def test_effort_metadata_requires_an_actionable_selector(self):
        info = session()
        info["configOptions"][-1]["options"] = [{"value":"low"}]
        self.assertEqual(acp_models(info)["api-a/same"], {})
        info["configOptions"].pop()
        self.assertEqual(acp_models(info)["api-a/same"], {})

    def test_setup_merges_model_controls_with_a_partial_initial_config(self):
        client = AcpSession.__new__(AcpSession)
        def respond(method, params, *, event):
            event(dict(method="session/update", params=dict(sessionId="test",
                update=dict(sessionUpdate="config_option_update", configOptions=session()["configOptions"]))))
            return {"sessionId":"test", "configOptions":[session()["configOptions"][0]]}
        client.call = respond
        from backend.agents.native_turns import acp_config_call
        data = acp_config_call(client, "session/new", {})
        self.assertEqual(list(acp_models(data)), ["fast", "api-a/same", "api-b/same"])

    def test_model_switch_updates_thinking_options_only_for_this_session(self):
        client = AcpSession.__new__(AcpSession)
        client.native = "test"

        def respond(method, params, *, event=None):
            self.assertEqual(method, "session/set_model")
            if event:
                for sid, choice in (("test", "max"), ("foreign", "other")):
                    option = dict(id="thinking", category="thought_level", type="select",
                                  options=[dict(value=choice)])
                    event(dict(method="session/update", params=dict(sessionId=sid,
                               update=dict(sessionUpdate="config_option_update", configOptions=[option]))))
            return {}

        client.call = respond
        chosen = client.select(session(), "model", "legacy")
        self.assertEqual(acp_selection(chosen, "thought_level")[2], {"max": "max"})

    def test_session_setup_can_announce_configuration_before_the_rpc_result(self):
        client = Mock()
        def respond(method, params, *, event=None):
            if event:
                event(dict(method="session/update", params=dict(sessionId="test",
                    update=dict(sessionUpdate="config_option_update", configOptions=session()["configOptions"]))))
            return {"sessionId": "test"}
        client.call.side_effect = respond
        with patch.object(installations, "acp_probe",
                          return_value=nullcontext((client, {"agentCapabilities": {}}))):
            data = installations.acp_catalog("test", ["fixture"])
        self.assertEqual(list(data["models"]), ["fast", "api-a/same", "api-b/same"])

    def test_unconfirmed_model_change_fails_before_dispatch(self):
        client = AcpSession.__new__(AcpSession)
        client.native = "test"
        client.call = Mock(return_value=dict(configOptions=session()["configOptions"]))
        with self.assertRaisesRegex(ValueError, "未确认所选模型"):
            client.select(session(), "model", "api-a/same")
