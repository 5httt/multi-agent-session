"""Saved workflow/module assets survive chats and keep running snapshots immutable."""

import json
import sqlite3
import unittest

from backend.workbench import ApiError
from tests.test_framework import FrameworkFixture


def saved_graph():
    return dict(name="实现流程", nodes=[dict(id="start", kind="start"),
        dict(id="work", module="implement", agents=["gpt", "old_seat"], message_refs=[123]),
        dict(id="end", kind="end")], edges=[
        dict(id="a", source="start", outcome="next", target="work"),
        dict(id="b", source="work", outcome="completed", target="end")])


class WorkflowAssetTests(FrameworkFixture, unittest.TestCase):
    def call(self, method, path, data=None):
        return self.service.framework.route(method, path, data or {})[1]

    def create_template(self, **extra):
        return self.call("POST", "/api/workflows", dict(name="我的工作流", graph=saved_graph(), **extra))

    def assert_error(self, code, method, path, data=None):
        with self.assertRaises(ApiError) as caught:
            self.call(method, path, data)
        self.assertEqual(caught.exception.code, code)

    def test_builtin_templates_use_room_members_and_assignments(self):
        pid = self.service.snapshot(self.rid)["room"]["project_id"]
        rid = self.service.workbench.group_chats(pid, {})["id"]
        base = "/api/chats/" + rid
        preset = self.call("GET", "/api/workflows/discussion_implement")["graph"]

        def apply(revision, name="discussion_implement"):
            response = self.call("POST", base + "/workflow/apply", dict(workflow_id=name, revision=revision))
            self.assertFalse(response["unbound_nodes"])
            return {node["id"]: node for node in response["graph"]["nodes"]}

        nodes = apply(0)
        self.assertEqual(nodes["discussion"]["agents"], ["gemini", "gpt"])
        self.assertEqual(nodes["implement"]["agents"], ["gpt"])
        self.assertEqual(nodes["review"]["agents"], ["gemini"])
        self.assertNotIn("exclude_previous_writer", nodes["review"])
        self.call("PATCH", base + "/discussion", dict(order=["gpt"], assignments={"backend": "gemini", "review": "gpt"}))
        self.assertEqual(self.call("GET", base + "/workflow")["graph"]["nodes"], list(nodes.values()))
        nodes = apply(1)
        self.assertEqual(nodes["discussion"]["agents"], ["gpt"])
        self.assertEqual(nodes["implement"]["agents"], ["gemini"])
        self.assertEqual(nodes["review"]["agents"], ["gpt"])
        quick = apply(2, "quick_rework")
        self.assertEqual(quick["discussion"]["agents"], ["gpt"])
        self.assertEqual(quick["review"]["agents"], ["gpt"])
        for step in ("implement", "discussion_2"):
            self.assertEqual(quick[step]["agents"], ["gemini"])
        rid = self.service.workbench.group_chats(pid, dict(agent_ids=["gpt"]))["id"]
        base = "/api/chats/" + rid
        nodes = apply(0, "implement_review")
        self.assertEqual(nodes["review"]["agents"], ["gpt"])
        self.assertNotIn("exclude_previous_writer", nodes["review"])
        self.assertEqual(self.call("GET", "/api/workflows/discussion_implement")["graph"], preset)

    def run_quick_rework(self, *results):
        self.api("PATCH", "/discussion", dict(order=["gemini", "gpt"], assignments={"backend": "gpt", "review": "gemini"}))
        draft = self.api("POST", "/workflow/apply", dict(workflow_id="quick_rework", revision=0))
        self.assertFalse(draft["unbound_nodes"])
        script = iter(results)

        def reply(actor, role, prompt, native, *args, **kwargs):
            self.calls.append((actor, prompt))
            return "核查记录\n[[WORKFLOW_RESULT " + json.dumps(next(script)) + "]]", native or actor

        self.service.runner = reply
        run = self.api("POST", "/workflow/runs", dict(request_id="run-quick", revision=draft["revision"]))
        path = f'/workflow/runs/{run["id"]}'
        self.wait(lambda _: self.api("GET", path)["status"] != "running")
        return self.api("GET", path)

    def test_quick_review_chooses_one_path_and_publishes_a_final_report(self):
        agree = dict(outcome="agree", proposal_version=1)
        done = dict(outcome="completed")
        report = dict(reason="验收完成", evidence=["回归通过"], remaining=[], unverified=[])
        run = self.run_quick_rework(agree, agree, done,
            dict(outcome="changes_requested", handoff="修正空值处理"), done,
            dict(outcome="design_conflict", handoff="两种协议不兼容"), agree, done,
            dict(outcome="approved", completion=report))
        self.assertEqual(run["status"], "completed", run["error"])
        self.assertEqual([e["node_id"] for e in run["entries"]], [
            "discussion", "implement", "review", "implement", "review", "discussion_2", "implement", "review"])
        self.assertEqual([actor for actor, _ in self.calls],
                         ["gemini", "gpt", "gpt", "gemini", "gpt", "gemini", "gpt", "gpt", "gemini"])
        self.assertIn("修正空值处理", self.calls[4][1])
        self.assertIn("两种协议不兼容", self.calls[6][1])
        self.assertEqual(run["completion"]["reviews"], [dict(report, agent="gemini")])

    def test_quick_review_cannot_finish_without_evidence(self):
        agree = dict(outcome="agree", proposal_version=1)
        invalid = dict(outcome="approved", completion=dict(reason="完成", evidence=[], remaining=[], unverified=[]))
        run = self.run_quick_rework(agree, agree, dict(outcome="completed"), invalid, invalid)
        self.assertEqual(run["status"], "waiting_human")
        self.assertEqual(run["entries"][-1]["node_id"], "review")
        self.assertIn("证据", run["error"])
        self.assertFalse(run.get("completion"))

    def test_quick_review_pauses_if_the_decision_needs_user_input(self):
        agree = dict(outcome="agree", proposal_version=1)
        run = self.run_quick_rework(agree, agree, dict(outcome="completed"), dict(outcome="design_conflict"),
                                    dict(outcome="refine", proposal_version=1, proposal="需要确认兼容范围"))
        self.assertEqual(run["status"], "waiting_human")
        last = run["entries"][-1]
        self.assertEqual((last["node_id"], last["outcome"], last["round_no"]), ("discussion_2", "round_limit", 1))
        self.assertEqual(len(self.calls), 5)

    def test_old_template_preview_cannot_silently_replace_a_draft_with_new_routes(self):
        before = self.api("GET", "/workflow")
        for key in ("discussion_implement", "quick_rework"):
            self.assert_error(409, "POST", self.base + "/workflow/apply",
                              dict(workflow_id=key, workflow_revision=1, revision=before["revision"]))
            self.assertEqual(self.api("GET", "/workflow"), before)

    def test_workflow_crud_revision_and_builtin_protection(self):
        initial = self.call("GET", "/api/workflows")["workflows"]
        self.assertTrue(any(w["id"] == "implement_review" and w["builtin"] for w in initial))
        saved = self.create_template()
        self.assertTrue(saved["id"].startswith("wf_"))
        path = "/api/workflows/" + saved["id"]
        self.assertEqual(self.call("GET", path)["graph"], saved_graph())
        update = dict(name="修改后的中文名", graph=saved_graph(), revision=saved["revision"])
        updated = self.call("PUT", path, update)
        self.assertEqual(updated["revision"], 2)
        self.assert_error(409, "PUT", path, update)
        self.assert_error(400, "PUT", path, dict(update, revision=True))
        self.assertTrue(self.call("DELETE", path)["deleted"])
        self.assert_error(404, "GET", path)
        self.assert_error(403, "DELETE", "/api/workflows/implement_review")
        self.assert_error(403, "PUT", "/api/workflows/implement_review", update)

    def test_project_filter_and_cascade(self):
        with self.service.tx() as db:
            pid = self.service.find(db, self.rid)["project_id"]
            db.execute("INSERT INTO projects(id,name,path) VALUES(?,?,?)", ("other-project", "另一个", str(self.root / "other")))
        global_saved = self.create_template()
        local_saved = self.create_template(scope="project", project_id=pid)
        other_saved = self.create_template(scope="project", project_id="other-project")
        found = self.call("GET", "/api/workflows?project_id=" + pid)["workflows"]
        ids = {row["id"] for row in found}
        self.assertIn(global_saved["id"], ids)
        self.assertIn(local_saved["id"], ids)
        self.assertNotIn(other_saved["id"], ids)
        scoped = self.call("GET", "/api/workflows?scope=project&project_id=" + pid)["workflows"]
        self.assertEqual([row["id"] for row in scoped], [local_saved["id"]])
        self.assert_error(400, "GET", "/api/workflows?scope=unknown")
        with self.service.tx() as db:
            db.execute("DELETE FROM projects WHERE id='other-project'")
        self.assert_error(404, "GET", "/api/workflows/" + other_saved["id"])
        self.assertEqual(self.call("GET", "/api/workflows/" + global_saved["id"])["id"], global_saved["id"])

    def test_apply_rebinds_and_clears_room_message_refs(self):
        saved = self.create_template()
        result = self.api("POST", "/workflow/apply", dict(workflow_id=saved["id"], revision=0, workflow_revision=1))
        self.assertEqual(result["graph"]["nodes"][1]["agents"], ["gpt"])
        self.assertEqual(result["graph"]["nodes"][1]["message_refs"], [])
        self.assertEqual(result["graph"]["source_workflow_id"], saved["id"])
        self.assertEqual(result["unbound_nodes"], ["work"])
        self.assertEqual(result["cleared_message_refs"], ["work"])
        self.assertEqual(self.api("GET", "/workflow")["revision"], 1)
        self.assert_error(409, "POST", self.base + "/workflow/apply", dict(workflow_id=saved["id"], revision=0))
        self.assert_error(409, "POST", self.base + "/workflow/apply", dict(workflow_id=saved["id"], revision=1, workflow_revision=8))
        with self.service.tx() as db:
            db.execute("INSERT INTO projects(id,name,path) VALUES(?,?,?)", ("other", "外项目", str(self.root / "else")))
        other = self.create_template(scope="project", project_id="other")
        self.assert_error(403, "POST", self.base + "/workflow/apply", dict(workflow_id=other["id"], revision=1))

    def test_stage_review_module_labels_respect_overrides(self):
        module = dict(mode="review_panel", output_labels=dict(approved="整体验收通过"),
                      outputs=["approved", "changes_requested", "stage_passed", "design_conflict", "needs_human"])
        saved = self.call("POST", "/api/workflow-modules", dict(name="分阶段审查", module=module))
        self.assertEqual(saved["output_labels"], dict(approved="整体验收通过", changes_requested="打回修改",
                         stage_passed="阶段通过", design_conflict="方案分歧", needs_human="等待人工"))

    def test_module_crud_defaults_and_restore_revision(self):
        created = self.call("POST", "/api/workflow-modules", dict(name="我的自由步骤", module=dict(task="默认任务")))
        self.assertTrue(created["id"].startswith("mod_"))
        self.assertEqual(created["default_task"], "默认任务")
        self.assertEqual(created["output_labels"]["completed"], "完成后")
        self.assertFalse(created["builtin"])
        self.assertTrue(created["updated_at"])
        body = {k: v for k, v in created.items() if k not in ("id", "revision")}
        body["default_task"] = "新的默认任务"
        updated = self.call("PUT", "/api/workflow-modules/" + created["id"], dict(revision=1, module=body))
        self.assertEqual(updated["revision"], 2)
        self.assertTrue(self.call("DELETE", "/api/workflow-modules/" + created["id"])["deleted"])
        modules = {m["id"]: m for m in self.call("GET", "/api/workflow-modules")["modules"]}
        builtin = modules["implement"]
        body = {k: v for k, v in builtin.items() if k not in ("id", "revision")}
        body["name"] = "自定义实现"
        customized = self.call("PUT", "/api/workflow-modules/implement", dict(revision=1, module=body))
        self.assertTrue(customized["customized"])
        restored = self.call("DELETE", "/api/workflow-modules/implement")
        self.assertTrue(restored["restored"])
        self.assertEqual(restored["module"]["revision"], 3)
        self.assertFalse(restored["module"]["customized"])
        self.assert_error(409, "PUT", "/api/workflow-modules/implement", dict(revision=1, module=body))
        self.assert_error(400, "DELETE", "/api/workflow-modules/implement")

    def test_module_preserves_sequential_seat_order(self):
        seats = ["gemini", "gpt", "claude"]
        created = self.call("POST", "/api/workflow-modules", dict(name="接力", module=dict(mode="single", agents=seats)))
        self.assertEqual(created["agents"], seats)
        self.assertEqual(created["mode"], "single")

    def test_invalid_modules_rejected_before_persistence(self):
        invalid = [dict(mode="other"), dict(outputs=[]), dict(outputs=["x", "x"]),
            dict(pause_outputs=["absent"]), dict(max_rounds=True), dict(max_rounds=101),
            dict(permissions=dict(read=["../escape"])), dict(permissions=dict(write=["C:/escape"])),
            dict(permissions=dict(terminal="yes")), dict(agents="gpt"), dict(agents=["gpt", "gpt"]),
            dict(output_labels={"absent": "错误"}), dict(default_task=9), dict(kind="step"),
            dict(mode="human", agents=["gpt"]),
            dict(parameters=dict(temperature=True)), dict(parameters=dict(temperature=10**400)),
            dict(parameters=dict(max_tokens=-2)), dict(task=None), dict(unknown=1)]
        prior = self.call("GET", "/api/workflow-modules")["modules"]
        for body in invalid:
            with self.subTest(body=body):
                self.assert_error(400, "POST", "/api/workflow-modules", dict(name="坏模块", module=body))
        self.assertEqual(self.call("GET", "/api/workflow-modules")["modules"], prior)
        good = self.call("POST", "/api/workflow-modules", dict(name="分目录写入", module=dict(
            agents=[], permissions=dict(read=["."], write=["@frontend"], terminal=False))))
        self.assertEqual(good["permissions"]["write"], ["@frontend"])

    def test_apply_filters_inherited_removed_seats_and_human_gate(self):
        module = self.call("POST", "/api/workflow-modules", dict(name="默认席位", module=dict(agents=["claude"])))
        with self.service.tx() as db:
            db.execute("UPDATE chat_participants SET removed=1 WHERE room_id=? AND id='claude'", (self.rid,))
        value = saved_graph()
        value["nodes"][1] = dict(id="work", module=module["id"])
        value["nodes"].append(dict(id="human", module="approval"))
        saved = self.call("POST", "/api/workflows", dict(name="继承席位", graph=value))
        applied = self.api("POST", "/workflow/apply", dict(workflow_id=saved["id"], revision=0))
        self.assertEqual(applied["graph"]["nodes"][1]["agents"], [])
        self.assertEqual(applied["unbound_nodes"], ["work"])

    def test_legacy_module_migration_is_idempotent_and_catalog_survives_bad_labels(self):
        from backend.workflow_assets import migrate
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        with db:
            db.execute("CREATE TABLE projects(id TEXT PRIMARY KEY)")
            db.execute("CREATE TABLE workflow_modules(id TEXT PRIMARY KEY,revision INTEGER NOT NULL,body TEXT NOT NULL)")
            db.execute("INSERT INTO workflow_modules VALUES('legacy',3,?)", (json.dumps(dict(name="旧步骤")),))
            migrate(db)
            migrate(db)
            row = db.execute("SELECT revision,body,updated_at FROM workflow_modules WHERE id='legacy'").fetchone()
            self.assertEqual(row[:2], (3, json.dumps(dict(name="旧步骤"))))
            self.assertTrue(row[2])
        with self.service.tx() as db:
            db.execute("INSERT INTO workflow_modules(id,revision,body) VALUES('old',1,?)",
                       (json.dumps(dict(name="旧非法定义", outputs=[{}, "completed"], output_labels=None)),))
        catalog = self.call("GET", "/api/workflow-modules")["modules"]
        old = next(item for item in catalog if item["id"] == "old")
        self.assertEqual(old["output_labels"], dict(completed="完成后"))

    def test_asset_changes_do_not_change_waiting_run_snapshot(self):
        module = self.call("POST", "/api/workflow-modules", dict(name="确认", module=dict(mode="human")))
        value = dict(nodes=[dict(id="start", kind="start"), dict(id="gate", module=module["id"]), dict(id="end", kind="end")],
                     edges=[dict(id="a", source="start", outcome="next", target="gate"),
                            dict(id="b", source="gate", outcome="approved", target="end"),
                            dict(id="c", source="gate", outcome="rejected", target="end")])
        saved = self.call("POST", "/api/workflows", dict(name="待确认", graph=value))
        self.api("POST", "/workflow/apply", dict(workflow_id=saved["id"], revision=0))
        run = self.api("POST", "/workflow/runs", dict(request_id="asset-snapshot"))
        with self.service.tx() as db:
            before = db.execute("SELECT snapshot FROM workflow_runs WHERE id=?", (run["id"],)).fetchone()[0]
        self.call("DELETE", "/api/workflow-modules/" + module["id"])
        self.call("DELETE", "/api/workflows/" + saved["id"])
        with self.service.tx() as db:
            after = db.execute("SELECT snapshot FROM workflow_runs WHERE id=?", (run["id"],)).fetchone()[0]
        self.assertEqual(before, after)
        check = self.api("POST", "/workflow/validate", {})
        self.assertFalse(check["valid"])
        self.assertTrue(any(e["code"] == "missing_module" for e in check["errors"]))

    def test_http_library_and_chinese_module_creation(self):
        self.use_http()
        saved = self.api("POST", "/api/workflows", dict(name="网页保存", graph=saved_graph()))
        entries = self.api("GET", "/api/workflows?scope=global")["workflows"]
        self.assertIn(saved["id"], {row["id"] for row in entries})
        module = self.api("POST", "/api/workflow-modules", dict(name="中文步骤", module={}))
        self.assertEqual(module["name"], "中文步骤")
        self.assertTrue(self.api("DELETE", "/api/workflow-modules/" + module["id"])["deleted"])


if __name__ == "__main__":
    unittest.main()
