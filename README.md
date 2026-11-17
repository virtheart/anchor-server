# anchor-server

Anchor 后端。当前是基础骨架：配置、依赖客户端、健康检查、Alembic。业务模块尚未实现。

## 依赖版本

- Python 3.13
- FastAPI / Uvicorn
- PostgreSQL 18（宿主机 5433，见 `../anchor-deploy`）
- Redis 8（6379）
- Meilisearch v1.57（宿主机 7701）
- RabbitMQ 4.4（5672 / 15672）
- S3：Sealos `objectstorageapi.bja.sealos.run`，桶 `d83cdm8e-anchor-dev`

## 启动

```bash
cd anchor-server

uv sync
uv run alembic upgrade head
uv run uvicorn app.main:app \
  --reload \
  --host 127.0.0.1 \
  --port 8000 \
  --proxy-headers \
  --forwarded-allow-ips='*'
```

## 接口

- 存活：`GET http://127.0.0.1:8000/api/health`
- 依赖连通性：`GET http://127.0.0.1:8000/api/health/deps`
- OpenAPI 文档：`http://127.0.0.1:8000/api/docs`
- OpenAPI JSON：`http://127.0.0.1:8000/api/openapi.json`

`/api/health/deps` 会把 PostgreSQL、Redis、Meilisearch、RabbitMQ 视为关键依赖，任一失败返回 503；S3 只报告状态，不影响核心接口可用性。

## 域名与代理

公开访问统一走 `https://todo.virtheart.com`：

| 路径 | 目标 |
|---|---|
| `/` 及其他前端路由 | Next.js `127.0.0.1:7101` |
| `/api` | **后端 `127.0.0.1:8000`** |
| `/api/ws` | **后端 `127.0.0.1:8000`（必须支持 WebSocket Upgrade）** |

当前代理面板里 `/api` 指向 `127.0.0.1:7101`，需要改成 `127.0.0.1:8000`。`/api/ws` 也要显式转发到 8000；Next.js 的 rewrites 不能代理 WebSocket 升级。

代理需要**保留 `/api` 前缀**。如果代理会剥离前缀，把 `.env` 的 `API_PREFIX` 改为空字符串，并同步调整路由挂载。

## 测试

```bash
uv run pytest
uv run ruff check .
```

## AI 依赖

AgentScope 放在可选依赖组，避免基础 API 被模型和向量依赖拖重：

```bash
uv sync --extra ai
```
