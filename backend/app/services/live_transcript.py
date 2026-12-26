from __future__ import annotations

import hashlib
import json

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, joinedload, raiseload

from app.constants import SessionStatus
from app.errors import ApiError
from app.models import (
    AudioFile, ConsultationSession, ProcessingJob, RecordDraft, Transcript, TranscriptBatch,
    TranscriptSegment, new_id, utcnow,
)
from app.schemas import TranscriptAppend
from app.services.advice_state import lock_session, queue_advice
from app.services.job_state import lock_idle_session
from app.services.session_service import ensure_editable
from app.telemetry import record_sentence


def open_stream(db: Session, session_id: str) -> Transcript:
    session = lock_idle_session(db, session_id)
    ensure_editable(session)
    if session.transcript:
        if session.transcript.provider == "live-input" and session.transcript.state == "streaming":
            return session.transcript
        raise ApiError(409, "transcript_exists", "该会话已有转录，请新建会话。")
    session.transcript = Transcript(id=new_id(), session_id=session_id,
        audio_file_id=session.audio_file.id if session.audio_file else None,
        provider="live-input", is_mock=False, state="streaming", revision=0,
        language="zh-CN", notice="外部转录的最终句子逐批写入，原文需核对。")
    session.status = SessionStatus.TRANSCRIBING
    session.error_message = None
    db.commit()
    return session.transcript


def _batch_hash(payload: dict) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _record_batch(db: Session, transcript: Transcript, request_id: str, digest: str,
                  *, total_segments: int, total_chars: int) -> None:
    if transcript.state != "streaming":
        raise ApiError(409, "transcript_closed", "转录已结束，不能继续追加。")
    if total_segments > 2000 or total_chars > 100000:
        raise ApiError(413, "transcript_too_large", "当前转录超过 2000 句或 100000 字符限制，已保存内容保留。")
    transcript.revision += 1
    db.add(TranscriptBatch(transcript_id=transcript.id, request_id=request_id, payload_hash=digest, revision=transcript.revision))
    queue_advice(db, transcript.session_id, transcript.revision)


def append_stream(db: Session, session_id: str, payload: TranscriptAppend) -> Transcript:
    received = utcnow()
    session = lock_session(db, session_id)
    transcript = session.transcript
    if transcript is None or transcript.provider != "live-input":
        raise ApiError(409, "live_transcript_required", "请先创建外部实时转录会话。")
    data = payload.model_dump()
    digest = _batch_hash(data)
    # Replayed batches remain idempotent after stream completion.
    existing = db.scalar(select(TranscriptBatch.payload_hash).where(
        TranscriptBatch.transcript_id == transcript.id, TranscriptBatch.request_id == payload.request_id,
    ))
    if existing is not None:
        if existing != digest:
            raise ApiError(409, "idempotency_conflict", "该转录批次编号已用于不同内容。")
        return transcript
    ensure_editable(session)
    if transcript.revision != payload.expected_revision:
        raise ApiError(409, "transcript_revision_conflict", "转录版本已变化，请读取最新版本后提交。")
    next_seq = transcript.segments[-1].seq + 1 if transcript.segments else 0
    if any(s.seq != next_seq + i for i, s in enumerate(payload.segments)):
        raise ApiError(409, "segment_sequence_conflict", "新增句子序号必须连续且按顺序递增。")
    _record_batch(db, transcript, payload.request_id, digest,
                  total_segments=len(transcript.segments) + len(payload.segments),
                  total_chars=sum(len(s.text) for s in transcript.segments) + sum(len(s.text) for s in payload.segments))
    for item, source in zip(data["segments"], payload.segments, strict=True):
        segment = TranscriptSegment(id=new_id(), **item)
        transcript.segments.append(segment)
        record_sentence(db, transcript, segment.id, received, source.speech_ended_at)
    session.updated_at = utcnow()
    db.commit()
    return transcript


def complete_stream(db: Session, session_id: str, expected_revision: int) -> Transcript:
    session = lock_session(db, session_id)
    transcript = session.transcript
    if transcript is None or transcript.provider != "live-input":
        raise ApiError(409, "live_transcript_required", "当前没有外部实时转录。")
    if transcript.state == "final" and expected_revision in (transcript.revision, transcript.revision - 1):
        return transcript
    ensure_editable(session)
    if expected_revision != transcript.revision:
        raise ApiError(409, "transcript_revision_conflict", "转录版本已变化，请刷新后结束转录。")
    if not transcript.segments:
        raise ApiError(409, "empty_transcript", "转录没有内容，不能生成病历。")
    transcript.state = "final"
    transcript.revision += 1
    session.status, session.updated_at = SessionStatus.TRANSCRIBED, utcnow()
    queue_advice(db, session_id, transcript.revision)
    db.commit()
    return transcript


def store_asr_sentence(factory, session_id: str, job_id: str | None, provider, seq: int, segment) -> None:
    """Called in the receiver thread, always with its own DB connection/transaction."""
    received = utcnow()
    with factory() as db:
        if job_id:
            fenced = db.execute(update(ProcessingJob).where(
                ProcessingJob.id == job_id, ProcessingJob.session_id == session_id,
                ProcessingJob.status == "running", ProcessingJob.lease_expires_at > utcnow(),
                ProcessingJob.active_session_id == session_id,
            ).values(lease_expires_at=ProcessingJob.lease_expires_at))
            if fenced.rowcount != 1:
                raise ApiError(409, "job_expired", "转写任务已失效，新增句子未保存。")
        # Each callback has a fresh session. Do not materialize every earlier sentence.
        session = lock_session(db, session_id, options=(
            raiseload("*"),
            joinedload(ConsultationSession.audio_file).load_only(AudioFile.id),
            joinedload(ConsultationSession.draft).load_only(RecordDraft.status),
            joinedload(ConsultationSession.transcript),
        ))
        ensure_editable(session)
        if session.transcript is None:
            session.transcript = Transcript(id=new_id(), session_id=session_id,
                audio_file_id=session.audio_file.id, provider=provider.name, is_mock=provider.is_mock,
                language="zh-CN", notice="实时转写中，仅保存已确定的识别句子。",
                state="streaming", revision=0)
            db.flush()
        transcript = session.transcript
        if transcript.provider != provider.name:
            raise ApiError(409, "transcript_provider_conflict", "转录来源已改变。")
        start, end = segment.start_ms, segment.end_ms
        if type(start) is not int or type(end) is not int or start < 0 or end <= start:
            start, end = None, None
        item = {"seq": seq, "text": segment.text.strip(), "speaker": segment.speaker.strip() or "未知", "start_ms": start, "end_ms": end}
        existing = db.scalar(select(TranscriptSegment).where(
            TranscriptSegment.transcript_id == transcript.id, TranscriptSegment.seq == seq,
        ))
        if existing:
            # Retrying the same recording preserves all source IDs. Never replace evidence.
            saved = {key: getattr(existing, key) for key in item}
            if saved != item:
                raise ApiError(409, "asr_retry_conflict", "重试识别与已保存句子不一致，原文保留，请核对录音或新建会话。")
            return
        count, chars = db.execute(select(func.count(), func.sum(func.length(TranscriptSegment.text)))
                                  .where(TranscriptSegment.transcript_id == transcript.id)).one()
        _record_batch(db, transcript, f"{job_id or 'asr'}:{seq}", _batch_hash(item),
                      total_segments=count + 1, total_chars=(chars or 0) + len(item["text"]))
        segment_id = new_id()
        db.add(TranscriptSegment(id=segment_id, transcript_id=transcript.id, **item))
        record_sentence(db, transcript, segment_id, received)
        session.updated_at = utcnow()
        db.commit()
