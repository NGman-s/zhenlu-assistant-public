"""Draft versions and confirmation events share the transaction that saved them."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import current_actor_id
from app.errors import ApiError
from app.models import RecordDraft, utcnow
from app.review_models import DraftEvent
from app.serializers import iso_utc
from app.services.session_service import get_session_or_404


def _event(draft: RecordDraft, action: str, confirmed_version: int | None = None) -> DraftEvent:
    return DraftEvent(
        session_id=draft.session_id, draft_id=draft.id, revision=draft.revision, status=draft.status,
        confirmed_version=confirmed_version, action=action, provider=draft.provider,
        actor_id=current_actor_id() if action in ("edit", "confirm") else None,
        created_at=draft.updated_at if action == "baseline" else utcnow(),
        fields=[{
            "key": f.field_key, "label": f.label, "value": f.value, "origin": f.origin,
            "source_segment_ids": list(f.source_segment_ids or []),
            "suggestion": f.suggested_value,
            "suggested_source_segment_ids": list(f.suggested_source_segment_ids or []),
        } for f in draft.fields],
    )


def save_baseline(db: Session, draft: RecordDraft) -> None:
    """Capture legacy content before the first successful change after upgrade."""
    if not db.scalar(select(DraftEvent.id).where(DraftEvent.draft_id == draft.id).limit(1)):
        db.add(_event(draft, "baseline"))


def save_event(db: Session, draft: RecordDraft, action: str, confirmed_version: int | None = None) -> None:
    if action == "generate":
        db.flush()  # the new draft must exist before its foreign key can be referenced
    db.add(_event(draft, action, confirmed_version))


def _changes(before: DraftEvent | None, after: DraftEvent) -> list[dict]:
    prior = {field["key"]: field for field in before.fields} if before else {}
    return [{"key": field["key"], "label": field["label"],
             "before": prior.get(field["key"]), "after": field}
            for field in after.fields if prior.get(field["key"]) != field]


def _summary(event: DraftEvent) -> dict:
    return {"id": event.id, "revision": event.revision, "action": event.action,
            "actor_id": event.actor_id, "status": event.status, "provider": event.provider,
            "confirmed_version": event.confirmed_version, "created_at": iso_utc(event.created_at)}


def list_history(db: Session, sid: str, offset: int, limit: int) -> dict:
    session = get_session_or_404(db, sid, snapshot=True)
    if not session.draft:
        raise ApiError(404, "draft_not_found", "尚未生成病历草稿。")
    # Confirmation is a separate event on the same revision. Fetch one extra
    # event so the oldest change on each page has its true predecessor.
    events = list(db.scalars(select(DraftEvent).where(DraftEvent.session_id == sid)
                  .order_by(DraftEvent.revision.desc(), DraftEvent.status == "editing")
                  .offset(offset).limit(limit + 1)))
    if not events and not offset:
        events.append(_event(session.draft, "baseline", session.confirmed_version or None))
    items = []
    for index, event in enumerate(events[:limit]):
        prior = events[index + 1] if index + 1 < len(events) else None
        items.append({**_summary(event), "changes": _changes(prior, event)})
    return {"session_id": sid, "revision": session.draft.revision, "items": items, "has_more": len(events) > limit}


def compare_versions(db: Session, sid: str, before_id: str, after_id: str) -> dict:
    events = {event.id: event for event in db.scalars(select(DraftEvent).where(
        DraftEvent.session_id == sid, DraftEvent.id.in_([before_id, after_id]),
    ))}
    if before_id not in events or after_id not in events:
        raise ApiError(404, "draft_version_not_found", "所选版本不在当前会话中。")
    before, after = events[before_id], events[after_id]
    return {"before": _summary(before), "after": _summary(after), "changes": _changes(before, after)}
