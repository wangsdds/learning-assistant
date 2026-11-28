# 部署说明（Ubuntu 22.04）

目标服务器：`your-server-ip-or-domain`（部署时替换为实际地址）

运行环境要求 **Python 3.13**。Ubuntu 22.04 自带的 Python 3.10 无法安装 PydanticAI 2.75（要求 Python >= 3.11），因此 `bootstrap.sh` 使用 uv 安装独立的 Python 3.13，不替换系统 Python。

## 架构

```text
浏览器 / Swagger
        ↓ :80
      Nginx
        ↓ 127.0.0.1:8000
   Uvicorn + FastAPI
        ↓
  SQLite (/var/lib/learning-assistant/app.db)
        └── LangGraph checkpoint (/var/lib/learning-assistant/study_checkpoints.db)
```

## 首次部署

把项目上传到服务器后，在项目目录执行：

```bash
sudo bash deploy/bootstrap.sh
```

脚本会完成：

- 安装 Python、venv、Nginx
- 通过 `uv` 安装 Python 3.13，并创建项目虚拟环境
- 安装依赖
- 生成 `.env` 和随机 `SECRET_KEY`
- 在 `/var/lib/learning-assistant/app.db` 执行 Alembic 迁移
- 安装并启动 systemd 服务
- 安装 Nginx 反向代理并启用 80 端口

## 验证

```bash
systemctl status learning-assistant --no-pager
curl http://127.0.0.1:8000/health
curl -I http://127.0.0.1/
sudo nginx -t
```

公网访问：

```text
http://your-server-ip-or-domain/ui/
http://your-server-ip-or-domain/docs
```

## 启用智能出题

在 `/opt/learning-assistant/.env` 中加入：

```text
DEEPSEEK_API_KEY=your-key
```

或者使用其他 OpenAI 兼容服务：

```text
LLM_API_KEY=your-key
LLM_BASE_URL=https://api.openai.com/v1
LLM_MODEL=gpt-4o-mini
```

修改后执行 `systemctl restart learning-assistant`。未配置密钥时，手工建题和答题功能仍可用，智能出题接口会返回 503。

LangGraph 会话状态默认写到业务库同目录；也可以通过 `STUDY_CHECKPOINT_DB` 指定独立路径。部署时必须保证运行用户可写该目录。

## 更新

上传新代码后：

```bash
cd /opt/learning-assistant
set -a
. ./.env
set +a
.venv/bin/python -m alembic upgrade head
sudo systemctl restart learning-assistant
sudo systemctl reload nginx
```

## Python 3.10 升级到 3.13

如果服务器仍在使用 Python 3.10：

```bash
cd /opt/learning-assistant
sudo systemctl stop learning-assistant

tar czf /var/backups/learning-assistant/app-code-before-python313.tar.gz \
  --exclude=.venv --exclude=.env -C /opt/learning-assistant .
cp -a /var/lib/learning-assistant/app.db \
  /var/backups/learning-assistant/app.db-before-python313

python3 -m venv .uv-bootstrap
.uv-bootstrap/bin/pip install uv
UV_PYTHON_INSTALL_DIR=/opt/uv-python .uv-bootstrap/bin/uv python install 3.13
UV_PYTHON_INSTALL_DIR=/opt/uv-python .uv-bootstrap/bin/uv venv \
  --python 3.13 .venv313
UV_PYTHON_INSTALL_DIR=/opt/uv-python .uv-bootstrap/bin/uv pip install \
  --python .venv313/bin/python -r requirements.txt

# 不要直接把 .venv313 改名为 .venv，console script 的 shebang 会失效
mv .venv .venv310-backup-$(date +%Y%m%d)
ln -s .venv313 .venv

set -a
. ./.env
set +a
.venv/bin/python -m alembic upgrade head
sudo systemctl start learning-assistant
```

## 日志

```bash
journalctl -u learning-assistant -f
sudo tail -f /var/log/nginx/access.log
sudo tail -f /var/log/nginx/error.log
```

## 注意

- 不要把 `.env` 提交到 Git
- `SECRET_KEY` 必须使用随机值，不能沿用开发默认值
- 当前使用 SQLite，适合 MVP 演示；后续可切 PostgreSQL
- 备份时同时保留 `app.db` 和 `study_checkpoints.db`，否则人工确认中的会话无法恢复
- 资料全文检索依赖 SQLite FTS5；切换 PostgreSQL 后会使用词项回退，向量检索属于后续阶段
- 阿里云安全组需放行 `80/443`，SSH `22` 建议只对自己 IP 开放
