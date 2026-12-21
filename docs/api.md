# HTTP API 契约

前缀为 `/api`。运行时可访问 `/api/docs`。请求和响应以 [Pydantic 定义](../backend/app/schemas/) 为准，与[前端类型](../frontend/src/types/)同步维护。当前没有用户鉴权和租户隔离，仅限可信网络。

## 通用约定

- JSON 使用 UTF-8，上传使用 multipart。ID 为 UUID，时间为 UTC RFC 3339，版本和物理页码从 1 开始。
- 列表查询 `?page=1&page_size=20`，每页 1～100 条，返回 `{items, page, page_size, total}`。文档和会话按创建时间及 ID 降序，消息按序号升序。超出末页返回空列表。
- 成功直接返回业务对象。错误示例如下，可用响应头 `X-Request-ID` 关联日志。`retryable` 表示稍后重试可能成功。

```json
{
  "error": {
    "code": "VERSION_CONFLICT",
    "message": "文档已有更新的解析版本，请刷新后重试",
    "retryable": false,
    "details": { "latest_version": 3 }
  },
  "request_id": "65d4e67a-a889-41a2-afef-48a341b063dc"
}
```

| HTTP | code 示例 | 行为 |
| --- | --- | --- |
| 404 | `HTTP_404`、`DOCUMENT_NOT_FOUND`、`TASK_NOT_FOUND`、`IMAGE_NOT_FOUND` | 目标不存在 |
| 409 | `VERSION_CONFLICT`、`TASK_NOT_RETRYABLE`、`IDEMPOTENCY_CONFLICT`、`REQUEST_IN_PROGRESS` | 刷新状态或使用正确幂等键；不要盲目重试 |
| 413 | `REQUEST_TOO_LARGE`、`FILE_TOO_LARGE`、`IMAGE_BUDGET_EXCEEDED` | 减少文件或图片 |
| 415 | `INVALID_FILE_TYPE` | PDF/图片签名与格式校验失败 |
| 422 | `VALIDATION_ERROR`、`FILE_COUNT_EXCEEDED`、`INVALID_DOCUMENT_SCOPE` | 参数或业务输入非法 |
| 503 | `DATABASE_NOT_READY`、`SCHEMA_NOT_READY`、`STORAGE_UNAVAILABLE`、`MODEL_UNAVAILABLE`、`VISION_NOT_READY` | 状态未就绪，错误说明是否允许稍后重试 |
| 503 | `UPLOAD_COMMIT_UNCERTAIN` | 提交结果不明，保留文件和补偿记录；retryable=false，先查询列表并核对，禁止自动重传 |

## 健康检查与前端能力

| 方法与路径 | 含义 |
| --- | --- |
| `GET /api/health` | 检查进程，200 返回 `scope=process` |
| `GET /api/health/ready` | 检查 MySQL 和迁移版本，200 返回 `scope=mysql_schema`。连接失败或缺少版本表返回 503 `DATABASE_NOT_READY`，版本不符返回 503 `SCHEMA_NOT_READY` |
| `GET /api/capabilities` | 公开配置，返回下列字段。`vision_enabled` 表示配置开关，模型仍需单独检查 |

```json
{
  "vision_enabled": false,
  "upload_max_files": 10,
  "upload_max_file_bytes": 52428800,
  "upload_max_request_bytes": 209715200,
  "image_max_upload_files": 4,
  "image_max_file_bytes": 10485760
}
```

## 上传、查询与重试

`POST /api/documents/batch` 接收重复的 `files` 字段。默认每批最多 10 份 PDF，每份 50 MiB，含 multipart 开销的总请求最多 200 MiB。

- 请求级错误直接返回 400（格式损坏）、413（总量超限）、422（数量超限）或 503（处理前数据库不可用）。
- 通过请求检查后逐文件提交，HTTP 200 仍需检查每一项。按提交顺序用从 0 开始的 `index` 区分同名文件。
- 文件名去除路径后须为 1～255 字符且无控制字符，扩展名为 .pdf，MIME 为 application/pdf 或 application/octet-stream。检查 PDF 头尾标记，具体内容由 Worker 解析。
- 批量上传无整批幂等保证。网络中断先查列表。收到 `UPLOAD_COMMIT_UNCERTAIN` 时保留原件，按[补偿流程](database.md#上传文件补偿)核对。

```json
{
  "request_id": "65d4e67a-a889-41a2-afef-48a341b063dc",
  "accepted": 0,
  "rejected": 2,
  "results": [
    { "index": 0, "filename": "a.txt", "outcome": "rejected", "status_code": 415,
      "error": { "code": "INVALID_FILE_TYPE", "message": "仅允许 PDF", "retryable": false, "details": {} } },
    { "index": 1, "filename": "large.pdf", "outcome": "rejected", "status_code": 413,
      "error": { "code": "FILE_TOO_LARGE", "message": "文件超过大小限制", "retryable": false, "details": { "max_bytes": 52428800 } } }
  ]
}
```

成功项为 `{index, filename, outcome: "accepted", status_code: 202, document: DocumentRead}`。

| 方法与路径 | 响应 |
| --- | --- |
| `GET /api/documents?page=1&page_size=20&status=processing` | `Page[DocumentRead]`，status 可选、按最新任务过滤；检索可用性独立由指针决定 |
| `GET /api/documents/{document_id}` | `DocumentRead`；不存在 404 |
| `GET /api/tasks/{task_id}` | `TaskRead`（即 latest_task 同型）；允许查询历史任务 |
| `POST /api/documents/{document_id}/retry` | 202，返回新任务 `TaskRead`；必须带 UUID `Idempotency-Key` |

| 字段 | 含义 |
| --- | --- |
| `document.id` | 一次上传生成的稳定文档 ID。文件原名仅为元数据，相同文件再次上传也生成新文档 |
| `task.id` | 一次逻辑解析任务的 UUID；同一任务的自动重试及 Kafka 重投保持不变 |
| `task.version` | 该文档的解析版本；首次为 1，人工重试创建新的任务 ID 及 `latest_version + 1` |
| `document.latest_version` | 最新创建版本，对应唯一的 `(document_id, version)` 任务；前端主状态来自该任务 |
| `document.current_searchable_version` | 当前成功并可检索的版本，首次未完成时为 null；与 latest_version 可不同 |

任务状态为 `pending → processing → completed`，终态失败为 `failed`。自动重试沿用任务，回到 pending 并提供 `next_attempt_at`。阶段为 `queued / parsing / persisting / indexing / done / failed`。
`DocumentRead` 包含 id、original_filename、size_bytes、latest_version、current_searchable_version 和 latest_task。后者为 `TaskRead`，包含 id、document_id、version、status、stage、attempts、max_retries、error 和 next_attempt_at。两者均有 created_at 和 updated_at。

人工重试仅限最新失败任务，请求体为 `{"expected_latest_version": 1}`。同键同请求返回原任务。同键异请求、版本过期或状态不允许分别返回 409 `IDEMPOTENCY_CONFLICT`、`VERSION_CONFLICT`、`TASK_NOT_RETRYABLE`。结果不明时沿用原键和版本。

## 原始文档与页面证据

- `GET /api/documents/{document_id}/content?version=1`：按内部存储标识 inline 返回原始 PDF，支持 Range/206；文档或版本不存在为 404，原文件缺失/不在数据根目录内为 404 `DOCUMENT_FILE_UNAVAILABLE`。上传后尚未解析时也可查看。带 nosniff 和 private 缓存头。
- `GET /api/documents/{document_id}/pages/{page}?version=1`：返回 `{document_id, version, filename, page, page_count, blocks}`，block 包含 `{block_index, evidence_type, text_origin, text, bbox, images: ImageRead[]}`。页码从 1 开始。不存在的版本/页码为 404 `DOCUMENT_VERSION_NOT_FOUND`/`DOCUMENT_PAGE_NOT_FOUND`；未完成解析为 409 `DOCUMENT_NOT_PARSED`；产物缺失或版本不匹配为 503 `SOURCE_UNAVAILABLE`。
- 省略 version 时选择 current_searchable_version，否则 latest_version；显式版本一直查该版本。非法页码或版本返回 422。接口不返回存储键和绝对路径。

查看页按版本、页码和块内偏移定位。旧引用可能只有文档和页码。详见[在线查看](architecture.md#在线查看)。

## 图片资源

- `POST /api/conversations/{conversation_id}/images`：multipart `files`，返回 201 `{ "items": [ImageRead] }`。用户图片必须绑定已存在会话；本接口采用全部成功或全部失败（暂存校验全部通过才事务保存，失败清理），与 PDF 批量逐项语义不同。
- `GET /api/images/{image_id}`：返回 ImageRead 元数据。
- `GET /api/images/{image_id}/content`：返回二进制 png/jpeg/webp，设置正确 Content-Type、`X-Content-Type-Options: nosniff` 和私有缓存策略；资源不存在返回 404。不允许通过 URL 查询参数传服务器路径；存储 key 仅服务器读取。

`ImageRead` 含 id、kind、url、media_type、size_bytes、width、height、document_id、version、page。用户图绑定会话，最后三项为空。文档图绑定具体版本与页码。
实际解码验证 PNG、JPEG 或 WebP，拒绝动画、SVG、超限图片及路径输入。`IMAGE_UPLOAD_COMMIT_UNCERTAIN` 返回 503 并附 `details.image_ids`，核对主库前不要重传或删除。

## 搜索与来源

`POST /api/search` 接收非空文字，例 `{"text":"购物车","document_ids":null,"limit":6}`。文字上限 20000 字符，limit 为 1～30，默认 6。搜索和提问共用范围规则，省略或传 null 表示全部可检索文档。显式列表限 1～100 项，任一文档不可检索则拒绝请求，避免扩大范围。

返回 `SearchHit[]`，每项包含 `text`、`score`、`source`、`rerank_status` 和可空 `warning`。

| 重排状态 | 分数及处理 |
| --- | --- |
| `disabled` | BM25 得分或 hybrid 模式的 RRF 融合分数 |
| `completed` | 重排相关性分数 |
| `degraded` | 保留原召回得分和顺序，附降级提示 |

召回服务失败返回 503 `SEARCH_UNAVAILABLE`。索引位置和解析证据不一致时拒绝引用。参见[检索与重排](vector-retrieval.md)。

搜索和消息共用 `SourceReference`。

- 身份与图片包括 `source_id`（如 S1）、`document_id`、`version`、`filename`、`page`、`chunk_id`、`image_ids` 和 `images`。
- `evidence_type` 为 text、table 或 image，`text_origin` 为 content 或 page_context。`image_relation` 为 block、page 或 null。
- `block_index` 从 0 开始，`char_offset` 至 `char_end` 为左闭右开的 Unicode 码点区间。`bbox` 为四个归一化坐标。旧来源中缺失的位置可为空。
- `retrieval_score` 和 `rerank_score` 分别记录召回与重排得分，允许为空。

## 会话与问答

| 方法与路径 | 请求与响应 |
| --- | --- |
| `POST /api/conversations` | JSON `{ "title": "新会话" }`，title 1～200 字符；201 ConversationRead |
| `GET /api/conversations` | 标准分页 Page[ConversationRead] |
| `GET /api/conversations/{conversation_id}/messages` | 标准分页 Page[MessageRead]，sequence 升序 |
| `POST /api/conversations/{conversation_id}/messages` | 提交下方 QuestionRequest，非流式返回 200 AnswerResponse |

```json
{
  "text": "这张图与文档中的流程有什么区别？",
  "image_ids": ["41a57759-821c-43ed-b628-34f27b9bcdd4"],
  "document_ids": ["8a450cdf-4e55-40d2-af6f-ac402366c3eb"]
}
```

- 提问必须带 UUID `Idempotency-Key`。`text` 最多 20000 字符，去空白后与图片至少提供一项。图片 ID 和文档 ID 各自不能重复。图片须属于本会话并满足[输入预算](configuration.md#图片与上下文)。关闭视觉时带图请求返回 503 `VISION_NOT_READY`。
- 相同键和请求重放已有结果，进行中返回 409 `REQUEST_IN_PROGRESS`，同键不同请求返回 409。主动重试失败问题用新键。
- `AnswerResponse` 为 `{user_message, assistant_message}`。每条消息含 id、conversation_id、sequence、role、status、content、images、sources、error、created_at、updated_at。按 sequence 展示，状态有 pending、completed、failed。
- 预校验失败返回 HTTP 错误。消息落库后即使模型超时、检索或预算失败，也可能返回 **HTTP 200**，需检查 `assistant_message.status` 和 `error`。数据库提交异常返回 503，使用原键确认结果。
- 待答超过 `3 × LLM_TIMEOUT_SECONDS + RERANK_TIMEOUT_SECONDS + 120` 秒，查询或重放时标记 `REQUEST_INTERRUPTED`。不会自动重跑模型。
- 回答为 Markdown，引用如 `[S1]`。未知编号触发 `INVALID_MODEL_CITATION`。依据不足时来源为空，重排降级会在回答开头提示。

## 前端交互

- 文档页逐项展示上传结果，按最新任务筛选和轮询。可从文档跳转 `/#/chat?document=<id>`，无效范围禁止提交。
- 图片上传后用 `image_ids` 提问。移除预览或离页时释放 object URL。视觉不可用时保留草稿并允许移除图片。
- Markdown 经 DOMPurify 白名单过滤，图片仅展示本轮关联的受控资源。点击来源打开 PDF 与证据对照页。
- 文档和待答消息依 `VITE_POLL_INTERVAL_MS` 轮询，组件卸载时终止请求并清理定时器。
