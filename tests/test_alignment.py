import threading
import unittest
from unittest.mock import patch

from backend import room_app
from tests.test_framework import FrameworkFixture


class AlignmentTests(FrameworkFixture, unittest.TestCase):
    def skills(self):
        folder = self.service.workspace(self.rid) / ".agents" / "skills"
        for name in ("alpha", "beta"):
            file = folder / name / "SKILL.md"
            file.parent.mkdir(parents=True)
            file.write_text(f"---\nname: {name}\ndescription: Example\n---\nUse instruction {name}.", "utf8")
        catalog = self.api("GET", "/skills")["skills"]
        return {s["name"]: s["skill_id"] for s in catalog if s["source"] == "project"}

    def align(self):
        return self.api("GET", "/stage-actions")["alignment"]

    def question(self):
        snap = self.wait(lambda s: any(r["status"] == "waiting_user" for r in s["runs"]))
        return next(e for e in snap["events"] if e["event_type"] == "agent_question")

    def test_questions_in_discussion_and_skip(self):
        self.join = threading.Event()
        self.addCleanup(self.join.set)
        self.api("PATCH", "/discussion", dict(order=["gemini"], manual_approval=True, max_rounds=1))
        def runner(actor, role, *args, **opts):
            if role == "alignment":
                return "影响导出格式：需要哪种格式？\n[[ASK_USER]]", None
            return self.run_turn(actor, role, *args, **opts)
        self.service.runner = runner
        self.send("导出记录")
        self.api("POST", "/alignment", self.align())
        q = self.question()
        self.send("标题保持中文")
        self.join.set()
        self.wait(lambda s: any(r["role"] == "idea" and r["status"] == "completed" for r in s["runs"]))
        self.assertEqual(self.service.snapshot(self.rid)["room"]["phase"], "discussing")
        action, = self.api("GET", "/stage-actions")["actions"]
        self.api("POST", "/advance", action)
        path = f"/participants/claude/questions/{q['id']}/answer"
        with self.assertRaises(room_app.ApiError) as stale:
            self.api("POST", path, {"text": "CSV"})
        self.assertEqual(stale.exception.code, 409)
        self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        self.assertEqual(sum(r["role"] == "alignment" for r in self.service.snapshot(self.rid)["runs"]), 1)

    def test_classic_discussion_holds_summary_until_answer(self):
        ids = self.skills()
        self.api("PATCH", "/discussion", dict(skill_injections=[
            dict(skill_id=ids["alpha"], seats=["gemini"], stages=["summary"])]))
        self.assertFalse(self.api("GET", "/discussion")["configured"])
        entered, release = threading.Event(), threading.Event()
        calls = []
        def runner(actor, role, prompt, native, cwd, callback, cancel, **opts):
            calls.append((role, prompt))
            if role == "intake":
                entered.set()
                release.wait(4)
                return "开始讨论\n[[PLAN_READY]]", None
            if role == "alignment" and "中文列名" not in prompt:
                return "选择列名语言？\n[[ASK_USER]]", None
            return ("已完成" if role != "synthesis" else "已汇总"), None
        self.service.runner = runner
        self.service.post(self.rid, {"text": "导出配置", "client_id": "initial"})
        try:
            self.assertTrue(entered.wait(5), self.service.snapshot(self.rid)["runs"])
            self.api("POST", "/alignment", self.align())
            q = self.question()
        finally:
            release.set()
        self.wait(lambda s: any(r["role"] == "debate" and r["status"] == "queued" for r in s["runs"]))
        self.assertEqual(self.service.snapshot(self.rid)["room"]["phase"], "intake")
        self.api("POST", f"/participants/claude/questions/{q['id']}/answer", {"text": "中文列名"})
        snap = self.wait(lambda s: any(r["role"] == "synthesis" and r["status"] == "completed" for r in s["runs"]))
        prompt, = [p for role, p in calls if role == "synthesis"]
        self.assertIn("中文列名", prompt)
        self.assertIn(ids["alpha"], prompt)
        self.assertNotIn("Use instruction alpha.", prompt)
        self.assertEqual(snap["runs"][-1]["injected_skill_ids"], [ids["alpha"]])

    def test_scope_matrix_validation_and_receipts(self):
        ids = self.skills()
        a = dict(skill_id=ids["alpha"], seats=[], stages=[])
        b = dict(skill_id=ids["beta"], seats=["gpt"], stages=["backend"])
        rules = [a, b, dict(a, seats=["gpt"])]
        self.api("PATCH", "/discussion", dict(skill_injections=rules, order=["gemini","gpt"],
                 manual_approval=True, max_rounds=1, steps=[
                     dict(role="backend", seat="gpt"), dict(role="backend", seat="claude")]))
        for invalid in (dict(b, seats=["missing"]), dict(b, stages=["x"]), dict(b, skill_id="../x")):
            with self.assertRaises(room_app.ApiError) as bad:
                self.api("PATCH", "/discussion", {"skill_injections": [invalid]})
            self.assertEqual(bad.exception.code, 400)
        self.assertEqual(self.api("GET", "/discussion")["skill_injections"], rules)
        self.send("实现导出")
        self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        with patch.object(self.service.framework, "native_settings", side_effect=ValueError("预检失败")):
            self.api("POST", "/proposals/1/approve", {"start": True})
            failed = self.wait(lambda s: s["room"]["phase"] == "paused")["runs"][-1]
        self.assertEqual(failed["injected_skill_ids"], [])
        self.api("POST", "/participants/gpt/retry", {"run_id": failed["id"]})
        snap = self.wait(lambda s: s["room"]["phase"] == "done")
        for seat, role in (("gpt","critique"), ("gpt","backend"), ("claude","backend")):
            prompt, = [p for actor, r, p, _ in self.calls if (actor,r) == (seat,role)]
            self.assertEqual(prompt.count(ids["alpha"]), 1)
            both = (seat,role) == ("gpt","backend")
            self.assertEqual(prompt.count(ids["beta"]), int(both))
            run, = [r for r in snap["runs"] if (r["participant_id"],r["role"],r["status"]) == (seat,role,"completed")]
            self.assertEqual(run["injected_skill_ids"], [ids["alpha"], ids["beta"]] if both else [ids["alpha"]])

    def test_same_name_skills_from_two_sources(self):
        import os
        from pathlib import Path

        home = self.root.resolve() / "codex-home"
        self.enterContext(patch.dict(os.environ, {"CODEX_HOME": str(home)}))
        project = self.service.workspace(self.rid) / ".codex"
        for base, text in ((home, "Local-only instruction"), (project, "Project-only instruction")):
            file = base / "skills/shared/SKILL.md"
            file.parent.mkdir(parents=True)
            file.write_text(text, "utf8")
        both = [s for s in self.api("GET", "/skills")["skills"]
                if s["name"] == "shared" and Path(s["path"]).parent.parent in (home, project)]
        self.assertEqual({s["source"] for s in both}, {"local", "project"})
        rules = [dict(skill_id=s["skill_id"], seats=["gpt"], stages=["direct"]) for s in both]
        self.api("PATCH", "/discussion", {"skill_injections": rules})
        self.send("@gpt 校对")
        run = self.wait(lambda s: s["runs"][-1]["status"] == "completed")["runs"][-1]
        self.assertEqual(run["injected_skill_ids"], [r["skill_id"] for r in rules])
        prompt = self.calls[-1][2]
        for item in both:
            self.assertEqual(prompt.count(item["path"]), 1)
        for text in ("Local-only instruction", "Project-only instruction"):
            self.assertNotIn(text, prompt)

    def test_proposal_alignment_and_review_skill(self):
        self.use_http()
        ids = self.skills()
        self.api("PATCH", "/discussion", dict(order=["gemini"], manual_approval=True, max_rounds=1,
                 skill_injections=[dict(skill_id=ids["alpha"], seats=[], stages=[]),
                                  dict(skill_id=ids["beta"], seats=["claude"], stages=["review"])]))
        prompts = []
        def runner(actor, role, prompt, *args, **opts):
            if role == "alignment":
                self.assertEqual(actor, "claude")
                prompts.append(prompt)
                return ("影响输出格式：列名用哪种语言？\n[[ASK_USER]]" if len(prompts) == 1 else "已对齐"), None
            return self.run_turn(actor, role, prompt, *args, **opts)
        self.service.runner = runner
        self.send("导出附件")
        self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        self.send("采用 UTF-8")
        proposal, = self.api("GET", "/proposals")["proposals"]
        action = self.align()
        first = self.api("POST", "/alignment", action)
        self.assertEqual(first, self.api("POST", "/alignment", action))
        q = self.question()
        self.assertIn(proposal["summary_text"], prompts[0])
        self.assertIn("采用 UTF-8", prompts[0])
        self.assertIn(ids["alpha"], prompts[0])
        self.assertNotIn(ids["beta"], prompts[0])
        self.send("保留标题")
        route = f"/participants/claude/questions/{q['id']}/answer"
        answer = {"text": "列名使用中文"}
        seq = self.api("POST", route, answer)["seq"]
        self.assertEqual(self.api("POST", route, answer)["seq"], seq)
        snap = self.wait(lambda s: s["runs"][-1]["role"] == "alignment" and s["runs"][-1]["status"] == "completed")
        self.assertEqual(len(prompts), 2)
        self.assertIn(answer["text"], prompts[1])
        self.assertEqual(snap["room"]["phase"], "awaiting_approval")
        self.assertFalse(any(r["role"] in ("backend","frontend") for r in snap["runs"]))
        updated, = self.api("GET", "/proposals")["proposals"]
        self.assertEqual(updated["version"], proposal["version"])
        self.assertIn(f"#{q['id']}", updated["user_addendum"])
        self.assertIn(answer["text"], updated["user_addendum"])
        self.api("POST", "/proposals/1/approve", {"start": True})
        snap = self.wait(lambda s: s["room"]["phase"] == "done")
        self.assertIn(answer["text"], next(p for _,r,p,_ in self.calls if r == "backend"))
        review = next(p for _,r,p,_ in self.calls if r == "review")
        self.assertIn(ids["alpha"], review)
        self.assertIn(ids["beta"], review)
        self.assertEqual(snap["runs"][-1]["injected_skill_ids"], [ids["alpha"], ids["beta"]])
