"""Relay a user's answer to a pending public question in the current chat."""

from backend.room_context import excerpt
from backend.workbench import ApiError


def pending(db, rid):
    # Several discussion seats may be waiting on one shared question.
    rows = db.execute(
        "SELECT e.id,e.actor,e.text,min(r.id) FROM runs r "
        "JOIN events e ON e.id=r.question_id AND e.room_id=r.room_id "
        "WHERE r.room_id=? AND r.status='waiting_user' AND r.visibility='public' "
        "AND r.workflow_entry_id IS NULL AND e.event_type='agent_question' AND e.visibility='public' "
        "GROUP BY e.id ORDER BY e.id", (rid,))
    return {str(qid): dict(seat=actor, text=excerpt(text, 400), run_id=job) for qid, actor, text, job in rows}


def answer(service, db, room, target, message, files):
    if files:
        raise ApiError(400, "代答提问仅支持文字，请单独发送附件")
    if not isinstance(target, str) or not (question := pending(db, room["id"]).get(target)):
        raise ApiError(409, "本群没有这条等待回答的公开提问，请核对最新状态")
    result = service.framework.answer(db, room, question["seat"], int(target), {"text": message})
    return dict(result, status="queued")
