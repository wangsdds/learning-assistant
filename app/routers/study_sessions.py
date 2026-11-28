"""多轮学习会话 API：创建、查询、接受/修订/取消。"""
import json

from fastapi import APIRouter, Depends, HTTPException
from pydantic_ai import AgentRunError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_session
from app.llm import LLMNotConfigured
from app.models import Document, StudySession, StudySessionEvent, User
from app.retrieval import ensure_document_indexed
from app.schemas import (
    StudySessionCreate,
    StudySessionDecision,
    StudySessionOut,
)
from app.security import get_current_user
from app.study_workflow import (
    MAX_REVISIONS,
    StudyWorkflowError,
    get_study_service,
)


router = APIRouter(tags=["study-sessions"])


def _owned_document(
    document_id: int,
    current_user: User,
    session: Session,
) -> Document:
    document = session.scalar(
        select(Document).where(
            Document.id == document_id,
            Document.user_id == current_user.user_id,
        )
    )
    if document is None:
        raise HTTPException(status_code=404, detail="document not found")
    return document


def _owned_session(
    session_id: int,
    current_user: User,
    session: Session,
) -> StudySession:
    row = session.scalar(
        select(StudySession).where(
            StudySession.id == session_id,
            StudySession.user_id == current_user.user_id,
        )
    )
    if row is None:
        raise HTTPException(status_code=404, detail="study session not found")
    return row


def _session_out(row: StudySession) -> StudySessionOut:
    payload = json.loads(row.draft_json) if row.draft_json else {}
    return StudySessionOut(
        id=row.id,
        document_id=row.document_id,
        focus=row.focus,
        status=row.status,
        step_count=row.step_count,
        revision_count=row.revision_count,
        draft=payload.get("draft"),
        sources=payload.get("sources", []),
        model=payload.get("model"),
        tool_calls=payload.get("tool_calls", 0),
        agent_steps=payload.get("agent_steps", 0),
        question_id=row.question_id,
        error=row.error,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _raise_workflow_http_error(exc: Exception) -> None:
    if isinstance(exc, LLMNotConfigured):
        raise HTTPException(
            status_code=503,
            detail="LLM provider is not configured",
        ) from exc
    if isinstance(exc, AgentRunError):
        raise HTTPException(
            status_code=502,
            detail="study agent could not produce a grounded draft",
        ) from exc
    if isinstance(exc, StudyWorkflowError):
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post(
    "/documents/{document_id}/study-sessions",
    response_model=StudySessionOut,
    status_code=201,
)
async def create_study_session(
    document_id: int,
    payload: StudySessionCreate,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
    service=Depends(get_study_service),
):
    document = _owned_document(document_id, current_user, session)
    chunk_count = ensure_document_indexed(session, document)
    if chunk_count == 0:
        raise HTTPException(
            status_code=409,
            detail="document has no text content to generate from",
        )

    row = StudySession(
        user_id=current_user.user_id,
        document_id=document.id,
        focus=payload.focus,
        status="created",
    )
    session.add(row)
    session.flush()
    session.add(
        StudySessionEvent(
            session_id=row.id,
            event_type="session_created",
            payload_json=json.dumps(
                {"focus": payload.focus, "document_id": document.id},
                ensure_ascii=False,
            ),
        )
    )
    session.commit()
    session_id = row.id

    try:
        await service.start(session_id)
    except Exception as exc:
        _raise_workflow_http_error(exc)
        raise

    session.expire_all()
    row = session.get(StudySession, session_id)
    if row is None:
        raise HTTPException(status_code=500, detail="study session disappeared")
    return _session_out(row)


@router.get(
    "/documents/{document_id}/study-sessions",
    response_model=list[StudySessionOut],
)
def list_study_sessions(
    document_id: int,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    document = _owned_document(document_id, current_user, session)
    rows = session.scalars(
        select(StudySession)
        .where(StudySession.document_id == document.id)
        .order_by(StudySession.id.desc())
    ).all()
    return [_session_out(row) for row in rows]


@router.get(
    "/study-sessions/{session_id}",
    response_model=StudySessionOut,
)
def get_study_session(
    session_id: int,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    row = _owned_session(session_id, current_user, session)
    return _session_out(row)


@router.post(
    "/study-sessions/{session_id}/resume",
    response_model=StudySessionOut,
)
async def resume_study_session(
    session_id: int,
    payload: StudySessionDecision,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
    service=Depends(get_study_service),
):
    row = _owned_session(session_id, current_user, session)
    if row.status != "waiting_user":
        raise HTTPException(
            status_code=409,
            detail=f"study session is {row.status}",
        )
    if payload.action == "revise" and row.revision_count >= MAX_REVISIONS:
        raise HTTPException(
            status_code=409,
            detail="maximum revision limit reached",
        )

    row.status = "running"
    session.commit()
    try:
        await service.resume(
            session_id,
            action=payload.action,
            feedback=payload.feedback,
        )
    except Exception as exc:
        _raise_workflow_http_error(exc)
        raise

    session.expire_all()
    row = session.get(StudySession, session_id)
    if row is None:
        raise HTTPException(status_code=500, detail="study session disappeared")
    return _session_out(row)
