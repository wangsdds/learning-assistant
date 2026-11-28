from sqlalchemy import select
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from app.main import app as fastapi_app
from app.models import DocumentChunk, Question, StudySessionEvent
from app.retrieval import SearchHit
from app.schemas import GeneratedQuestionDraft
from app.study_agent import StudyAgentRun
from app.study_workflow import (
    StudyWorkflowService,
    build_study_graph,
    get_study_service,
)


def auth_headers(client, email, nickname="alice"):
    created = client.post(
        "/users",
        json={"email": email, "nickname": nickname, "password": "12345678"},
    )
    assert created.status_code == 201, created.text
    login = client.post(
        "/login",
        json={"email": email, "password": "12345678"},
    )
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


def create_document(client, headers, content="二级索引叶子节点保存主键，查询其他列需要回表。"):
    response = client.post(
        "/documents",
        json={"documents_name": "MySQL 索引", "docments": content},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def configure_agent(monkeypatch, attempts):
    async def fake_run(deps, *, document_name, focus):
        chunk = deps.session.scalar(
            select(DocumentChunk)
            .where(DocumentChunk.document_id == deps.document_id)
            .order_by(DocumentChunk.chunk_index)
        )
        assert chunk is not None
        deps.retrieved_hits[chunk.id] = SearchHit(
            chunk_id=chunk.id,
            chunk_index=chunk.chunk_index,
            content=chunk.content,
            score=1.0,
        )
        index = len(attempts) + 1
        attempts.append({"focus": focus, "chunk_id": chunk.id})
        return StudyAgentRun(
            draft=GeneratedQuestionDraft(
                question=f"第 {index} 版：为什么二级索引查询可能需要回表？",
                expected_answer="二级索引叶子节点保存主键，查询其他列时要回聚簇索引。",
                rubric=["指出二级索引保存主键", "说明需要回表"],
                difficulty="medium",
                source_chunk_ids=[chunk.id],
            ),
            model="fake-study-model",
            tool_calls=1,
            steps=2,
        )

    monkeypatch.setattr(
        "app.study_workflow.run_study_agent",
        fake_run,
    )


def create_session(client, headers, document_id, focus="回表和二级索引"):
    response = client.post(
        f"/documents/{document_id}/study-sessions",
        json={"focus": focus},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_session_waits_for_confirmation_and_records_events(client, monkeypatch):
    attempts = []
    configure_agent(monkeypatch, attempts)
    headers = auth_headers(client, "session-wait@example.com")
    document_id = create_document(client, headers)

    body = create_session(client, headers, document_id)

    assert body["status"] == "waiting_user"
    assert body["document_id"] == document_id
    assert body["revision_count"] == 0
    assert body["step_count"] == 1
    assert body["draft"]["question"].startswith("第 1 版")
    assert body["sources"][0]["chunk_id"] == body["draft"]["source_chunk_ids"][0]
    assert body["model"] == "fake-study-model"
    assert body["tool_calls"] == 1
    assert body["agent_steps"] == 2
    assert body["question_id"] is None

    questions = client.get(
        f"/documents/{document_id}/questions",
        headers=headers,
    )
    assert questions.status_code == 200
    assert questions.json() == []

    listed = client.get(
        f"/documents/{document_id}/study-sessions",
        headers=headers,
    )
    assert listed.status_code == 200
    assert [item["id"] for item in listed.json()] == [body["id"]]

    with fastapi_app.state.study_session_factory() as session:
        event_types = session.scalars(
            select(StudySessionEvent.event_type).where(
                StudySessionEvent.session_id == body["id"]
            )
        ).all()
    assert "session_created" in event_types
    assert "session_started" in event_types
    assert "draft_generated" in event_types
    assert attempts[0]["focus"] == "回表和二级索引"


def test_accept_persists_question_and_prevents_duplicate_resume(client, monkeypatch):
    attempts = []
    configure_agent(monkeypatch, attempts)
    headers = auth_headers(client, "session-accept@example.com")
    document_id = create_document(client, headers)
    created = create_session(client, headers, document_id)

    response = client.post(
        f"/study-sessions/{created['id']}/resume",
        json={"action": "accept"},
        headers=headers,
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "completed"
    assert body["question_id"] is not None
    assert body["draft"]["source_chunk_ids"] == [
        body["sources"][0]["chunk_id"]
    ]

    questions = client.get(
        f"/documents/{document_id}/questions",
        headers=headers,
    )
    assert questions.status_code == 200
    assert len(questions.json()) == 1
    assert questions.json()[0]["id"] == body["question_id"]

    with fastapi_app.state.study_session_factory() as session:
        question = session.get(Question, body["question_id"])
        assert question is not None
        assert question.question_type == "text"
        assert question.reference_answer
        assert question.difficulty == "medium"

    duplicate = client.post(
        f"/study-sessions/{created['id']}/resume",
        json={"action": "accept"},
        headers=headers,
    )
    assert duplicate.status_code == 409


def test_revision_loops_with_feedback_then_accepts_latest_draft(client, monkeypatch):
    attempts = []
    configure_agent(monkeypatch, attempts)
    headers = auth_headers(client, "session-revise@example.com")
    document_id = create_document(client, headers)
    created = create_session(client, headers, document_id)

    revised = client.post(
        f"/study-sessions/{created['id']}/resume",
        json={"action": "revise", "feedback": "请更聚焦回表成本"},
        headers=headers,
    )

    assert revised.status_code == 200, revised.text
    body = revised.json()
    assert body["status"] == "waiting_user"
    assert body["revision_count"] == 1
    assert body["step_count"] == 2
    assert body["draft"]["question"].startswith("第 2 版")
    assert "请更聚焦回表成本" in attempts[1]["focus"]

    accepted = client.post(
        f"/study-sessions/{created['id']}/resume",
        json={"action": "accept"},
        headers=headers,
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["status"] == "completed"

    questions = client.get(
        f"/documents/{document_id}/questions",
        headers=headers,
    )
    assert questions.status_code == 200
    assert len(questions.json()) == 1
    assert questions.json()[0]["que"].startswith("第 2 版")


def test_cancel_stops_without_saving_question(client, monkeypatch):
    attempts = []
    configure_agent(monkeypatch, attempts)
    headers = auth_headers(client, "session-cancel@example.com")
    document_id = create_document(client, headers)
    created = create_session(client, headers, document_id)

    response = client.post(
        f"/study-sessions/{created['id']}/resume",
        json={"action": "cancel"},
        headers=headers,
    )

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "cancelled"
    questions = client.get(
        f"/documents/{document_id}/questions",
        headers=headers,
    )
    assert questions.status_code == 200
    assert questions.json() == []

    after_cancel = client.post(
        f"/study-sessions/{created['id']}/resume",
        json={"action": "accept"},
        headers=headers,
    )
    assert after_cancel.status_code == 409


def test_session_is_isolated_between_users(client, monkeypatch):
    attempts = []
    configure_agent(monkeypatch, attempts)
    alice = auth_headers(client, "session-alice@example.com", "alice")
    bob = auth_headers(client, "session-bob@example.com", "bob")
    document_id = create_document(client, alice)
    created = create_session(client, alice, document_id)

    assert client.get(
        f"/study-sessions/{created['id']}",
        headers=bob,
    ).status_code == 404
    assert client.post(
        f"/study-sessions/{created['id']}/resume",
        json={"action": "accept"},
        headers=bob,
    ).status_code == 404


def test_revision_limit_is_enforced(client, monkeypatch):
    attempts = []
    configure_agent(monkeypatch, attempts)
    headers = auth_headers(client, "session-limit@example.com")
    document_id = create_document(client, headers)
    created = create_session(client, headers, document_id)

    for index in range(2):
        response = client.post(
            f"/study-sessions/{created['id']}/resume",
            json={"action": "revise", "feedback": f"修改意见 {index + 1}"},
            headers=headers,
        )
        assert response.status_code == 200, response.text
        assert response.json()["revision_count"] == index + 1

    blocked = client.post(
        f"/study-sessions/{created['id']}/resume",
        json={"action": "revise", "feedback": "再改一次"},
        headers=headers,
    )
    assert blocked.status_code == 409
    assert len(attempts) == 3


def test_new_graph_instance_resumes_same_checkpoint(client, monkeypatch):
    attempts = []
    configure_agent(monkeypatch, attempts)
    headers = auth_headers(client, "session-recover@example.com")
    document_id = create_document(client, headers)
    created = create_session(client, headers, document_id)

    session_factory = fastapi_app.state.study_session_factory
    replacement = StudyWorkflowService(
        session_factory,
        build_study_graph(
            session_factory,
            fastapi_app.state.study_checkpointer,
        ),
    )
    fastapi_app.dependency_overrides[get_study_service] = lambda: replacement

    response = client.post(
        f"/study-sessions/{created['id']}/resume",
        json={"action": "accept"},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "completed"


def test_sqlite_checkpointer_survives_new_connection(
    client,
    monkeypatch,
    tmp_path,
):
    attempts = []
    configure_agent(monkeypatch, attempts)
    headers = auth_headers(client, "session-sqlite@example.com")
    document_id = create_document(client, headers)
    session_factory = fastapi_app.state.study_session_factory
    checkpoint_path = tmp_path / "study-checkpoints.db"

    async def sqlite_service():
        async with AsyncSqliteSaver.from_conn_string(
            str(checkpoint_path)
        ) as checkpointer:
            yield StudyWorkflowService(
                session_factory,
                build_study_graph(session_factory, checkpointer),
            )

    fastapi_app.dependency_overrides[get_study_service] = sqlite_service

    created = create_session(client, headers, document_id)
    assert checkpoint_path.exists()

    response = client.post(
        f"/study-sessions/{created['id']}/resume",
        json={"action": "accept"},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "completed"
    assert response.json()["question_id"] is not None
