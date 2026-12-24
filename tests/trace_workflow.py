"""在临时工作台跟踪函数入口。例子见 python -m tests.trace_workflow WorkflowLab.test_retry -v。"""

import threading
import unittest

from backend.framework import Framework
from backend.workflows import Workflows
from tests import learn_workflow


WATCH = {fn.__code__ for fn in (
    Workflows.start, Workflows.launch, Workflows.enter, Workflows.enqueue, Workflows.claim,
    Framework.work, learn_workflow.WorkflowLab.run_turn, Workflows.finish, Workflows.decide,
    Workflows.begin_review, Workflows.advance, Workflows.failed, Workflows.wait_human, Workflows.action,
)}


def trace(frame, event, arg):
    if event != "call" or frame.f_code not in WATCH:
        return
    code = frame.f_code
    args = frame.f_locals
    fields = {k: args[k] for k in ("wid", "nid", "previous", "eid", "retry", "outcome", "actor", "role")
              if k in args}
    for name in ("row", "task", "run"):
        if name in args:
            row = args[name]
            fields.update(task=row["id"], seat=row["participant_id"], eid=row["workflow_entry_id"])
    if "entry" in args:
        fields["eid"] = args["entry"]["id"]
    if "vote" in args and args["vote"]:
        fields["edge"] = args["vote"].get("edge_id")
    if code is Workflows.action.__code__:
        fields["action"] = args["data"]["action"]
    worker = threading.current_thread().name
    thread = worker if worker.startswith("room-worker-") else "HTTP"
    module = frame.f_globals["__name__"].split(".")[-1]
    detail = " ".join(f"{k}={v}" for k, v in fields.items())
    print(f"TRACE {thread} {module}.py:{code.co_firstlineno} {code.co_qualname} {detail}", flush=True)


if __name__ == "__main__":
    previous = threading.getprofile()
    threading.setprofile(trace)
    try:
        unittest.main(module=learn_workflow)
    finally:
        threading.setprofile(previous)
