"""OpenCode V1/V2 use different model variants and native permission rules."""

import json
import subprocess
import unittest
from unittest.mock import patch

from backend.agents import installations, opencode, runner_catalog


class OpenCodeTests(unittest.TestCase):
    def test_v2_catalog_keeps_only_available_variants_and_no_provider_secrets(self):
        config = [{"type": "document", "info": {"providers": {"team": {
            "settings": {"apiKey": "PRIVATE"}, "models": {
                "chat": {"name": "Team Chat", "variants": [{"id": "fast"}, {"id": "old", "disabled": True}]},
                "hidden": {"name": "Unavailable"}}}}}}]
        with patch.object(opencode, "major", return_value=2), patch.object(runner_catalog, "_command", side_effect=[
                subprocess.CompletedProcess([], 0, "team/chat\r\npublic/foo\n", ""),
                subprocess.CompletedProcess([], 0, json.dumps(config), "")]) as probe:
            result = installations.cli_catalog("opencode", ["opencode"])
        self.assertEqual(probe.call_args_list[0].args, (["opencode"], "models", "--standalone"))
        self.assertEqual(result["models"], {"team/chat": {"fast": "fast"}, "public/foo": {}})
        self.assertEqual(result["model_labels"], {"team/chat": "Team Chat"})
        self.assertNotIn("PRIVATE", json.dumps(result))

    def test_v2_plain_model_ids_survive_missing_optional_config(self):
        with patch.object(opencode, "major", return_value=2), patch.object(runner_catalog, "_command", side_effect=[
                subprocess.CompletedProcess([], 0, "team/chat\n", ""), subprocess.TimeoutExpired("debug", 10)]):
            self.assertEqual(installations.cli_catalog("opencode", ["opencode"])["models"], {"team/chat": {}})

    def test_plan_preserves_native_restrictions_and_inherited_config(self):
        env = {"OPENCODE_CONFIG_CONTENT": json.dumps({"agents":{"plan":{"permissions":[
            {"action":"read","resource":"*.env","effect":"deny"}]}}})}
        with patch.object(opencode, "major", return_value=2):
            args = opencode.command(["opencode.cmd"], env, dict(model="p/chat", effort="high",
                native_permissions=dict(mode="edit", agent="plan")), "ses_1")
        self.assertIn("p/chat#high", args)
        rules = json.loads(env["OPENCODE_CONFIG_CONTENT"])["agents"]["plan"]["permissions"]
        self.assertEqual(rules[0], {"action":"read", "resource":"*.env", "effect":"deny"})
        self.assertEqual({r["action"] for r in rules if r["effect"] == "deny"}, {"read","edit","shell","subagent"})

    def test_v1_and_v2_command_uses_native_agent_session_variant_and_only_process_permissions(self):
        for version in (1, 2):
            for mode in ("read-only", "edit", "edit-shell"):
                with self.subTest(version=version, mode=mode), patch.object(opencode, "major", return_value=version):
                    opts = dict(model="test/chat", effort="high", native_permissions=dict(agent="build", mode=mode))
                    env = {"OPENCODE_CONFIG_CONTENT": '{"theme":"user"}'}
                    args = opencode.command(["opencode"], env, opts, "ses_1")
                    self.assertEqual(args[:4], ["opencode", "run", "--format", "json"])
                    self.assertEqual(args[args.index("--agent")+1], "build")
                    self.assertEqual(args[args.index("--session")+1], "ses_1")
                    self.assertNotIn("--auto", args)
                    config = json.loads(env["OPENCODE_CONFIG_CONTENT"])
                    self.assertEqual(config["theme"], "user")
                    if version == 1:
                        self.assertNotIn("--standalone", args)
                        self.assertEqual(args[args.index("--variant")+1], "high")
                        policy = config["agent"]["build"]["permission"]
                        shell = "bash"
                    else:
                        self.assertIn("--standalone", args)
                        self.assertIn("test/chat#high", args)
                        self.assertNotIn("--variant", args)
                        policy = {r["action"]: r["effect"] for r in config["agents"]["build"]["permissions"]}
                        shell = "shell"
                    self.assertEqual(policy["edit"], "deny" if mode == "read-only" else "allow")
                    self.assertEqual(policy[shell], "allow" if mode == "edit-shell" else "deny")
                    self.assertNotIn("*", policy)

    def test_inheritance_invalid_permissions_and_batch_arguments(self):
        with patch.object(opencode, "major", return_value=2):
            env = {}
            command = opencode.command(["opencode"], env, {"native_permissions": {"agent":"plan"}}, None)
            self.assertIn("plan", command)
            self.assertEqual(env, {})
            for config in (dict(mode="unrestricted"), dict(agent="not available")):
                with self.assertRaises(ValueError):
                    opencode.command(["opencode"], {}, {"native_permissions":config}, None)
            for model in ("x&whoami", "a%path%", "x|y", "abc\nxyz"):
                with self.assertRaises(ValueError):
                    opencode.command(["opencode.cmd"], {}, {"model":model}, None)
            with self.assertRaises(ValueError):
                opencode.command(["opencode"], {"OPENCODE_CONFIG_CONTENT":"not-json"},
                                 {"native_permissions":{"mode":"edit"}}, None)
        with patch.object(opencode, "major", return_value=None), self.assertRaises(ValueError):
            opencode.command(["opencode"], {}, {"native_permissions":{"mode":"read-only"}}, None)
