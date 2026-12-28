"""Canvas metadata and permission explanations preserve executable workflow semantics."""

import copy
import json
import unittest
import uuid

from backend.workbench import ApiError
from backend.workflows import graph_shape
from tests.test_framework import FrameworkFixture
from tests.test_workflows import graph, review_details


class GraphMetadataTests(unittest.TestCase):
    def test_geometry_and_display_fields_round_trip_without_changing_routing(self):
        value = graph()
        value.update(name="实现与审查", source_workflow_id="wf_example",
                     viewport=dict(x=-120.5, y=300, zoom=0.5))
        value["nodes"][1].update(name="页面实现", position=dict(x=600, y=20), size=dict(w=280, h=160))
        value["edges"][1].update(label="完成后审查", source_handle="right", target_handle="left",
                                  waypoints=[dict(x=900, y=100), dict(x=980, y=100)])
        original = copy.deepcopy(value)
        self.assertEqual(graph_shape(value), original)
        self.assertEqual(value, original)
        self.assertEqual(graph_shape(graph()), graph())

    def test_invalid_geometry_is_rejected_before_saving(self):
        cases = [
            ("graph", "viewport", dict(x=0, y=0, zoom=0)),
            ("graph", "viewport", dict(x=True, y=0, zoom=1)),
            ("graph", "viewport", dict(x=0, y="0", zoom=1)),
            ("graph", "viewport", dict(x=0, y=0)),
            ("node", "position", dict(x=False, y=0)),
            ("node", "position", dict(x=10 ** 400, y=0)),
            ("node", "position", dict(x=float("inf"), y=0)),
            ("node", "position", dict(x=0, y=float("nan"))),
            ("node", "size", dict(w=0, h=20)),
            ("node", "size", dict(w=20, h=True)),
            ("edge", "source_handle", "middle"),
            ("edge", "target_handle", 1),
            ("edge", "waypoints", [dict(x=0, y=0)] * 9),
            ("edge", "waypoints", [dict(x=0)]),
            ("edge", "waypoints", "0,0"),
        ]
        for target, field, invalid in cases:
            with self.subTest(target=target, field=field, invalid=invalid):
                value = graph()
                item = value if target == "graph" else value["nodes"][1] if target == "node" else value["edges"][1]
                item[field] = invalid
                with self.assertRaises(ApiError) as caught:
                    graph_shape(value)
                self.assertEqual(caught.exception.code, 400)

    def test_invalid_human_names_and_source_ids_are_rejected(self):
        cases = [("graph", "name", ""), ("graph", "name", "名" * 81),
                 ("graph", "source_workflow_id", "bad/path"), ("graph", "source_workflow_id", 3),
                 ("node", "name", ""), ("node", "name", "名" * 61), ("node", "name", []),
                 ("edge", "label", "名" * 41), ("edge", "label", 5)]
        for target, field, invalid in cases:
            with self.subTest(target=target, field=field, invalid=invalid):
                value = graph()
                item = value if target == "graph" else value["nodes"][1] if target == "node" else value["edges"][1]
                item[field] = invalid
                with self.assertRaises(ApiError) as caught:
                    graph_shape(value)
                self.assertEqual(caught.exception.code, 400)


class WorkflowMetadataTests(FrameworkFixture, unittest.TestCase):
    def run_turn(self, actor, role, prompt, native, cwd, callback, cancel, **options):
        self.calls.append((actor, role, prompt, native))
        outcome = "completed" if role == "single" else "approved"
        value = dict(outcome=outcome)
        if outcome == "approved":
            value["completion"] = review_details()
        return "验证证据\n[[WORKFLOW_RESULT " + json.dumps(value) + "]]", native or str(uuid.uuid4())

    def full_api(self, method, path, data=None):
        return self.service.framework.route(method, path, data or {})[1]

    def save(self, value):
        prior = self.api("GET", "/workflow")
        return self.api("PUT", "/workflow", dict(revision=prior["revision"], graph=value))

    def compile(self, value):
        with self.service.tx() as db:
            return self.service.workflows.compile(db, self.service.find(db, self.rid), value)

    def implement_graph(self):
        value = graph()
        value["nodes"][1]["module"] = "implement"
        value["nodes"][1].pop("permissions")
        return value

    def set_policy(self, layer, permission):
        with self.service.tx() as db:
            owner = self.service.find(db, self.rid)["project_id"] if layer == "projects" else "gpt"
        return self.full_api("PUT", f"/api/{layer}/{owner}/workflow-policy",
                             dict(permissions=permission, aliases={}))

    def test_display_metadata_saved_over_http_and_not_used_for_routing(self):
        self.use_http()
        value = graph()
        value.update(name="回归流程", viewport=dict(x=100, y=-50, zoom=1.25))
        value["nodes"][1]["name"] = "页面实现"
        value["edges"][1].update(label="送审", source_handle="bottom", target_handle="top",
                                  waypoints=[dict(x=300, y=400)])
        self.assertEqual(self.save(value)["graph"], value)
        self.assertTrue(self.api("POST", "/workflow/validate", {})["valid"])
        run = self.api("POST", "/workflow/runs", dict(request_id=uuid.uuid4().hex))
        self.wait(lambda _: self.api("GET", f'/workflow/runs/{run["id"]}')["status"] == "completed")
        state = self.api("GET", f'/workflow/runs/{run["id"]}')
        self.assertEqual(state["graph"], value)
        self.assertEqual([e["node_id"] for e in state["entries"]], ["write", "review"])
        self.assertEqual(state["entries"][0]["node_name"], "页面实现")
        self.assertEqual(state["entries"][0]["outcome_label"], "送审")
        self.assertEqual(state["entries"][1]["outcome_label"], "通过")

    def test_name_fallback_and_default_task_respect_explicit_node_overrides(self):
        module = dict(name="可复用实现", mode="single", agents=[], prompt="模块说明",
                      default_task="模块默认任务", outputs=["completed"], output_labels=dict(completed="实现完成"),
                      permissions=dict(read=["."], write=["src"], terminal=False))
        self.full_api("PUT", "/api/workflow-modules/custom_step", dict(revision=0, module=module))
        value = graph()
        value["nodes"][1].update(module="custom_step")
        value["nodes"][1].pop("task")
        check, snapshot = self.compile(value)
        self.assertTrue(check["valid"], check["errors"])
        self.assertEqual(snapshot["nodes"]["write"]["name"], "可复用实现")
        self.assertEqual(snapshot["nodes"]["write"]["task"], "模块默认任务")
        value["nodes"][1].update(name="本节点名称", task="")
        _, snapshot = self.compile(value)
        self.assertEqual(snapshot["nodes"]["write"]["name"], "本节点名称")
        self.assertEqual(snapshot["nodes"]["write"]["task"], "")
        value["nodes"][1].pop("module")
        value["nodes"][1].pop("name")
        _, snapshot = self.compile(value)
        self.assertEqual(snapshot["nodes"]["write"]["name"], "write")

    def test_node_can_override_or_clear_a_module_reviewer(self):
        module = dict(name="复用审查", mode="review_panel", route_agent="gemini")
        self.full_api("PUT", "/api/workflow-modules/custom_review", dict(revision=0, module=module))
        value = graph()
        panel = value["nodes"][2]
        panel.update(module="custom_review", agents=["gpt", "claude"])
        for override, expected in (({}, "gemini"), (dict(route_agent="claude"), "claude"),
                                   (dict(route_agent=None), "gpt")):
            with self.subTest(override=override):
                panel.update(override)
                check, snapshot = self.compile(value)
                self.assertTrue(check["valid"], check["errors"])
                self.assertEqual(snapshot["nodes"]["review"]["route_agent"], expected)
                self.assertEqual(snapshot["graph"], value)

    def test_running_names_labels_and_tasks_stay_frozen_after_module_update(self):
        module = dict(name="原实现名称", mode="single", agents=[], prompt="原说明", default_task="原任务正文",
                      outputs=["completed"], output_labels=dict(completed="原完成文案"),
                      permissions=dict(read=["."], write=["src"], terminal=False))
        saved = self.full_api("PUT", "/api/workflow-modules/frozen_step", dict(revision=0, module=module))
        value = graph()
        value["nodes"][1].update(module="frozen_step")
        value["nodes"][1].pop("task")
        value["nodes"].insert(1, dict(id="gate", module="approval", name="开始确认"))
        value["edges"][0]["target"] = "gate"
        value["edges"] += [dict(id="go", source="gate", outcome="approved", target="write"),
                           dict(id="cancel", source="gate", outcome="rejected", target="end")]
        self.save(value)
        run = self.api("POST", "/workflow/runs", dict(request_id=uuid.uuid4().hex))
        self.assertEqual(run["status"], "waiting_human")
        changed = dict(module, name="新实现名称", default_task="新任务正文", output_labels=dict(completed="新完成文案"))
        self.full_api("PUT", "/api/workflow-modules/frozen_step", dict(revision=saved["revision"], module=changed))
        self.api("POST", f'/workflow/runs/{run["id"]}/actions', dict(request_id=uuid.uuid4().hex,
                 entry_id=run["current_entry_id"], action="select", outcome="approved"))
        self.wait(lambda _: self.api("GET", f'/workflow/runs/{run["id"]}')["status"] == "completed")
        state = self.api("GET", f'/workflow/runs/{run["id"]}')
        entry = next(e for e in state["entries"] if e["node_id"] == "write")
        self.assertEqual(entry["node_name"], "原实现名称")
        self.assertEqual(entry["outcome_label"], "原完成文案")
        self.assertIn("原任务正文", self.calls[0][2])
        self.assertNotIn("新任务正文", self.calls[0][2])
        with self.service.tx() as db:
            texts = [row[0] for row in db.execute("SELECT text FROM events WHERE room_id=? AND event_type='workflow_status'",
                                                (self.rid,))]
        self.assertTrue(any("原实现名称" in text for text in texts), texts)
        self.assertTrue(any("原完成文案" in text for text in texts), texts)
        self.assertFalse(any("新实现名称" in text for text in texts), texts)

    def test_generic_implementation_needs_no_alias_and_reports_effective_access(self):
        check, _ = self.compile(self.implement_graph())
        self.assertTrue(check["valid"], check["errors"])
        effective = check["effective"]["write"]["gpt"]
        self.assertIsNone(effective["permissions"])
        self.assertEqual(effective["access_level"], "native")
        self.assertEqual(effective["restricted_by"], [])

    def test_custom_outputs_drop_inherited_labels_but_reject_invalid_explicit_labels(self):
        value = self.implement_graph()
        value["nodes"][1]["outputs"] = ["accept", "revise"]
        value["edges"][1]["outcome"] = "accept"
        value["edges"].append(dict(id="revise", source="write", outcome="revise", target="end"))
        check, snapshot = self.compile(value)
        self.assertTrue(check["valid"], check["errors"])
        self.assertEqual(set(snapshot["nodes"]["write"]["output_labels"]), {"accept", "revise"})
        value["nodes"][1]["output_labels"] = dict(accept="接受", revise="修订", completed="错误旧出口")
        check, _ = self.compile(value)
        self.assertFalse(check["valid"])
        self.assertTrue(any(e.get("node_id") == "write" and "output_labels" in e["message"]
                            for e in check["errors"]), check)

    def test_single_edge_defaults_only_in_compiled_snapshot_and_executes(self):
        value = self.implement_graph()
        value["edges"][1].pop("outcome")
        self.assertEqual(self.save(value)["graph"], value)
        check, snapshot = self.compile(value)
        self.assertTrue(check["valid"], check["errors"])
        self.assertEqual(snapshot["graph"]["edges"][1]["outcome"], "completed")
        self.assertNotIn("outcome", value["edges"][1])
        self.assertNotIn("outcome", self.api("GET", "/workflow")["graph"]["edges"][1])
        run = self.api("POST", "/workflow/runs", dict(request_id=uuid.uuid4().hex))
        self.wait(lambda _: self.api("GET", f'/workflow/runs/{run["id"]}')["status"] == "completed")
        state = self.api("GET", f'/workflow/runs/{run["id"]}')
        self.assertEqual([entry["outcome"] for entry in state["entries"]], ["completed", "approved"])
        value["nodes"][1].update(outputs=["accept"], output_labels={})
        check, _ = self.compile(value)
        self.assertFalse(check["valid"])
        self.assertTrue(any(e.get("edge_id") == "b" for e in check["errors"]), check)

    def test_missing_binding_module_and_alias_have_actionable_codes(self):
        cases = [("agents", [], "missing_agent"), ("agents", ["other-room-seat"], "missing_agent"),
                 ("module", "deleted-module", "missing_module")]
        for field, invalid, code in cases:
            with self.subTest(field=field, invalid=invalid):
                value = graph()
                value["nodes"][1][field] = invalid
                check, _ = self.compile(value)
                self.assertFalse(check["valid"])
                self.assertTrue(any(e["code"] == code and e.get("node_id") == "write" for e in check["errors"]), check)
        value = graph()
        value["nodes"][1].pop("permissions")
        check, _ = self.compile(value)
        self.assertTrue(check["valid"], check["errors"])

    def test_legacy_project_agent_node_and_seat_limits_do_not_override_native_settings(self):
        self.set_policy("projects", dict(read=[], write=[], terminal=False))
        self.set_policy("agents", dict(read=["src"], write=["src"], terminal=False))
        self.api("PATCH", "/participants/gpt", dict(overrides=dict(permissions="read_only")))
        value = self.implement_graph()
        value["nodes"][1].update(permissions=dict(read=["unknown"], write=["@missing"], terminal=True),
                                  agent_overrides={"gpt": {"permissions": {"write": []}}})
        self.save(value)
        check = self.api("POST", "/workflow/validate")
        self.assertTrue(check["valid"], check["errors"])
        for node in check["effective"].values():
            for seat in node.values():
                self.assertEqual(seat["access_level"], "native")
                self.assertEqual(seat["restricted_by"], [])
                self.assertIsNone(seat["permissions"])
        self.assertIsNone(check["node_permissions"]["write"])
        self.assertFalse(any(w["code"] == "terminal_withheld" for w in check["warnings"]))


if __name__ == "__main__":
    unittest.main()
