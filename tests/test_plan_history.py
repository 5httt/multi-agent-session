import json
import unittest
from urllib.error import HTTPError

from tests.test_framework import FrameworkFixture


class PlanHistoryTests(FrameworkFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.use_http()

    def test_group_versions_keep_frozen_edits_and_public_notes(self):
        self.api("PATCH", "/discussion", {"manual_approval": True, "max_rounds": 1})
        self.send("讨论接口")
        self.wait(lambda snap: snap["room"]["phase"] == "awaiting_approval")
        self.send("支持断点续传")
        with self.service.tx() as db:
            db.execute("INSERT INTO events(room_id,kind,actor,text,visibility,event_type,proposal_version) "
                       "VALUES(?, 'whisper','user','私聊附言','private','proposal_addendum',1)", (self.rid,))
        item = self.api("GET", "/plan-history")["plans"][0]
        self.assertEqual((item["source"], item["status"], item["version"]), ("discussion", "pending", 1))
        self.assertTrue(item["has_addendum"])
        self.assertNotIn("body", item)
        path = "/plan-history/" + item["id"]
        self.assertEqual(self.api("GET", path)["plan"]["addendum"], "支持断点续传")
        self.api("POST", "/proposals/1/approve", {"text": "最终实施说明", "start": False})
        final = self.api("GET", path)["plan"]
        self.assertEqual(final["status"], "approved")
        self.assertEqual(final["body"], "最终实施说明\n\n用户拍板附言\n支持断点续传")
        self.assertEqual(self.api("GET", "/plan-history")["plans"][0]["event_id"], final["event_id"])
        with self.service.tx() as db:
            db.execute("UPDATE events SET text=text || char(10) || '私聊附言' WHERE id=?", (final["event_id"],))
        self.assertEqual(self.api("GET", path)["plan"]["body"], final["body"])
        other = self.service.create()["id"]
        self.assertEqual(self.api("GET", "/api/chats/" + other + "/plan-history"), {"plans": []})
        with self.assertRaises(HTTPError) as error:
            self.api("GET", "/api/chats/" + other + path)
        self.assertEqual(error.exception.code, 404)

    def test_paused_consensus_and_manual_selection_keep_separate_run_ids(self):
        graph = dict(nodes=[dict(id="start",kind="start"),dict(id="end",kind="end"),
                            dict(id="talk",module="discussion",agents=["gpt"], task="步骤说明", max_rounds=2,
                                 outputs=["consensus","round_limit"], pause_outputs=["consensus"])],
                     edges=[dict(id="a",source="start",outcome="next",target="talk"),
                            dict(id="b",source="talk",outcome="round_limit",target="end")])
        self.api("PUT", "/workflow", {"revision": 0, "graph": graph})
        calls = []
        def reply(actor, role, prompt, native, *args, **kwargs):
            calls.append(actor)
            if len(calls) == 2:
                raise RuntimeError("fixture disconnect")
            value = ({"outcome":"refine","proposal_version":1,"proposal":"可选择的原文"} if len(calls)==1
                     else {"outcome":"agree","proposal_version":1})
            return f"公开意见\n[[WORKFLOW_RESULT {json.dumps(value)}]]", "native"
        self.service.runner = reply
        def start(**extra):
            run = self.api("POST","/workflow/runs", extra)
            self.wait(lambda snap: self.api("GET",f"/workflow/runs/{run['id']}")["status"] == "waiting_human")
            return self.api("GET",f"/workflow/runs/{run['id']}")
        run = start(request_id="one")
        self.assertFalse(self.api("GET","/plan-history")["plans"])
        self.api("POST", f"/workflow/runs/{run['id']}/actions",
                 dict(action="select", outcome="consensus", request_id="manual", entry_id=run["current_entry_id"]))
        older = self.api("GET","/plan-history")["plans"][0]
        self.assertEqual(older["decision_mode"], "manual")
        self.assertEqual(self.api("GET","/plan-history/"+older["id"])["plan"]["body"], "可选择的原文")
        again = start(request_id="two", restart_from=run["id"], entry_id=run["current_entry_id"])
        items = self.api("GET","/plan-history")["plans"]
        self.assertEqual([(p["run_id"],p["workflow_id"]) for p in items],
                         [(again["id"],run["workflow_id"]), (run["id"],run["workflow_id"])])
        self.assertEqual(items[0]["decision_mode"], "consensus")
        self.api("POST", f"/workflow/runs/{again['id']}/actions",
                 dict(action="select", outcome="round_limit", request_id="exit", entry_id=again["current_entry_id"]))
        self.assertEqual(self.api("GET","/plan-history")["plans"], items)

    def test_old_contracts_survive_a_later_discussion_and_share_no_duplicate(self):
        with self.service.tx() as db:
            first = db.execute("INSERT INTO events(room_id,kind,actor,text) VALUES(?,'contract','user','第一份')",
                               (self.rid,)).lastrowid
            run = db.execute("INSERT INTO runs(room_id,role,actor,status,source_id,marker) "
                             "VALUES(?,'synthesis','gemini','completed',?,'[[CONSENSUS]]')", (self.rid, first)).lastrowid
            second = db.execute("INSERT INTO events(room_id,kind,actor,text,run_id) VALUES(?,'message','gemini','第二份',?)",
                                (self.rid, run)).lastrowid
            db.execute("INSERT INTO runs(room_id,role,actor,status,source_id) VALUES(?,'backend','gpt','completed',?)",
                       (self.rid, second))
            third = db.execute("INSERT INTO events(room_id,kind,actor,text) VALUES(?,'contract','user','已登记')",
                               (self.rid,)).lastrowid
            db.execute("INSERT INTO proposals(room_id,version,event_id,cutoff,summary_text,status,contract_id) "
                       "VALUES(?,4,?,?,'已登记','approved',?)", (self.rid, third, third, third))
        plans = self.api("GET", "/plan-history")["plans"]
        self.assertEqual([item["id"] for item in plans], ["discussion-4", f"legacy-{second}", f"legacy-{first}"])
        self.assertEqual(self.api("GET", f"/plan-history/legacy-{second}")["plan"]["body"], "第二份")

    def test_rejected_and_superseded_drafts_and_private_question_visibility(self):
        with self.service.tx() as db:
            for version, status in enumerate(("rejected", "superseded", "pending"), 1):
                seq = db.execute("INSERT INTO events(room_id,kind,actor,text) VALUES(?,'message','gemini',?)",
                                 (self.rid, f"草稿 {version}")).lastrowid
                db.execute("INSERT INTO proposals(room_id,version,event_id,cutoff,summary_text,status,approval_text) "
                           "VALUES(?,?,?,?,?,?,?)",(self.rid, version,seq,seq,f"草稿 {version}",status,
                                                   "最新待拍板正文" if status=="pending" else None))
            question = db.execute("INSERT INTO events(room_id,kind,actor,text,visibility) "
                                  "VALUES(?,'whisper','gpt','私聊问题正文','private')",(self.rid,)).lastrowid
            db.execute("INSERT INTO events(room_id,kind,actor,text,event_type,proposal_version,refs) "
                       "VALUES(?,'note','user','公开补充','question_answer',3,?)",(self.rid,json.dumps([question])))
        items = self.api("GET", "/plan-history")["plans"]
        self.assertEqual([p["status"] for p in items],["pending","superseded","rejected"])
        plan = self.api("GET", "/plan-history/discussion-3")["plan"]
        self.assertEqual((plan["body_source"],plan["body"],plan["addendum"]),("approval_edit","最新待拍板正文","公开补充"))

    def test_workflow_consensus_is_per_entry_and_uses_the_voted_revision(self):
        graph = {"nodes": [{"id": "start", "kind": "start"}, {"id": "end", "kind": "end"},
                           {"id": "talk", "module": "discussion", "agents": ["gpt"], "task": "默认模块说明"},
                           {"id": "review", "module": "review", "agents": ["gemini"], "route_agent": "gemini"}],
                 "edges": [{"id": "a", "source": "start", "outcome": "next", "target": "talk"},
                           {"id": "b", "source": "talk", "outcome": "consensus", "target": "review"},
                           {"id": "c", "source": "review", "outcome": "approved", "target": "end"},
                           {"id": "d", "source": "review", "outcome": "changes_requested", "target": "talk", "loop": True}]}
        self.api("PUT", "/workflow", {"revision": 0, "graph": graph})
        calls = []
        def reply(actor, role, prompt, native, *args, **kwargs):
            calls.append(actor)
            n = len(calls)
            if actor == "gpt":
                value = {"outcome": "agree", "proposal_version": 2 if n == 2 else 1}
                if n == 1:
                    value = {"outcome": "refine", "proposal_version": 1, "proposal": "修订定稿原文"}
            else:
                value = {"outcome": "changes_requested" if n == 3 else "approved"}
                if value["outcome"] == "approved":
                    from tests.test_workflows import review_details
                    value["completion"] = review_details()
            return f"公开讨论第{n}次\n[[WORKFLOW_RESULT {json.dumps(value, ensure_ascii=False)}]]", native or "native"
        self.service.runner = reply
        run = self.api("POST", "/workflow/runs", {"request_id": "first"})
        self.wait(lambda snap: snap["room"]["phase"] == "done")
        listed = self.api("GET", "/plan-history")["plans"]
        self.assertEqual(len(listed), 2)
        self.assertEqual([(p["version"], p["run_id"]) for p in listed], [(1, run["id"]), (2, run["id"])])
        older, recent = [self.api("GET", "/plan-history/" + p["id"])["plan"] for p in reversed(listed)]
        self.assertEqual((older["body_source"], older["body"]), ("workflow_proposal", "修订定稿原文"))
        self.assertEqual((recent["body_source"], recent["body"]), ("discussion_record", "@gpt\n公开讨论第4次"))
        self.assertNotEqual(older["entry_id"], recent["entry_id"])
        other = self.service.create()["id"]
        with self.assertRaises(HTTPError) as error:
            self.api("GET", f"/api/chats/{other}/plan-history/{older['id']}")
        self.assertEqual(error.exception.code, 404)
