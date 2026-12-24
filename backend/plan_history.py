"""Public proposals and discussion outcomes from a single room."""

import re

from backend.workbench import ApiError


def history(db, room, item=None):
    from backend.framework import joined_addendum, proposal_notes

    rid = room["id"]
    source, number = None, None
    if item is not None:
        match = re.fullmatch(r"(discussion|workflow|legacy)-([1-9][0-9]{0,18})", item)
        if not match or int(match[2]) > 2**63 - 1:
            raise ApiError(404, "本群找不到这份方案")
        source, number = match[1], int(match[2])
    args = {"rid": rid, "number": number, "detail": item is not None}
    plans = []

    def append(row, origin, **extra):
        record = dict(row)
        record.update(id=f"{origin}-{record.pop('key')}", source=origin, **extra)
        for field in ("scope", "workflow_id", "run_id", "entry_id", "node_name", "decision_mode"):
            record.setdefault(field, None)
        record["has_addendum"] = bool(record.get("has_addendum"))
        if item is None:
            record.pop("body", None)
        else:
            record.setdefault("addendum", None)
        plans.append(record)

    if source in (None, "discussion"):
        rows = db.execute("""
            SELECT p.version AS key,p.version,p.status,p.decision_mode,coalesce(p.contract_scope,p.scope) AS scope,
                   coalesce(c.id,s.id) AS event_id,coalesce(c.created_at,s.created_at,p.decided_at) AS created_at,
                   CASE WHEN c.id IS NOT NULL THEN 'contract' WHEN p.approval_text IS NOT NULL THEN 'approval_edit'
                        ELSE 'summary' END AS body_source,
                   CASE WHEN :detail THEN coalesce(c.text,p.approval_text,p.summary_text) END AS body,
                   coalesce(length(trim(p.user_addendum)),0)>0 OR EXISTS(
                       SELECT 1 FROM events a WHERE a.room_id=p.room_id AND a.proposal_version=p.version
                       AND a.visibility='public' AND a.event_type IN ('proposal_addendum','question_answer')) AS has_addendum
            FROM proposals p JOIN events s ON s.id=p.event_id AND s.room_id=p.room_id AND s.visibility='public'
            LEFT JOIN events c ON c.id=p.contract_id AND c.room_id=p.room_id AND c.visibility='public'
            WHERE p.room_id=:rid AND (p.contract_id IS NULL OR c.id IS NOT NULL)
              AND (:number IS NULL OR p.version=:number)""", args)
        for row in rows:
            append(row, "discussion")
            if item and row["has_addendum"]:
                manual = db.execute("SELECT user_addendum FROM proposals WHERE room_id=? AND version=?", (rid, number)).fetchone()[0]
                plans[-1]["addendum"] = joined_addendum(proposal_notes(db, rid, number), manual) or None
            separator = "\n\n用户拍板附言\n"
            if item and row["body_source"] == "contract" and separator in row["body"]:
                # Older freezes included notes without checking their visibility.
                hidden = db.execute("""
                    SELECT 1 FROM events a LEFT JOIN events q ON a.event_type='question_answer'
                       AND q.id=json_extract(a.refs,'$[0]')
                    WHERE a.room_id=? AND a.proposal_version=? AND a.event_type IN ('proposal_addendum','question_answer')
                      AND (a.visibility='private' OR q.visibility='private' OR q.room_id!=a.room_id) LIMIT 1""",
                                    (rid, number)).fetchone()
                if hidden:
                    note = plans[-1]["addendum"]
                    plans[-1]["body"] = row["body"].partition(separator)[0] + (separator + note if note else "")

    if source in (None, "legacy"):
        # Old rooms froze either an explicit event or a synthesis used to launch
        # implementation. Start with those IDs instead of testing every delta.
        rows = db.execute("""
            WITH candidates(id) AS (
                SELECT contract_id FROM rooms WHERE id=:rid
                UNION ALL SELECT id FROM events WHERE room_id=:rid AND visibility='public'
                    AND (kind='contract' OR event_type='contract_frozen')
                UNION ALL SELECT source_id FROM runs WHERE room_id=:rid AND role IN ('backend','frontend','review')
            )
            SELECT e.id AS key,e.id AS event_id,e.created_at,e.proposal_version AS version,'approved' AS status,
                   'contract' AS body_source,CASE WHEN :detail THEN e.text END AS body
            FROM events e LEFT JOIN runs r ON r.id=e.run_id AND r.room_id=e.room_id
            WHERE e.id IN (SELECT id FROM candidates) AND e.room_id=:rid AND e.visibility='public'
              AND (:number IS NULL OR e.id=:number)
              AND (e.id=(SELECT contract_id FROM rooms WHERE id=:rid) OR e.kind='contract' OR e.event_type='contract_frozen'
                   OR (e.kind='message' AND r.role='synthesis' AND r.marker='[[CONSENSUS]]'))
              AND e.id NOT IN (SELECT event_id FROM proposals WHERE room_id=:rid AND event_id IS NOT NULL
                               UNION ALL SELECT contract_id FROM proposals WHERE room_id=:rid AND contract_id IS NOT NULL)""", args)
        for row in rows:
            append(row, "legacy")

    if source in (None, "workflow"):
        rows = db.execute("""
            SELECT e.id AS key,e.id AS entry_id,e.proposal_version AS version,w.id AS run_id,s.id AS workflow_id,
                   coalesce(json_extract(w.snapshot,'$.entry_history."'||e.id||'".name'),
                            json_extract(w.snapshot,'$.nodes."'||e.node_id||'".name'),e.node_id) AS node_name,
                   a.id AS event_id,coalesce(a.created_at,w.created_at) AS created_at,'consensus' AS status,
                   CASE WHEN e.proposal_version>1 AND length(trim(e.proposal))>0 THEN 'workflow_proposal'
                        ELSE 'discussion_record' END AS body_source,
                   CASE WHEN :detail AND e.proposal_version>1 THEN e.proposal END AS body,
                   CASE WHEN EXISTS(SELECT 1 FROM workflow_actions op WHERE op.workflow_run_id=w.id
                        AND json_extract(op.body,'$.action')='select' AND json_extract(op.body,'$.entry_id')=e.id
                        AND json_extract(op.body,'$.outcome')='consensus') THEN 'manual' ELSE 'consensus' END AS decision_mode
            FROM workflow_runs w JOIN workflow_sessions s ON s.room_id=w.room_id
            JOIN workflow_entries e ON e.workflow_run_id=w.id
            LEFT JOIN events a ON a.room_id=w.room_id AND a.visibility='public'
                AND a.id=coalesce(json_extract(e.review_receipts,'$[#-1].event_id'),e.event_id)
            WHERE w.room_id=:rid AND (:number IS NULL OR e.id=:number)
              AND (e.event_id IS NULL OR a.id IS NOT NULL)
              AND coalesce(json_extract(w.snapshot,'$.entry_history."'||e.id||'".mode'),
                           json_extract(w.snapshot,'$.nodes."'||e.node_id||'".mode'))='round_robin'
              AND ((e.outcome='consensus' AND e.proposal_version>1 AND length(trim(e.proposal))>0)
                   OR (json_array_length(e.members)>0
                       AND json_array_length(coalesce(e.review_receipts,e.votes))=json_array_length(e.members)
                       AND NOT EXISTS(SELECT 1 FROM json_each(coalesce(e.review_receipts,e.votes)) v
                                      WHERE json_extract(v.value,'$.outcome') IS NOT 'agree'
                                         OR json_extract(v.value,'$.proposal_version') IS NOT e.proposal_version)
                       AND a.id IS NOT NULL))""", args)
        for row in rows:
            append(row, "workflow")
            if item and row["body_source"] == "discussion_record":
                statements = db.execute("""
                    SELECT a.actor,a.text FROM events a JOIN runs r ON a.run_id=r.id AND a.room_id=r.room_id
                    WHERE a.room_id=? AND r.workflow_entry_id=? AND a.visibility='public'
                      AND a.event_type='workflow_result' AND r.status='succeeded'
                      AND coalesce(json_extract(r.params,'$._route_review'),0)=0 ORDER BY a.id""", (rid, number))
                bodies = []
                for actor, reply in statements:
                    text = re.sub(r"(?:^|\n)\[\[WORKFLOW_RESULT [^\n]*\]\]\s*$", "", reply).strip()
                    if text:
                        bodies.append(f"@{actor}\n{text}")
                plans[-1]["body"] = "\n\n".join(bodies)
    if item is not None:
        if not plans:
            raise ApiError(404, "本群找不到这份方案")
        return {"plan": plans[0]}
    plans.sort(key=lambda p: ((p["created_at"] or "").replace(" ", "T"), p["event_id"] or 0), reverse=True)
    return {"plans": plans}
