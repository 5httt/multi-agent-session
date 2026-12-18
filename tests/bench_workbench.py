"""Reproducible local read workloads. Run with python -B -m tests.bench_workbench."""

import json
from statistics import median
from time import perf_counter

from backend import framework, plan_history, room_context
from backend.projects import workspace_files
from tests.verify_web import WebFixture


def measure(service, action):
    samples = []
    queries = []
    with service.condition:
        service.db.set_trace_callback(queries.append)
        try:
            action()
        finally:
            service.db.set_trace_callback(None)
        for _ in range(7):
            start = perf_counter()
            action()
            samples.append((perf_counter() - start) * 1000)
    return dict(ms=round(median(samples), 3), statements=len(queries))


def benchmark(fixture):
    service, rid = fixture.service, fixture.rid
    pid = fixture.seed()
    root = service.workspace(rid)
    for n in range(30):
        folder = root / f"package-{n}"
        folder.mkdir()
        for i in range(50):
            (folder / f"module-{i}.py").write_text("x = 1\n" * 128, "utf8")
    with service.tx() as db:
        cursor = db.execute("SELECT max(id) FROM events WHERE room_id=?", (rid,)).fetchone()[0]
        db.executemany("INSERT INTO proposals(room_id,version,event_id,summary_text,sections,status) "
                       "VALUES(?,?,?,'示例','{}','approved')", [(rid, n, cursor) for n in range(1, 101)])
        other = db.execute("SELECT id FROM projects WHERE id!=? LIMIT 1", (pid,)).fetchone()[0]
        graph = json.dumps(dict(nodes=[dict(id=str(n), task="x" * 512) for n in range(20)], edges=[]))
        db.executemany("INSERT INTO workflow_templates(id,name,scope,project_id,graph) VALUES(?,?,'project',?,?)",
                       [(str(n), f"模板 {n}", pid if n < 40 else other, graph) for n in range(200)])
        other_room = db.execute("SELECT * FROM rooms WHERE project_id=? LIMIT 1", (other,)).fetchone()
        db.executemany("INSERT INTO runs(room_id,role,actor,status,source_id) VALUES(?,'direct','gpt','completed',1)",
                       [(other_room["id"],)] * 3000)
        snapshot = json.dumps(dict(graph={"edges": []}, nodes={"gate": dict(id="gate", mode="human", outputs=[])}, agents={}))
        wid = db.execute("INSERT INTO workflow_runs(room_id,request_id,revision,snapshot,status) "
                         "VALUES(?,'bench',1,?,'completed')", (other_room["id"], snapshot)).lastrowid
        db.executemany("INSERT INTO workflow_entries(workflow_run_id,node_id,status,members,inputs) "
                       "VALUES(?,'gate','completed','[]','[]')", [(wid,)] * 100)
        room = service.find(db, rid)
        turn = dict(actor="claude", role="debate", source_id=cursor, retry_of=None)
        graph = dict(nodes=[dict(id="start", kind="start")] +
                     [dict(id=f"step{i}", module="implement", agents=["gpt"]) for i in range(40)] +
                     [dict(id="end", kind="end")], edges=[])
        for i, (a, b) in enumerate(zip(graph["nodes"], graph["nodes"][1:])):
            graph["edges"].append(dict(id=f"e{i}", source=a["id"], target=b["id"], outcome="completed" if i else "next"))
    result = dict(
        pause_state=measure(service, lambda: framework.pause_state(db, other_room)),
        workflow_state=measure(service, lambda: service.workflows.state(db, other_room["id"], wid)),
        full_view=measure(service, lambda: service.framework.chat_view(rid, {})),
        tail_view=measure(service, lambda: service.framework.chat_view(rid, {"after": str(cursor)})),
        proposals=measure(service, lambda: framework.proposals(db, rid)),
        plan_history=measure(service, lambda: plan_history.history(db, room)),
        prompt=measure(service, lambda: room_context.build_prompt(db, turn, room)),
        workflow_compile=measure(service, lambda: service.workflows.compile(db, room, graph)),
        catalog=measure(service, lambda: service.framework.route("GET", "/api/workflows?project_id=" + pid, {})),
        file_state=measure(service, lambda: service.file_state(root)),
        search=measure(service, lambda: workspace_files.browse(service, rid, "files", {"q": "module-42"})),
    )
    return result


if __name__ == "__main__":
    fixture = WebFixture()
    try:
        fixture.setUp()
        print(json.dumps(benchmark(fixture), indent=2))
    finally:
        fixture.doCleanups()
