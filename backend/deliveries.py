"""Project the existing per-request receipts onto the seats responsible for each note."""

import json
import re


def workflow_statement(text, known_proposal=""):
    """Forward the public argument and vote, without copying another seat's control line."""
    body, _, marker = text.rstrip().rpartition("\n")
    if not marker.startswith("[[WORKFLOW_RESULT "):
        return text
    try:
        vote, _ = json.JSONDecoder().raw_decode(marker.removeprefix("[[WORKFLOW_RESULT "))
    except ValueError:
        return text
    if not isinstance(vote, dict):
        return text
    summary = " · ".join(str(vote[k]) for k in ("outcome", "edge_id") if vote.get(k))
    lines = [body.strip(), summary]
    for key in ("reason", "handoff", "proposal"):
        value = vote.get(key)
        if key == "proposal" and (vote.get("outcome") != "refine" or
                                  isinstance(value, str) and value in known_proposal):
            continue
        if isinstance(value, str) and value and value not in body and value not in lines:
            lines.append(value)
    detail = vote.get("completion")
    if isinstance(detail, dict):
        for key, label in (("reason", "依据"), ("evidence", "验证"), ("remaining", "遗留"), ("unverified", "未验证")):
            values = detail.get(key)
            for value in values if isinstance(values, list) else [values]:
                if isinstance(value, str) and value and value not in body and value not in lines:
                    lines.append(f"{label}：{value}")
    return "\n".join(filter(None, lines))


def workflow_inputs(db, entry, prior, seat, native, bind, routes):
    """Keep handoff IDs and outcomes. Repeat full bodies only on a fresh session."""
    inputs = json.loads(entry["inputs"])
    if prior and inputs:
        unseen_workflow_inputs(db, inputs, entry, seat, native, bind, routes)
    # The full ballots stay in votes/events. Only the winning handoff belongs to the next task.
    for item in inputs:
        if item.get("text"):
            item["text"] = re.sub(r"(?m)^[ \t]*\[\[WORKFLOW_RESULT .*\]\][ \t\r]*$", "", item["text"]).strip()
        if item.get("handoff") and item.get("route_reason") == item["handoff"]:
            item.pop("route_reason")
    return inputs


def unseen_workflow_inputs(db, inputs, entry, seat, native, bind, routes):
    # A seat may be asked for its own result several blocks later. Use the last
    # confirmed cursor in that block, not the cursor of an unrelated later task.
    delivered, visited = set(), {}
    for eid, cutoff, ref in db.execute(
        "WITH visits AS (SELECT w.id,max(r.cutoff) AS cutoff FROM runs r "
        "JOIN workflow_entries w ON w.id=r.workflow_entry_id "
        "WHERE w.workflow_run_id=? AND r.chat_id=? AND r.participant_id=? AND r.status='succeeded' "
        "AND r.marker='workflow' AND json_extract(r.params,'$._discussion_native')=? "
        "AND json_extract(r.params,'$._discussion_route') IN (?,?) GROUP BY w.id) "
        "SELECT v.id,v.cutoff,json_extract(i.value,'$.entry_id') FROM visits v "
        "JOIN workflow_entries w ON w.id=v.id LEFT JOIN json_each(w.inputs) i",
        (entry["workflow_run_id"], bind, seat, native, *routes)):
        visited[eid] = cutoff
        if ref is not None:
            delivered.add(ref)
    pending = {}
    for item in inputs:
        eid = item["entry_id"]
        if eid in delivered:
            item.pop("text", None)
            item.pop("proposal", None)
        elif eid in visited:
            item.pop("proposal", None)
            pending[eid] = visited[eid]
    if not pending:
        return
    # Empty panels mean the recipient has seen every vote. Non-voting blocks
    # keep their original text. Only the selected handoff crosses blocks.
    bodies = {}
    for eid, seq, author, body in db.execute(
        "SELECT w.id,e.id,e.actor,e.text FROM json_each(?) c "
        "JOIN workflow_entries w ON w.id=CAST(c.key AS INTEGER) "
        "LEFT JOIN runs r ON r.workflow_entry_id=w.id AND r.status='succeeded' AND r.marker='workflow' "
        "LEFT JOIN events e ON e.run_id=r.id AND e.kind='message' AND e.event_type='workflow_result' "
        "AND e.visibility='public' AND e.actor!=? AND e.id>c.value "
        "WHERE w.workflow_run_id=? AND json_array_length(w.votes)>0 ORDER BY w.id,e.id",
        (json.dumps(pending), seat, entry["workflow_run_id"])):
        lines = bodies.setdefault(eid, [])
        if seq is not None:
            lines.append(f"@{author} [#{seq}]\n{body}")
    for item in inputs:
        if item["entry_id"] in bodies:
            item["text"] = "\n\n".join(bodies[item["entry_id"]])


def _replacements(db, rid, floor):
    """Preview the same latest-only selection for a paused room and its next dispatch."""
    notes = db.execute(
        "SELECT id,text,attachments,refs FROM events WHERE room_id=? AND id>? AND event_type='user_interjection' "
        "AND visibility='public' AND superseded_by IS NULL AND coalesce(targets,'[]')='[]' ORDER BY id",
        (rid, floor)).fetchall()
    if len(notes) < 2:
        return []
    # Protect accepted work and active parallel turns. An interrupted or invalid
    # result is not a receipt, even if that attempt had already sent its prompt.
    # Direct questions and side tasks see history without accepting team work.
    accepted = {}
    for seq, run_id, retry, cutoff, status in db.execute(
        "SELECT j.value,r.id,r.retry_of,r.cutoff,r.status FROM runs r JOIN json_each(r.supplement_ids) j "
        "WHERE r.room_id=? AND r.visibility!='private' AND j.value>? "
        "AND r.role NOT IN ('direct','direct_review') "
        "AND coalesce(json_extract(r.params,'$._side_assignment'),0)=0 "
        "AND r.status IN ('completed','succeeded','running','waiting_user','stopping') "
        "AND coalesce(r.marker,'') NOT IN ('invalid_result','stale_review') ORDER BY r.id",
        (rid, floor)):
        batch = run_id if retry and status in ("succeeded", "completed") and seq <= (cutoff or 0) else None
        accepted.setdefault(seq, batch)
    latest, uploads, updates = notes[-1][0], {}, []
    for seq, text, attachments, refs in reversed(notes):
        if seq not in accepted:
            if seq != latest:
                updates.append((latest, seq))
        elif accepted[seq] and attachments and attachments != "[]" and not json.loads(refs or "[]"):
            # Older versions sent duplicate uploads together on retry. Only
            # coalesce identical files first delivered by that same attempt.
            files = json.loads(attachments)
            if files and all(f.get("sha256") for f in files):
                key = (accepted[seq], text, tuple((f.get("name"), f.get("mime"), f["sha256"]) for f in files))
                newer = uploads.setdefault(key, seq)
                if newer != seq:
                    updates.append((newer, seq))
    return updates


def keep_latest(db, rid, floor):
    """Retire stale broadcasts once. A later seat must not rediscover them as fresh input."""
    if updates := _replacements(db, rid, floor):
        db.executemany("UPDATE events SET superseded_by=? WHERE id=? AND superseded_by IS NULL", updates)


def is_withdrawal(db, marker):
    return bool(db.execute("SELECT 1 FROM events WHERE id=? AND event_type='supplement_withdrawn'",
                           (marker,)).fetchone())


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
    # An explicit restart keeps the original requirements. Keep their successful
    # receipts too, but never borrow a receipt from an unrelated room or run.
    for r in db.execute(
        "WITH RECURSIVE chain(id) AS (SELECT ? UNION ALL "
        "SELECT json_extract(f.snapshot,'$.start_request.restart_from') FROM chain "
        "JOIN workflow_runs f ON f.id=chain.id WHERE f.room_id=? "
        "AND json_extract(f.snapshot,'$.start_request.restart_from')<f.id) "
        "SELECT r.id,coalesce(r.participant_id,r.actor) seat,r.role,r.status,r.marker,w.node_id,j.value mid,"
        "w.workflow_run_id IS NOT ? previous,"
        "json_extract(r.params,'$._original_seat') original FROM runs r "
        "LEFT JOIN workflow_entries w ON w.id=r.workflow_entry_id JOIN json_each(r.supplement_ids) j "
        "WHERE r.room_id=? AND r.invoked_ms IS NOT NULL AND r.visibility!='private' AND j.value>? "
        "AND (w.workflow_run_id IS ? OR (w.workflow_run_id IN (SELECT id FROM chain) "
        "AND r.status IN ('completed','succeeded') AND coalesce(r.marker,'') NOT IN ('invalid_result','stale_review'))) "
        "AND r.role IN ('backend','frontend','single','worktree','review') "
        "AND coalesce(json_extract(r.params,'$._side_assignment'),0)=0 "
        "ORDER BY r.id", (wid, rid, wid, rid, floor, wid)
    ):
        result.setdefault(r["mid"], []).append(r)
    return result


def _report(db, rid, floor, wid=None, nodes=None, *, paused=False):
    notes = db.execute(
        "SELECT e.id,e.text,e.owner_run_id,e.targets,e.superseded_by,r.actor,r.role,r.source_id,w.node_id,w.members,"
        "r.advance_id,s.event_type='supplement_withdrawn' withdrawn "
        "FROM events e LEFT JOIN runs r ON r.id=e.owner_run_id LEFT JOIN events s ON s.id=e.superseded_by "
        "LEFT JOIN workflow_entries w ON w.id=r.workflow_entry_id "
        "WHERE e.room_id=? AND e.id>? AND e.visibility!='private' AND "
        "e.event_type IN ('user_interjection','workflow_seat_note') AND (? IS NOT NULL OR e.event_type='user_interjection') "
        "ORDER BY e.id", (rid, floor, wid)
    ).fetchall()
    attempts = _receipts(db, rid, floor, wid) if notes else {}
    retired = {seq for _, seq in _replacements(db, rid, floor)} if paused and len(notes) > 1 else set()
    pending, deliveries = [], []
    for item in notes:
        targets = json.loads(item["targets"] or "[]")
        if item["actor"]:
            targets = [item["actor"]]
            if item["role"] == "worktree":
                targets = (json.loads(item["members"]) if wid else
                           [r[0] for r in db.execute("SELECT DISTINCT actor FROM runs WHERE room_id=? "
                            "AND role='worktree' AND source_id=?", (rid, item["source_id"]))])
        recipients, context = {}, {}
        received = set()
        target_name = (nodes or {}).get(item["node_id"], {}).get("name")
        for r in attempts.get(item["id"], []):
            status = ("failed" if r["marker"] in ("invalid_result", "stale_review") else
                      "replied" if r["status"] in ("completed", "succeeded") else
                      "included" if r["status"] in ("running", "stopping", "waiting_user") else "failed")
            seat = r["seat"]
            responsible = not item["role"] or (item["role"] == r["role"] and item["node_id"] == r["node_id"])
            # A discussion/review can carry the note as context even when the
            # very same seat still owes a turn in the implementation block.
            receipt = dict(seat=seat, run_id=r["id"], status=status)
            node_name = (nodes or {}).get(r["node_id"], {}).get("name")
            if node_name:
                receipt["node_name"] = node_name
            if status == "failed":
                receipt["run_status"] = r["status"]
            if not responsible and not item["advance_id"]:
                if not r["previous"]:
                    context[seat] = dict(receipt, context_only=True)
                continue
            if r["previous"]:
                receipt["previous"] = True
            if status != "failed" or seat not in received:
                recipients[seat] = receipt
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
        delivery = dict(id=item["id"], targets=targets, target_name=target_name)
        deliveries.append(delivery)
        if not item["withdrawn"] and (item["superseded_by"] is not None or item["id"] in retired):
            delivery.update(recipients=[*context.values(), *recipients.values()], superseded=True)
            continue
        for seat in missing:
            recipients.setdefault(seat, dict(seat=seat, status="withdrawn" if item["withdrawn"] else "pending"))
        delivery["recipients"] = [*context.values(), *recipients.values()]
        if item["withdrawn"]:
            delivery["withdrawn"] = True
            continue
        if missing or not targets and not received:
            nid = item["node_id"]
            if nodes and not nid and missing:
                nid = next((k for k, n in nodes.items() if missing[0] in n.get("agents", ())), None)
            pending.append(dict(id=item["id"], text=item["text"], owner_run_id=item["owner_run_id"],
                                targets=missing, node_id=nid, node_name=(nodes or {}).get(nid, {}).get("name")))
    return dict(pending_supplements=pending, supplement_deliveries=deliveries)


def mark_sending(db, item, run_ids, nodes):
    """Show the actual in-flight step without turning it into an acknowledged receipt."""
    for row in db.execute(
        "SELECT r.id,coalesce(r.participant_id,r.actor) seat,w.node_id, "
        "o.id IS NOT NULL AND o.advance_id IS NULL AND (o.role!=r.role OR ow.node_id IS NOT w.node_id) reference "
        "FROM runs r JOIN events e ON e.room_id=r.room_id AND e.id=? "
        "LEFT JOIN runs o ON o.id=e.owner_run_id LEFT JOIN workflow_entries ow ON ow.id=o.workflow_entry_id "
        "LEFT JOIN workflow_entries w ON w.id=r.workflow_entry_id "
        "WHERE r.id IN (SELECT value FROM json_each(?)) AND r.visibility!='private' ORDER BY r.id",
        (item["id"], json.dumps(sorted(run_ids)))
    ):
        reference = bool(row["reference"])
        seat = row["seat"]
        recipients = item["recipients"]
        recipients[:] = [r for r in recipients if r["seat"] != seat or r.get("previous")
                         or bool(r.get("context_only")) != reference or r["status"] not in ("pending", "failed")]
        recipients.append(dict(seat=seat, run_id=row["id"], status="sending", context_only=reference,
                               node_name=nodes.get(row["node_id"], {}).get("name")))


def stage_report(db, room):
    if not room["contract_id"]:
        return dict(pending_supplements=[], supplement_deliveries=[])
    return _report(db, room["id"], room["contract_id"], paused=room["phase"] == "paused")


def workflow_report(db, run_id):
    run = db.execute("SELECT room_id,snapshot,current_entry_id,status FROM workflow_runs WHERE id=?", (run_id,)).fetchone()
    snap = json.loads(run["snapshot"])
    return dict(_report(db, run["room_id"], snap["input_cutoff"], run_id, snap["nodes"],
                        paused=run["status"] == "waiting_human"),
                workflow_run_id=run_id, current_entry_id=run["current_entry_id"])


def workflow_pending(db, run_id):
    return workflow_report(db, run_id)["pending_supplements"]
