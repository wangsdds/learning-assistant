# 学习助手全栈｜简历与面试材料

## 一句话项目介绍

基于 FastAPI + SQLAlchemy 构建的多用户学习助手，支持学习计划、资料管理、FTS5 检索、PydanticAI StudyAgent、LangGraph 可恢复学习会话、结构化题目生成、文本题 AI 批改和记录回看，使用 JWT 认证并按用户隔离数据。

## 技术栈

Python 3.13、FastAPI、SQLAlchemy 2.0、Alembic、SQLite / PostgreSQL、SQLite FTS5、PydanticAI 2.75、LangGraph 1.2、DeepSeek / OpenAI 兼容 API、JWT、bcrypt、pytest、Swagger/OpenAPI、HTML/CSS/JavaScript

## 简历项目栏（可直接使用）

- 设计并实现多用户学习助手全栈应用，覆盖注册登录、学习计划、资料、题目、AI 出题、StudyAgent、多轮学习会话、自动批改和答题记录等核心模块，提供 22 条路径 / 27 个 REST 操作。
- 基于 JWT + bcrypt 实现认证与密码安全存储，所有业务查询按当前用户过滤；跨用户访问统一返回 404，避免泄露资源存在性。
- 使用 SQLAlchemy 2.0 ORM 与 Alembic 管理 9 张业务表及外键级联，补充外键索引；在 5 万行测试数据上将关联查询从约 12.86ms 降至 0.138ms。
- 实现资料切片与 SQLite FTS5 检索，短查询自动降级为词项匹配；调用 DeepSeek / OpenAI 兼容模型生成带标准答案、rubric、难度和引用来源的结构化题目草稿。
- 基于 PydanticAI 实现类型化 StudyAgent，将资料检索和题目草稿生成封装为工具；通过 `RunContext` 注入用户身份和文档归属，使用结构化输出与 `output_validator` 限制引用来源，并设置请求步数、工具调用次数和超时上限。
- 基于 LangGraph 将 StudyAgent 升级为可暂停、恢复的多轮学习会话：用 `StateGraph` 编排 prepare / draft / review / save，`interrupt` 等待人工接受、修订或取消，`AsyncSqliteSaver` 持久化 thread 状态；限制最多 3 次生成、2 次修订，并用 `study_sessions` / `study_session_events` 记录业务状态和操作轨迹。
- 实现文本题 AI 批改：服务端隐藏参考答案，按 rubric 输出 0-100 分、命中点、遗漏点和改进建议，并将评分明细持久化到作答历史。
- 使用 `APIRouter` 按领域拆分用户、资料、题目、答题、计划、RAG、StudyAgent 和会话模块，并通过 pytest + 内存 SQLite + 临时 SQLite checkpointer 构建 64 个测试，覆盖认证、隔离、Agent 工具轨迹、来源校验、暂停恢复、修订上限、草稿入库和 AI 批改。
- 提供原生 JavaScript 浏览器 UI，覆盖登录注册、学习计划、资料、建题、答题和历史回看；通过 Nginx + systemd 部署到云服务器。

## 面试讲解提纲

### 1. 用户隔离

- `user_id` 从 JWT 的当前用户中获取，不接受客户端传入。
- 查询资料、题目、答案、计划时都带当前用户条件。
- 访问别人的资源返回 404，而不是 403，避免暴露资源是否存在。

### 2. 数据一致性

- 9 张业务表通过外键和 `ON DELETE CASCADE` 建立关联；其中 `study_sessions` / `study_session_events` 保存 LangGraph 会话状态与操作轨迹。
- SQLite 默认不启用外键检查，因此在每个连接上执行 `PRAGMA foreign_keys=ON`。
- 邮箱唯一性依赖数据库约束，捕获 `IntegrityError` 后回滚并返回 409，避免“先查再插”的竞态。

### 3. 测试与重构

- 每个测试使用独立的内存 SQLite，通过 `dependency_overrides` 替换真实数据库。
- 端到端测试覆盖：注册 → 登录 → 计划 → 资料 → 出题 → 答题 → 回看。
- 先用测试锁定行为，再把单体 `main.py` 拆成多个 router；当前全套为 64 passed。

### 4. 检索、结构化出题与批改

- 资料写入后按长度和句界切成重叠片段，使用 FTS5 trigram 索引；中文短查询不足三个字符时回退到词项匹配。
- 出题前只把当前用户、当前资料的相关片段交给模型，要求返回严格 JSON；服务端用 Pydantic 校验结构，并过滤不属于检索结果的来源 ID。
- StudyAgent 通过 `StudyDeps` 注入 `Session`、`user_id` 和 `document_id`，模型只能调用只含 `query` 参数的 `search_documents`，不能自行指定用户或文档。
- Agent 第一轮调用检索工具，第二轮返回 `GeneratedQuestionDraft`；`output_validator` 检查 `source_chunk_ids` 是否全部来自本轮检索，不合法时抛出 `ModelRetry`。
- 运行层使用 `UsageLimits(request_limit=4, tool_calls_limit=6)` 和 `tool_timeout=20` 限制自循环、工具滥用和慢调用。
- 模型只负责生成草稿和批改建议，不直接写数据库；草稿需要用户确认后才写入正式题表，参考答案与 rubric 不通过列表接口返回。
- 批改只依据参考答案和 rubric 评分；密钥保存在服务端环境变量，资料文本和学生答案都被视为不可信输入，Prompt 明确要求忽略其中的指令。

### 5. LangGraph 多轮会话

- 业务表保存用户可见的 `status`、草稿、来源、`step_count`、`revision_count` 和事件；checkpoint 保存节点执行状态。
- 图状态只放 `session_id`、草稿、来源和计数等可序列化数据，不把 SQLAlchemy `Session` 或 ORM 对象放进去；节点每次按 ID 重新查库。
- `thread_id` 由服务端用会话 ID 生成，客户端不能指定用户或 thread；简历接口先校验会话归属，再调用 `ainvoke`。
- `review` 节点用 `interrupt` 暂停，`Command(resume={action, feedback})` 恢复；接受后写入正式题，修订带反馈重新生成，取消直接结束。
- 修订上限在路由和图条件边两层校验；checkpointer 使用 SQLite，新连接可以继续未完成会话。

### 6. 当前边界

已完成 FTS5 检索、RAG 结构化出题、PydanticAI 受限 StudyAgent、LangGraph 可暂停/恢复的学习会话、草稿入库和基于 rubric 的文本题 AI 批改。当前 Agent 的决策范围仍受后端状态机和人工确认约束，不是开放域自主规划，也不是多 Agent 协作；向量检索、流式返回，以及 PostgreSQL/Docker 的生产级部署尚未实现。面试时应明确区分“受控多轮 Agent”与“自主多 Agent”。

## 演示顺序

```powershell
# 1. 运行闭环演示
python tools/demo_flow.py

# 2. 运行测试
pytest -q

# 3. 启动服务并打开浏览器 UI
.\run_api.ps1
# http://127.0.0.1:8000/ui/
# API 文档：http://127.0.0.1:8000/docs
```

## 简历投递时的项目一句话

> 独立开发多用户学习助手全栈应用，使用 FastAPI + SQLAlchemy + JWT 实现计划、资料、FTS5 检索、PydanticAI StudyAgent、LangGraph 可恢复学习会话、RAG 结构化出题、文本题 AI 批改与答题闭环，配套浏览器 UI、云服务器部署、数据库迁移和 64 个自动化测试。
