# 配置与运行限制

配置定义见 [Settings](../backend/app/core/config.py)，完整样例见 [.env.example](../.env.example)。下列为代码默认值，部署可覆盖。

## 加载规则

- 字段优先级为显式 Settings 参数、进程环境变量、所选环境文件、代码默认值。未知字段会被忽略，需检查变量拼写。
- 应用默认读取项目根目录 `.env`。通过 `RAG_ENV_FILE` 选择其他文件时只读该文件，文件缺失会报错。不要用 shell 执行配置文件。
- `start.sh` 与 `stop.sh` 依次选择 `--env-file`、`RAG_ENV_FILE`、已有的 `runtime/deployment/project.env`、根目录 `.env`。启动脚本将选定文件传给新进程。
- 配置在进程内缓存，相对路径按项目根目录解析。修改后重启受影响的进程，启动器会跳过已运行的服务。
- 私有环境文件禁止提交。`VITE_*` 对浏览器可见，不得存储凭据。`CORS_ORIGINS` 为 JSON 数组，默认 `[]`。

## 服务与存储

| 配置 | 默认值与用途 |
| --- | --- |
| `APP_HOST` / `APP_PORT` | 127.0.0.1 / 8001 |
| `DATA_DIR` | data，API 与 Worker 共享，需可读写 |
| `MYSQL_HOST` / `MYSQL_PORT` | localhost / 3306，账号和数据库见[数据库指南](database.md) |
| `KAFKA_BOOTSTRAP_SERVERS` | localhost:9092，单独配置 `KAFKA_PDF_TOPIC`、`KAFKA_FAILED_TOPIC` 和 `KAFKA_CONSUMER_GROUP` |
| `ES_URL` / `ES_INDEX` | http://localhost:9200 / multimodal-rag-chunks-v1 |
| `ES_ANALYZER` / `ES_TIMEOUT_SECONDS` / `ES_BULK_BATCH_SIZE` | standard / 30 秒 / 200，启用 IK 前先验证分词器 |
| `LOG_LEVEL` / `LOG_DIR` | INFO / logs。应用 JSON 日志写 stderr，目录不会自动收集日志，见[日志与排错](deployment.md#日志与排错) |

`DATA_DIR` 下的 `uploads/` 保存原件，`parsed/` 保存版本化产物，`tmp/` 用于临时文件和[补偿记录](database.md#上传文件补偿)。multipart 溢出还会使用系统临时目录。

**Redis 为预留配置。** `redis_cache.py` 尚无业务实现。默认 localhost:6379、DB 0、`REDIS_KEY_PREFIX=multimodal-rag:`。后续仅使用项目命名空间做缓存或辅助协调，任务状态以 MySQL 为准。

## 限制与默认值

| 配置 | 默认值/含义 |
| --- | --- |
| `UPLOAD_MAX_FILES` | 10 个 PDF/批 |
| `UPLOAD_MAX_FILE_BYTES` | 52428800（50 MiB） |
| `UPLOAD_MAX_REQUEST_BYTES` | 209715200（200 MiB，含 multipart 开销） |
| `ZIP_MAX_ENTRIES` | 10000 个归档项 |
| `ZIP_MAX_ENTRY_BYTES` | 104857600（单项 100 MiB） |
| `ZIP_MAX_UNCOMPRESSED_BYTES` | 1073741824（累计 1 GiB） |
| `ZIP_MAX_COMPRESSION_RATIO` | 100，逐项限制压缩比，拒绝压缩大小为零但内容非空的条目 |
| `TASK_MAX_RETRIES` | 3，不含首次，最多 4 次实际执行；新任务持久化预算快照 |
| `TASK_RETRY_BASE_SECONDS` / `TASK_RETRY_MAX_SECONDS` | 指数退避 5～300 秒 |
| `TASK_LEASE_SECONDS` / `TASK_HEARTBEAT_SECONDS` | 120 / 30 秒；租约必须大于两倍心跳 |
| `OUTBOX_MAX_RETRIES` / `OUTBOX_LEASE_SECONDS` | 10 / 60 秒；投递器租约与解析租约独立 |
| `OUTBOX_POLL_SECONDS` / `OUTBOX_BATCH_SIZE` | 1 秒 / 20 条；投递器和崩溃恢复轮询节奏 |
| `KAFKA_PUBLISH_TIMEOUT_SECONDS` | 10 秒；分别限制 bootstrap、等待入队、请求和 broker 确认；整个 publish 可能包含连续阶段，不是全调用总时限 |
| `KAFKA_SESSION_TIMEOUT_MS` / `KAFKA_HEARTBEAT_INTERVAL_MS` | 10000 / 3000；session 必须超过两倍 heartbeat，须在 broker 允许范围内；独立于 MySQL 任务租约 |
| `KAFKA_CONSUMER_POLL_SECONDS` | 1 秒；Worker 单次 poll 等待 |
| `KAFKA_MAX_POLL_INTERVAL_MS` | 3600000；单位为毫秒 |
| `MINERU_TIMEOUT_SECONDS` / `MINERU_MAX_CONCURRENCY` | 1800 秒 / 1 |
| `MINERU_DEVICE_MODE` / `MINERU_OFFLINE` / `MINERU_CPU_THREADS` | 可选 cpu/cuda（未设时沿用 MinerU 自动选择）/ false / 2；Worker 向 CLI 传设备、离线和 CPU 线程环境 |
| `MINERU_VLM_GPU_MEMORY_UTILIZATION` / `MINERU_VLM_MAX_MODEL_LEN` / `MINERU_VLM_MAX_NUM_SEQS` | 0.18 / 8192 / 2；专用 VLM 启动入口使用，端口与模型名来自 MINERU_CONFIG 的 model.vlm |
| `LLM_MODEL_PATH` / `LLM_GPU_MEMORY_UTILIZATION` / `LLM_MAX_NUM_SEQS` | models/Qwen3.5-4B / 0.32 / 2；项目本地 VLM 启动入口使用，端口取 LLM_BASE_URL |
| `IMAGE_MAX_UPLOAD_FILES` / `IMAGE_MAX_FILE_BYTES` | 4 张 / 每张 10 MiB |
| `IMAGE_MAX_PIXELS` / `IMAGE_MAX_EDGE` | 原图 20000000 像素 / 模型输入最大边 2048 |
| `IMAGE_MAX_CONTEXT_COUNT` / `IMAGE_MAX_CONTEXT_BYTES` | 用户和检索图合计 8 张 / 模型输入图合计 20 MiB |
| `IMAGE_TOKEN_BUDGET` | 4096，实际消耗依模型图片处理器估算 |
| `RAG_CONTEXT_TOKEN_BUDGET` / `LLM_MAX_OUTPUT_TOKENS` | 输入 12000 / 输出 2048；实际总窗口需要服务器模型验证 |
| `MYSQL_CONNECT_TIMEOUT_SECONDS` | 连接、读取、写入超时各 3 秒 |
| `MYSQL_POOL_SIZE` / `MYSQL_POOL_RECYCLE_SECONDS` | 5 / 1800 秒，开启 pool_pre_ping |
| `REDIS_CACHE_TTL_SECONDS` | 60 秒，预留 |
| `LLM_TIMEOUT_SECONDS` | 120 秒 |
| `LLM_CONTEXT_WINDOW_TOKENS` | 16384；输入预算 + 输出上限不得超过此值，须与实际模型窗口一致 |
| `RETRIEVAL_TOP_K` | 6，问答召回上限，范围 1～30 |

单文件与单个 ZIP 条目不得超过各自总量限制。`MINERU_COMMAND` 默认 `mineru-kit`，`MINERU_TIER` 默认 advanced。`MINERU_WORKING_DIR` 仅保留兼容，实际 cwd 按租约隔离。详见[模型配置](models.md)。

## 图片与上下文

- `LLM_VISION_ENABLED=false`。启用前用真实图片验证。应用图片上限须匹配模型服务，历史验收为 4 张，代码默认 8 张未做最大负载验收。
- 上传张数上限不得超过上下文张数上限。保留原件，模型使用去除 EXIF 的 JPEG data URL。按 `ceil(width/28) × ceil(height/28) + 32` 估算每张图的 token。
- 优先容纳用户图片，再按证据顺序选择文档图片。用户图片或必要证据无法容纳时报告预算错误。输入预算须为文字留出空间，输入与输出预算之和不能超过模型窗口。
- 检索默认 `RETRIEVAL_MODE=bm25`、`VECTOR_ENABLED=false`、`RERANK_ENABLED=false`。参数和切换步骤见[检索指南](vector-retrieval.md)。

## 前端

`GET /api/capabilities` 提供视觉开关和上传限制。`VITE_API_BASE_URL` 控制 API 地址，代理需保留同源图片路径。`VITE_POLL_INTERVAL_MS` 默认 3000 毫秒，低于 1000 或非法时回退到默认值。Vite 变量变更后重启开发服务器或重新构建。
