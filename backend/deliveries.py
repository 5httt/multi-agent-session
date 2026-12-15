"""Project the existing per-request receipts onto the seats responsible for each note."""

import json
import re


def workflow_inputs(db, entry, prior, seat, native, bind):
    """Keep handoff IDs and outcomes. Repeat full bodies only on a fresh session."""
    inputs = json.loads(entry["inputs"])
    if prior and inputs:
        unseen_workflow_inputs(db, inputs, entry, prior, seat, native, bind)
    # The full ballots stay in votes/events. Only the winning handoff belongs to the next task.
    for item in inputs:
        if item.get("text"):
            item["text"] = re.sub(r"(?m)^[ \t]*\[\[WORKFLOW_RESULT .*\]\][ \t\r]*$", "", item["text"]).strip()
    return inputs


def unseen_workflow_inputs(db, inputs, entry, prior, seat, native, bind):
    delivered = {r[0] for r in db.execute(
        "SELECT DISTINCT json_extract(i.value,'$.entry_id') FROM runs r "
        "JOIN workflow_entries w ON w.id=r.workflow_entry_id JOIN json_each(w.inputs) i "
        "WHERE w.workflow_run_id=? AND r.chat_id=? AND r.status='succeeded' "
        "AND json_extract(r.params,'$._discussion_native')=?",
        (entry["workflow_run_id"], bind, native))}
    for item in inputs:
        if item["entry_id"] in delivered:
            item.pop("text", None)
            continue
        # An upstream panel can include the recipient's own vote and peer
        # statements already shown to them in earlier discussion turns.
        if item["entry_id"] == prior["workflow_entry_id"]:
            votes = db.execute("SELECT votes FROM workflow_entries WHERE id=?", (item["entry_id"],)).fetchone()
            if votes and json.loads(votes[0]):
                peers = db.execute(
                    "SELECT e.id,e.actor,e.text FROM events e JOIN runs r ON r.id=e.run_id "
                    "WHERE r.workflow_entry_id=? AND r.status='succeeded' AND r.marker='workflow' AND e.event_type='workflow_result' "
                    "AND e.visibility='public' AND e.actor!=? AND e.id>? ORDER BY e.id",
                    (item["entry_id"], seat, prior["cutoff"]))
                item["text"] = "\n\n".join(f"@{a} [#{seq}]\n{body}" for seq, a, body in peers)


def bind_workflow_owner(db, flow, seq):
    """Pin a late requirement to the executing block before the next block is queued."""
    entry = db.execute("SELECT task_id,node_id FROM workflow_entries WHERE id=?",
                       (flow["current_entry_id"],)).fetchone()
    if not entry:
        return
    mode = json.loads(flow["snapshot"])["nodes"][entry["node_id"]]["mode"]
    if mode in ("round_robin", "human"):
        return  # A general discussion supplement goes to the next speaker.
    if mode == "worktree":
        owner = db.execute("SELECT max(id) FROM runs WHERE workflow_entry_id=?",
                           (flow["current_entry_id"],)).fetchone()[0]
    else:
        owner = entry["task_id"]
    db.execute("UPDATE events SET owner_run_id=? WHERE id=?", (owner, seq))


def _receipts(db, rid, floor, wid):
    result = {}
    for r in db.execute(
        "SELECT r.id,coalesce(r.participant_id,r.actor) seat,r.role,r.status,r.marker,w.node_id,j.value mid,"
        "json_extract(r.params,'$._original_seat') original FROM runs r "
        "LEFT JOIN workflow_entries w ON w.id=r.workflow_entry_id JOIN json_each(r.supplement_ids) j "
        "WHERE r.room_id=? AND r.invoked_ms IS NOT NULL AND r.visibility!='private' AND j.value>? "
        "AND w.workflow_run_id IS ? AND r.role IN ('backend','frontend','single','worktree','review') "
        "ORDER BY r.id", (rid, floor, wid)
    ):
        result.setdefault(r["mid"], []).append(r)
    return result


def _report(db, rid, floor, wid=None, nodes=None):
    notes = db.execute(
        "SELECT e.id,e.text,e.owner_run_id,e.targets,r.actor,r.role,r.source_id,w.node_id,w.members,"
        "r.advance_id FROM events e LEFT JOIN runs r ON r.id=e.owner_run_id "
        "LEFT JOIN workflow_entries w ON w.id=r.workflow_entry_id "
        "WHERE e.room_id=? AND e.id>? AND e.visibility!='private' AND "
        "e.event_type IN ('user_interjection','workflow_seat_note') AND (? IS NOT NULL OR e.event_type='user_interjection') "
        "ORDER BY e.id", (rid, floor, wid)
    ).fetchall()
    attempts = _receipts(db, rid, floor, wid) if notes else {}
    pending, deliveries = [], []
    for item in notes:
        targets = json.loads(item["targets"] or "[]")
        if item["actor"]:
            targets = [item["actor"]]
            if item["role"] == "worktree":
                targets = (json.loads(item["members"]) if wid else
                           [r[0] for r in db.execute("SELECT DISTINCT actor FROM runs WHERE room_id=? "
                            "AND role='worktree' AND source_id=?", (rid, item["source_id"]))])
        recipients = {}
        received = set()
        for r in attempts.get(item["id"], []):
            status = ("failed" if r["marker"] in ("invalid_result", "stale_review") else
                      "replied" if r["status"] in ("completed", "succeeded") else
                      "included" if r["status"] in ("running", "stopping", "waiting_user") else "failed")
            seat = r["seat"]
            responsible = not item["role"] or (item["role"] == r["role"] and item["node_id"] == r["node_id"])
            # A seat can occupy more than one block. Its review acknowledgement
            # must not supersede a pending write on the same native session.
            if not responsible and seat in targets and not item["advance_id"]:
                continue
            recipients[seat] = dict(seat=seat, run_id=r["id"], status=status)
            if status == "failed":
                continue
            if item["advance_id"] and r["id"] > item["owner_run_id"]:
                # An explicit skip hands the outstanding notes to the selected successor.
                received.update(targets)
            elif responsible:
                received.add(seat)
                if item["actor"] and r["original"]:
                    received.add(r["original"])
        missing = [pid for pid in targets if pid not in received]
        for seat in missing:
            recipients.setdefault(seat, dict(seat=seat, status="pending"))
        deliveries.append(dict(id=item["id"], targets=targets, recipients=list(recipients.values())))
        if missing or not targets and not received:
            nid = item["node_id"]
            if nodes and not nid and missing:
                nid = next((k for k, n in nodes.items() if missing[0] in n.get("agents", ())), None)
            pending.append(dict(id=item["id"], text=item["text"], owner_run_id=item["owner_run_id"],
                                targets=missing, node_id=nid))
    return dict(pending_supplements=pending, supplement_deliveries=deliveries)


def stage_report(db, room):
    if not room["contract_id"]:
        return dict(pending_supplements=[], supplement_deliveries=[])
    return _report(db, room["id"], room["contract_id"])


def workflow_report(db, run_id):
    run = db.execute("SELECT room_id,snapshot,current_entry_id FROM workflow_runs WHERE id=?", (run_id,)).fetchone()
    snap = json.loads(run["snapshot"])
    return dict(_report(db, run["room_id"], snap["input_cutoff"], run_id, snap["nodes"]),
                workflow_run_id=run_id, current_entry_id=run["current_entry_id"])


def workflow_pending(db, run_id):
    return workflow_report(db, run_id)["pending_supplements"]
