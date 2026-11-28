"""LangGraph 学习会话：有状态出题、人工确认和可恢复执行。"""
import json
import logging
import os
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, TypedDict

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.db import DATABASE_URL, ROOT, SessionLocal
from app.models import (
    Document,
    DocumentChunk,
    Question,
    StudySession,
    StudySessionEvent,
)
from app.retrieval import ensure_document_indexed
from app.schemas import GeneratedQuestionDraft
from app.study_agent import StudyDeps, run_study_agent


logger = logging.getLogger(__name__)

SessionFactory = Callable[[], Session]
StudyDecision = Literal["accept", "revise", "cancel"]

MAX_REVISIONS = 2
MAX_DRAFT_ATTEMPTS = 3
def _default_checkpoint_path() -> Path:
    configured = os.environ.get("STUDY_CHECKPOINT_DB")
    if configured:
        return Path(configured)
    try:
        database = make_url(DATABASE_URL).database
    except Exception:
        database = None
    if database and database != ":memory:":
        return Path(database).parent / "study_checkpoints.db"
    return ROOT / "study_checkpoints.db"


CHECKPOINT_DB = _default_checkpoint_path()


class StudyWorkflowError(RuntimeError):
    """状态转换或业务前置条件不满足。"""


class StudyGraphState(TypedDict, total=False):
    session_id: int
    focus: str | None
    status: str
    draft: dict[str, Any] | None
    sources: list[dict[str, Any]]
    model: str | None
    tool_calls: int
    agent_steps: int
    attempt_count: int
    revision_count: int
    decision: StudyDecision | None
    feedback: str | None
    question_id: int | None
    error: str | None


def _utcnow() -> datetime:
    return datetime.utcnow()


def _load_session(session: Session, session_id: int) -> StudySession:
    row = session.get(StudySession, session_id)
    if row is None:
        raise StudyWorkflowError("study session not found")
    return row


def _record_event(
    session: Session,
    session_id: int,
    event_type: str,
    payload: dict[str, Any] | None = None,
) -> None:
    session.add(
        StudySessionEvent(
            session_id=session_id,
            event_type=event_type,
            payload_json=(
                json.dumps(payload, ensure_ascii=False, default=str)
                if payload
                else None
            ),
        )
    )


def _validate_source_chunks(
    session: Session,
    document_id: int,
    chunk_ids: list[int],
) -> list[int]:
    unique_ids = sorted(set(chunk_ids))
    found_ids = set(
        session.scalars(
            select(DocumentChunk.id).where(
                DocumentChunk.document_id == document_id,
                DocumentChunk.id.in_(unique_ids),
            )
        ).all()
    )
    if found_ids != set(unique_ids):
        raise StudyWorkflowError(
            "generated source chunks do not belong to the document"
        )
    return unique_ids


def build_study_graph(session_factory: SessionFactory, checkpointer):
    def prepare(state: StudyGraphState) -> StudyGraphState:
        session_id = int(state["session_id"])
        with session_factory() as db:
            row = _load_session(db, session_id)
            row.status = "running"
            row.error = None
            row.updated_at = _utcnow()
            _record_event(
                db,
                session_id,
                "session_started",
                {"focus": row.focus, "document_id": row.document_id},
            )
            db.commit()
            return {
                "session_id": session_id,
                "focus": row.focus,
                "status": "running",
                "attempt_count": 0,
                "revision_count": row.revision_count or 0,
                "decision": None,
                "feedback": None,
                "error": None,
            }

    async def draft(state: StudyGraphState) -> StudyGraphState:
        session_id = int(state["session_id"])
        with session_factory() as db:
            row = _load_session(db, session_id)
            document = db.scalar(
                select(Document).where(
                    Document.id == row.document_id,
                    Document.user_id == row.user_id,
                )
            )
            if document is None:
                raise StudyWorkflowError("document not found")

            ensure_document_indexed(db, document)
            feedback = state.get("feedback")
            focus = row.focus
            if feedback:
                focus = (
                    f"{focus or '资料的核心概念与因果关系'}\n"
                    f"用户修改意见：{feedback}"
                )

            deps = StudyDeps(
                session=db,
                user_id=row.user_id,
                document_id=row.document_id,
            )
            run = await run_study_agent(
                deps,
                document_name=document.documents_name,
                focus=focus,
            )

            sources = [
                {
                    "chunk_id": hit.chunk_id,
                    "chunk_index": hit.chunk_index,
                    "content": hit.content,
                    "score": hit.score,
                }
                for hit in deps.retrieved_hits.values()
            ]
            attempt_count = int(state.get("attempt_count", 0)) + 1
            revision_count = int(state.get("revision_count", 0))
            draft_payload = run.draft.model_dump(mode="json")
            row.status = "waiting_user"
            row.step_count = (row.step_count or 0) + 1
            row.revision_count = revision_count
            row.draft_json = json.dumps(
                {
                    "draft": draft_payload,
                    "sources": sources,
                    "model": run.model,
                    "tool_calls": run.tool_calls,
                    "agent_steps": run.steps,
                },
                ensure_ascii=False,
            )
            row.updated_at = _utcnow()
            _record_event(
                db,
                session_id,
                "draft_generated",
                {
                    "attempt": attempt_count,
                    "revision_count": revision_count,
                    "model": run.model,
                    "tool_calls": run.tool_calls,
                    "agent_steps": run.steps,
                    "source_chunk_ids": run.draft.source_chunk_ids,
                },
            )
            db.commit()

            return {
                "status": "waiting_user",
                "focus": focus,
                "draft": draft_payload,
                "sources": sources,
                "model": run.model,
                "tool_calls": run.tool_calls,
                "agent_steps": run.steps,
                "attempt_count": attempt_count,
                "revision_count": revision_count,
                "decision": None,
                "feedback": None,
                "error": None,
            }

    def review(state: StudyGraphState) -> StudyGraphState:
        response = interrupt(
            {
                "session_id": int(state["session_id"]),
                "draft": state.get("draft"),
                "attempt_count": int(state.get("attempt_count", 0)),
                "revision_count": int(state.get("revision_count", 0)),
                "remaining_revisions": max(
                    0,
                    MAX_REVISIONS - int(state.get("revision_count", 0)),
                ),
            }
        )
        if not isinstance(response, dict):
            raise StudyWorkflowError("invalid resume payload")
        action = response.get("action")
        if action not in ("accept", "revise", "cancel"):
            raise StudyWorkflowError("invalid decision action")
        feedback = response.get("feedback")
        if isinstance(feedback, str):
            feedback = feedback.strip() or None
        if action == "revise" and not feedback:
            raise StudyWorkflowError("revision feedback is required")

        session_id = int(state["session_id"])
        with session_factory() as db:
            row = _load_session(db, session_id)
            revision_count = row.revision_count or 0
            if action == "revise":
                revision_count += 1
                row.revision_count = revision_count
            row.status = "running"
            row.updated_at = _utcnow()
            _record_event(
                db,
                session_id,
                f"user_{action}",
                {"feedback": feedback, "revision_count": revision_count},
            )
            db.commit()

        return {
            "status": "running",
            "decision": action,
            "feedback": feedback if action == "revise" else None,
            "revision_count": revision_count,
        }

    def route_after_review(state: StudyGraphState) -> str:
        action = state.get("decision")
        if action == "accept":
            return "save"
        if action == "cancel":
            return "cancel"
        if action == "revise":
            if int(state.get("revision_count", 0)) > MAX_REVISIONS:
                return "stop"
            if int(state.get("attempt_count", 0)) >= MAX_DRAFT_ATTEMPTS:
                return "stop"
            return "draft"
        return "stop"

    def save(state: StudyGraphState) -> StudyGraphState:
        session_id = int(state["session_id"])
        with session_factory() as db:
            row = _load_session(db, session_id)
            if row.question_id is not None:
                return {
                    "status": "completed",
                    "question_id": row.question_id,
                    "error": None,
                }
            if not row.draft_json:
                raise StudyWorkflowError("draft is missing")
            payload = json.loads(row.draft_json)
            draft = GeneratedQuestionDraft.model_validate(payload["draft"])
            retrieved_ids = {
                int(source["chunk_id"])
                for source in payload.get("sources", [])
            }
            if not set(draft.source_chunk_ids).issubset(retrieved_ids):
                raise StudyWorkflowError(
                    "draft sources were not retrieved in this workflow"
                )
            chunk_ids = _validate_source_chunks(
                db,
                row.document_id,
                draft.source_chunk_ids,
            )
            question = Question(
                question_type="text",
                que=draft.question,
                system_answer=None,
                reference_answer=draft.expected_answer,
                rubric=json.dumps(draft.rubric, ensure_ascii=False),
                difficulty=draft.difficulty,
                source_chunk_ids=json.dumps(chunk_ids),
                doc_id=row.document_id,
            )
            db.add(question)
            db.flush()
            row.question_id = question.id
            row.status = "completed"
            row.error = None
            row.updated_at = _utcnow()
            _record_event(
                db,
                session_id,
                "question_saved",
                {"question_id": question.id, "source_chunk_ids": chunk_ids},
            )
            db.commit()
            return {
                "status": "completed",
                "question_id": question.id,
                "error": None,
            }

    def cancel(state: StudyGraphState) -> StudyGraphState:
        session_id = int(state["session_id"])
        with session_factory() as db:
            row = _load_session(db, session_id)
            row.status = "cancelled"
            row.error = None
            row.updated_at = _utcnow()
            _record_event(db, session_id, "session_cancelled")
            db.commit()
        return {"status": "cancelled", "error": None}

    def stop(state: StudyGraphState) -> StudyGraphState:
        session_id = int(state["session_id"])
        message = "maximum revision limit reached"
        with session_factory() as db:
            row = _load_session(db, session_id)
            row.status = "failed"
            row.error = message
            row.updated_at = _utcnow()
            _record_event(
                db,
                session_id,
                "workflow_stopped",
                {"reason": message},
            )
            db.commit()
        return {"status": "failed", "error": message}

    builder = StateGraph(StudyGraphState)
    builder.add_node("prepare", prepare)
    builder.add_node("draft", draft)
    builder.add_node("review", review)
    builder.add_node("save", save)
    builder.add_node("cancel", cancel)
    builder.add_node("stop", stop)
    builder.add_edge(START, "prepare")
    builder.add_edge("prepare", "draft")
    builder.add_edge("draft", "review")
    builder.add_conditional_edges(
        "review",
        route_after_review,
        {
            "draft": "draft",
            "save": "save",
            "cancel": "cancel",
            "stop": "stop",
        },
    )
    builder.add_edge("save", END)
    builder.add_edge("cancel", END)
    builder.add_edge("stop", END)
    return builder.compile(checkpointer=checkpointer)


class StudyWorkflowService:
    def __init__(self, session_factory: SessionFactory, graph):
        self.session_factory = session_factory
        self.graph = graph

    @staticmethod
    def _config(session_id: int) -> dict[str, Any]:
        return {
            "configurable": {"thread_id": f"study-session:{session_id}"},
            "recursion_limit": 20,
        }

    async def start(self, session_id: int) -> None:
        try:
            await self.graph.ainvoke(
                {"session_id": session_id},
                config=self._config(session_id),
            )
        except Exception as exc:
            self._mark_failed(session_id, exc)
            raise

    async def resume(
        self,
        session_id: int,
        *,
        action: StudyDecision,
        feedback: str | None,
    ) -> None:
        try:
            await self.graph.ainvoke(
                Command(resume={"action": action, "feedback": feedback}),
                config=self._config(session_id),
            )
        except Exception as exc:
            self._mark_failed(session_id, exc)
            raise

    def _mark_failed(self, session_id: int, exc: Exception) -> None:
        message = f"{type(exc).__name__}: {exc}"[:1000]
        try:
            with self.session_factory() as db:
                row = db.get(StudySession, session_id)
                if row is None:
                    return
                row.status = "failed"
                row.error = message
                row.updated_at = _utcnow()
                _record_event(
                    db,
                    session_id,
                    "workflow_failed",
                    {"error": message},
                )
                db.commit()
        except Exception:
            logger.exception("failed to persist workflow failure for session %s", session_id)


async def get_study_service():
    CHECKPOINT_DB.parent.mkdir(parents=True, exist_ok=True)
    async with AsyncSqliteSaver.from_conn_string(str(CHECKPOINT_DB)) as checkpointer:
        yield StudyWorkflowService(
            SessionLocal,
            build_study_graph(SessionLocal, checkpointer),
        )
