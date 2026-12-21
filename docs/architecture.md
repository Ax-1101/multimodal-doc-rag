# 系统架构与数据流

[总览图](../REMADE.md#系统概览)展示浏览器、API、异步解析和问答服务的关系。Nginx 提供前端静态文件并代理 `/api/`，FastAPI 负责请求和查询，投递器与 PDF Worker 独立运行。

## 上传与任务恢复

1. API 暂存 multipart 请求，检查总量和文件数，再逐文件校验、生成 UUID 并落盘。每份 PDF 的文档、首个任务与 outbox 同事务提交。文件与数据库之间通过[上传补偿](database.md#上传文件补偿)恢复。
2. 投递器领取到期的 outbox 事件，收到 Kafka 确认才标记 `published`。确认丢失允许重发，消费者按文档、任务与版本幂等处理。
3. Worker 获得 MySQL 租约后执行解析、持久化和索引。每次领取生成新的 `lease_token`，阶段更新、续约和结果提交受令牌与最新版本约束。
4. 原始产物已发布、ES 基础索引及启用的向量目标可检索后，事务内标记 `completed` 并切换 `current_searchable_version`。前端按最新任务轮询状态，检索使用当前成功版本。

### 事件与失败处理

`pdf.parse.requested` 和 `pdf.parse.failed` 只携带以下元数据。错误摘要从 MySQL 查询，文件由共享存储读取。

```json
{
  "schema_version": 1,
  "event_id": "57bfb163-b7f3-4f85-9241-53646457ddc5",
  "document_id": "8a450cdf-4e55-40d2-af6f-ac402366c3eb",
  "task_id": "30952743-45f2-4d9c-9c09-80fc90f85b20",
  "version": 1,
  "storage_key": "uploads/8a450cdf-4e55-40d2-af6f-ac402366c3eb.pdf"
}
```

- outbox 状态为 `pending / publishing / published / failed`。同一任务和事件类型只有一条记录。解析重试复用原任务与事件，按指数退避设置下次可用时间。
- 投递器恢复过期任务租约。提前或重复到达的消息不能绕过到期时间和领取条件，也不能将已完成任务改回处理中。
- 重试耗尽或遇到终态错误时，任务失败与失败事件一起落库。投递耗尽也保留错误记录。结果或后续安排落库后才确认消费 offset，持久化失败时重新处理。
- 人工重试只接受最新失败任务，创建新任务和新版本。旧产物及来源继续保留。参数见[配置](configuration.md)，客户端行为见[接口](api.md)。

## MinerU 与文件存储

- Worker 用参数数组调用 CLI。每个租约在 `DATA_DIR/tmp/tasks/<task_id>/<lease_token>/` 独立工作。Linux 通过 `tmp/mineru-slots/` 的 flock 限制同机并发，进程退出释放名额。
- 等待名额和执行解析分别计时。超时终止进程组，Worker 异常退出时由守护进程清理子进程。模型参数见 [MinerU 配置](models.md#mineru-配置)。
- 解压限制条目数、展开大小及压缩比，检查 CRC、路径、符号链接。需要非空 Markdown 和支持的结构化 JSON，未知格式报 `ARTIFACT_INVALID`。
- 校验后同步写盘，发布至 `parsed/<document_id>/v<version>/<lease_token>/`。ES 失败时仍保留产物。清理旧尝试前须核对数据库引用。

## 解析与分块

`mineru_artifacts.py` 将实际 MinerU `structured_content.json` 的 `pages/blocks` 转为 `normalized.json` schema 2。Worker 同时保存文档 ID、解析版本及原始 Markdown/JSON/图片；历史产物保持原样。

- 正文：标题、段落等归为 `evidence_type=text`，保留 MinerU 原始 `type` 和 `content`。
- 表格：归为 `table`，保留原始 HTML、说明、脚注及 `table_rows`，将每行单元格用 ` | ` 连接供检索。优先按完整行切块，单行超长时仍按字符上限切分。合并单元格的视觉布局以原始 PDF/表格图片为准。
- 图片：归为 `image`，正文、图片说明和脚注进入检索文本。没有文字说明的图片仍生成独立证据，明确标为“无文字说明”；可借用紧邻的同页正文作为检索上下文，`text_origin=page_context`，不声称这些文字是图片 OCR 或视觉描述。
- `image_source` 与表格 HTML 内的 `img src` 均校验实际文件；禁止绝对路径、目录穿越及逃逸产物目录的引用。图片关联来自所在的页面和块，不根据图片文件名猜测页码。

`chunking.py` 以文档 ID、版本、物理页码、块序号、字符起点生成确定性 `chunk_id`。每块保存：

| 字段 | 含义 |
| --- | --- |
| `document_id` / `version` | MySQL 文档与解析任务身份 |
| `page` | PDF 物理页码，从 1 开始；MinerU `page_idx + 1` |
| `block_index` | 该页 MinerU 块序号，从 0 开始 |
| `char_offset` / `char_end` | 归一化块 `text` 中的 Unicode 码点范围，左闭右开；不是 PDF 文件字节位置 |
| `bbox` | MinerU 页面归一化坐标 `[x0,y0,x1,y1]`，范围 0～1；未提供时为 null |
| `evidence_type` / `text_origin` | 正文、表格、图片及文本来源性质 |
| `image_keys` | 当前原文块直接关联的图片，含表格及单元格图片 |
| `page_image_keys` | 同页图片上下文，供正文证据按预算选用；不等同于直接块关联 |

默认分块上限 1200 字符，不跨页面或原文块拼接。原文位置通过页码与 bbox 回到 PDF；字符范围用于在线查看页的归一化证据高亮。表格检索文本经过结构化转换，不能把这些偏移当作原始 HTML 偏移。

## 问答与证据校验

1. 短事务锁定会话，验证幂等键、图片归属及文档范围，分配连续序号，保存用户消息、待回答消息和文档版本快照。模型调用在事务外执行。
2. 图片问题先用视觉模型提取检索文本。按快照执行 BM25 或混合检索，图文向量查询也使用用户图片。搜索和问答共用[召回与重排](vector-retrieval.md)。
3. 把命中项的版本、位置、文本和图片键与不可变的 `normalized.json` 核对。位置不符报 `INVALID_SOURCE_POSITION`。核对页码、归属和实际文件后才登记 UUID 图片资源。
4. 在预算内将问题、用户图片副本、证据文本和文档图片送给视觉模型。只允许引用实际输入的证据编号。历史消息用于追溯，每轮独立检索。
5. 短事务保存回答和来源快照或终态错误。浏览器仅使用受控资源 URL，Markdown 经白名单过滤。无依据时不附带无关来源或图片。

## 在线查看

- 文档列表的“在线查看”打开原始 PDF 与当前版本解析证据。
- 点击答案 `[S1]` 或来源文档名，新标签页打开 `/documents/:id/view?version=…&page=…&block=…&offset=…&end=…`（前端 hash 路由），保留原会话。
- 左侧使用浏览器 PDF 查看器，`#page=N` 请求定位物理页；右侧显示对应原文块、位置、关联图表，并高亮引用字符范围。可以切换为该页全部证据或输入页码跳转。没有浏览器内置 PDF 能力时可使用“打开原始 PDF”。不在 PDF 画布上绘制 bbox 高亮。
- 解析未完成时仍可查看已上传 PDF；证据区明确显示尚不可用。不存在的版本、页面和文件有明确错误。缺失原文块不会回退到其他块冒充来源。

接口和错误码见[文档在线查看](api.md#原始文档与页面证据)。

## 兼容与上线

沿用现有 MySQL 表结构，无新数据库迁移。ES 新建索引含新增字段；已有配置索引在后续 Worker 索引写入前仅补充三个新增字段的 mapping，不更改已有 analyzer/字段类型。实际执行仍需项目账号具备该索引 mapping 更新权限；映射冲突返回索引失败，不静默忽略。

旧 schema 1 产物与已保存会话可继续查看。旧索引缺少的来源类型/字符终点不伪造；来源仍可定位文档和已有页码。旧数据不会自动获得图片独立分块、表格行文本和内嵌图片关联；要使用新规则，请重新上传解析。当前人工重试接口仅允许失败任务，不能对 completed 任务直接调用重试。不要原地覆盖已完成任务产物或已保存会话来源。
