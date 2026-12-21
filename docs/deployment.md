# 环境、部署与排错

## 环境与资源边界

Windows 可开发 API 和前端。PDF Worker 依赖 Linux 的文件锁、进程组和子进程保护。下列命令从 Linux 项目根目录执行，服务器的 `/workspace` 路径不适用于 Windows。

2026-11-13 独立部署使用以下环境。复现前重新检查端口、认证、目录权限、GPU 占用和依赖版本。历史地址不代表服务当前在线。

| 组件 | 验收环境与用途 |
| --- | --- |
| 系统 | Ubuntu 22.04.5，20 核，90 GiB 内存，单卡 RTX 4090，49140 MiB |
| 工具链 | conda py312（Python 3.12.11），Node.js 22.23.5，npm 10.9.10。前端支持 Node.js 20.19+ 的 20.x 或 22.12+ |
| 应用 | FastAPI 127.0.0.1:8001，独立 Nginx 127.0.0.1:18080，静态文件与同源 `/api/` 代理 |
| MySQL | 项目私有 8.0.46，127.0.0.1:13306，独立数据目录与账号。代码默认端口为 3306 |
| Kafka | 共享 9092，项目解析与失败 Topic 各 3 个分区，独立消费组 |
| Elasticsearch | 共享 8.15.3，9200，项目专属基础索引与向量别名，standard 分词 |
| 模型 | 问答 8100、向量 8102、重排 8103、MinerU 专用推理 8104，详见[模型指南](models.md) |
| 文件 | 私有配置 `runtime/deployment/project.env`（0600），共用数据目录 `runtime/deployment/data` |

环境检查优先只读。使用项目专属资源，不启动、停止或重载共享实例。当前无鉴权和公网 TLS，仅限可信网络，可经已有 SSH 通道访问。非 root 权限和开机托管尚未完成，`infra/systemd` 中仅提供模板。

## 首次部署

### 准备依赖与配置

在获准使用的 py312 环境准备依赖，避免覆盖共享推理环境已有的软件包。运行依赖见 `backend/requirements.txt`，需要测试时使用 `requirements-dev.txt`。后端依赖不包含全部模型运行时。

```bash
conda activate py312
python -m pip install -r backend/requirements-dev.txt
cp -n .env.example .env
```

填写[配置](configuration.md)，选择独立部署文件时在每个终端设置 `RAG_ENV_FILE`。确认 API 和 Worker 都能读写同一 `DATA_DIR`，并为临时文件和模型预留空间。用 `bash scripts/check_environment.sh` 核对环境和连通性。

### 初始化项目资源

1. 按[数据库指南](database.md)配置专用库和账号，执行 Alembic 升级。私有实例可使用 `scripts/start_private_mysql.py`，仅首次创建全新独立目录时使用 `--initialize`。指定回环地址、非 3306 端口和非 root 业务账号。保管好目录内的管理凭据。
2. 确认共享 Kafka 可用并设置互不相同的项目 Topic 后，运行 `bash infra/kafka/topics.sh`。该脚本只创建缺失的项目 Topic，默认 3 分区、1 副本。
3. 确认 ES 地址和 `ES_INDEX` 为本项目目标。启动器要求基础索引已可搜索。获授权后可在根目录执行下面的命令，按 Worker 同一逻辑创建索引或补充证据字段映射。

```bash
(cd backend && python -c 'from app.core.config import get_settings; from app.services.elasticsearch_store import ElasticsearchStore; ElasticsearchStore(get_settings()).ensure_index()')
```

### 准备模型和前端

- 按[模型指南](models.md)准备本地权重、评分模板与 MinerU YAML。先以 BM25 运行，再按[向量与重排指南](vector-retrieval.md)验证和切换。
- `bash scripts/build_frontend.sh` 执行 npm ci 和构建，输出到 `frontend/dist`。检查 Nginx 静态路径、上传体积和代理超时，确保 `/api/` 覆盖图片及 PDF 请求。
- 独立 Nginx 默认配置在 `runtime/deployment/nginx/nginx.conf`。启动器仅在配置缺失时生成。已有配置须与 `--web-port` 一致，不会自动加载共享站点。

## 启动与停止

### 已初始化的部署

```bash
bash start.sh --check
bash start.sh
```

指定配置和就绪等待上限时，改用 `bash start.sh --env-file runtime/deployment/project.env --timeout 600`。

- 解释器默认为 `/usr/local/miniconda3/envs/py312/bin/python`，可用 `PYTHON` 覆盖。配置文件选择见[加载规则](configuration.md#加载规则)。
- 启动器跳过健康服务，端口冲突时报告失败。仅自动重启已有 `project-mysql.json` 标记且配置匹配的私有 MySQL。Kafka、ES 和专属资源仅检查，不执行迁移或回填。
- 始终检查问答模型。advanced 档检查 MinerU VLM，`VECTOR_ENABLED=true` 或 hybrid 时检查 Embedding，`RERANK_ENABLED=true` 时检查 Reranker。Redis 不参与启动。
- API 检查数据库就绪，投递器和 Worker 仅检查同目录及配置的进程。Nginx 检查页面和代理。成功后仍需[业务复验](verification.md)。
- 新进程在后台运行。中断或超时保留已启动进程，排错后可重跑。启动和停止共用项目文件锁，不能同时执行。

### 安全停止

```bash
bash stop.sh --check       # 预览，也可用 --dry-run
bash stop.sh               # 确认目标后执行
```

按项目独立 Nginx、API、投递器、Worker、私有 MySQL 的顺序退出。保留全部模型和共享服务。默认每个模块等待 `MINERU_TIMEOUT_SECONDS + 120` 秒，可用 `--timeout` 调整。超时或失败即停止后续操作，不强杀。

脚本先核实进程身份、目录和配置，再用 Linux pidfd 固定目标。自定义 `--mysql-directory`、`--mysql-binary`、`--nginx-config`、`--web-port` 时启停须一致。检测到旧监督器或无法确认归属时会拒绝停止，需通过对应监督器管理。其他配置还有应用运行时保留数据库。

启停命令返回 0 表示所选操作成功，1 表示检查失败或未完成，130 表示中断。`--check` 不执行实际启停。

## 本地开发与独立进程

- Windows 在项目根目录运行 `.\scripts\dev.ps1` 启动 API。Linux 使用 `bash scripts/start_api.sh`。无数据库时仅可检查进程健康。
- 前端在 `frontend` 目录执行 `npm ci` 和 `npm run dev`，`VITE_DEV_API_TARGET` 指向开发 API。
- Linux 可分别运行 `bash scripts/start_dispatcher.sh` 和 `bash scripts/start_worker.sh`，或用 `bash scripts/dev.sh` 前台监督应用。避免与一键启动重复运行。

## 日志与排错

应用按行向 stderr 写 JSON，包括 UTC 时间、级别、logger、request_id 和消息。按 `X-Request-ID` 关联 API 日志，后台任务还需按时间和任务 ID 核对。禁止输出正文、凭据或原始 SQL。

| 位置 | 用途 |
| --- | --- |
| `runtime/deployment/logs/` | 启动器按模块追加日志，可用 `--log-dir` 改写。已有进程仍沿用原输出位置 |
| `runtime/deployment/nginx/` | access.log 和 error.log，检查静态资源、代理错误、超时及 413 |
| `runtime/deployment/mysql/mysql.log` | 私有实例启动与运行错误 |
| `DATA_DIR/tmp/tasks/<task_id>/<lease_token>/` | CLI 的 stdout.log 和 stderr.log，任务结束会清理，没有长期归档 |

```bash
tail -n 100 -F runtime/deployment/logs/{api,dispatcher,worker}.log
rg -n 'ERROR|Lease|MinerU' runtime/deployment/logs/
```

- **等待解析**　查 `GET /api/tasks/{task_id}` 的阶段、尝试次数及下次重试时间，再查投递器、Kafka 和 Worker。
- **解析失败**　结合持久化错误摘要核对 MinerU、磁盘权限、索引映射和向量目标。advanced 档同时查 `mineru-vlm.log`。
- **问答失败**　检查 `assistant_message.error`、`/api/search` 返回值和 `vlm.log`、`embedding.log`、`reranker.log`。重排降级时仍可能有有效回答。
- **页面异常**　先查浏览器 Network，再对照 Nginx 访问和错误日志。手工运行的进程默认输出到终端，需要时单独配置重定向和日志轮转。
