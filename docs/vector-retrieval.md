# BM25、图文向量与重排

`POST /api/search` 与图文问答共用检索和来源校验逻辑。默认使用 BM25。向量写入、混合查询和重排可以分阶段开启。模型准备见[本地模型](models.md)，对外字段见[搜索与来源](api.md#搜索与来源)。

## 召回与版本过滤

1. 从 MySQL 读取 `current_searchable_version`，仅接受完成且基础索引匹配 `ES_INDEX` 的版本。与用户指定范围取交集，显式范围含无效项时拒绝请求。
2. BM25 查询基础索引。hybrid 模式并行执行 BM25 和向量 kNN，共用文档与版本过滤，按文档 ID、版本和分块 ID 去重，以 RRF 融合。任一路失败都报告检索不可用。
3. 按[解析证据](architecture.md#解析与分块)复查命中位置和图片，再按配置重排。没有启用相关性阈值，分数不能证明事实成立。
4. 按上下文预算选择证据，最终数量可能少于 Top-K。遇到证据不足的问题应明确拒答。

## 向量编码和索引

文档与查询共用 Qwen3-VL-Embedding-2B。图片转为最长边 768 的 JPEG data URL，多图时分别编码文字与每张图，再取均值归一化。向量维度不符、非有限、全零或超时均报错。

| 变量 | 默认值及作用 |
| --- | --- |
| `RETRIEVAL_MODE` | bm25，切换为 hybrid 后启用两路召回 |
| `VECTOR_ENABLED` | false，设为 true 后可先双写再切换查询。hybrid 模式也触发向量写入 |
| `VECTOR_READ_ALIAS` | multimodal_rag_vectors_active，指向一个活动索引 |
| `VECTOR_WRITE_ALIAS` | multimodal_rag_vectors_writes，覆盖所有需持续更新的索引 |
| `EMBEDDING_BASE_URL` / `EMBEDDING_MODEL` | http://127.0.0.1:8102/v1 / rag-embedding |
| `EMBEDDING_DIMENSIONS` / `EMBEDDING_TIMEOUT_SECONDS` | 2048 / 120 秒 |
| `EMBEDDING_MODEL_PATH` | models/Qwen3-VL-Embedding-2B |
| `RETRIEVAL_CANDIDATES` / `RETRIEVAL_RRF_K` | 40 / 60 |

基础索引持续更新，历史任务的检索模式保留。Worker 确认基础索引与全部启用的向量目标可检索后才提交完成。独立向量索引使用 cosine dense_vector。读写时检查 mapping 中的模型、维度与编码策略。切换权重须使用新模型别名、读写别名和索引，当前不支持不同模型同时双写。

## 回填与切换

在项目根目录、py312 环境下操作。先启动并验证 Embedding，所有终端选用同一份私有配置。示例沿用默认读别名，索引名须以实际 `VECTOR_READ_ALIAS` 加下划线开头。每次新建使用独立后缀，不并行执行多轮迁移。

```bash
export RAG_ENV_FILE=runtime/deployment/project.env
index=multimodal_rag_vectors_active_v1
python scripts/vector_index.py prepare "$index"
```

`prepare` 创建目标并加入写别名。首次上线保持 `RETRIEVAL_MODE=bm25`，设置 `VECTOR_ENABLED=true` 并优雅重启所有 Worker。确认旧进程退出后回填。

```bash
python scripts/vector_index.py backfill "$index"
python scripts/vector_index.py verify "$index"
```

回填从当前成功版本的 `normalized.json` 构建分块，不重新解析 PDF。以源内容和模型契约的 SHA256 指纹检查缺失或变化项。中断后修复错误并重跑 backfill，核对文档数、分块数和失败列表。

暂停新上传和重试，等待在途任务完成。验证成功后执行切换。

```bash
python scripts/vector_index.py activate "$index"
```

`activate` 复核完整性，有 processing 任务或缺块时拒绝切换。成功时通过 ES `_aliases` 原子切换读别名。设置 `RETRIEVAL_MODE=hybrid`，重启 API，按[验收步骤](verification.md)核对后恢复上传。`start.sh` 不会自动回填或重启已运行的服务。

**回退**　保持 `VECTOR_ENABLED=true`，改回 `RETRIEVAL_MODE=bm25` 并重启 API。也可以对仍在同步的旧索引执行 verify 和 activate。旧索引移出写别名后需重新核实完整性。多代双写增加存储与写入开销，切换不会自动删索引。

## 图文重排

| 配置 | 默认值 |
| --- | --- |
| RERANK_ENABLED | false |
| RERANK_BASE_URL / RERANK_MODEL | http://127.0.0.1:8103 / rag-reranker |
| RERANK_API_KEY | EMPTY；实际凭据只保存在私有环境文件 |
| RERANK_TIMEOUT_SECONDS | 60，所有 HTTP 批次共用期限 |
| RERANK_BATCH_SIZE | 4 |
| RERANK_MAX_IMAGES | 2，查询和每个候选各自上限；查询超限明确降级 |
| RERANK_MODEL_PATH | models/Qwen3-VL-Reranker-2B |
| RERANK_TEMPLATE_PATH | model-templates/qwen3_vl_reranker.jinja |
| RERANK_GPU_MEMORY_UTILIZATION | 0.15 |

重排开关独立于检索模式。按[模型指南](models.md)启动服务，在 `/score` 验证文本和真实图像后设置 `RERANK_ENABLED=true`，重启 API。需要关闭时设回 false 并重启 API，模型可以保留运行。

- 启用时取 `max(RETRIEVAL_CANDIDATES, limit)` 个候选。查询和候选都可携带真实图片。候选先核对文件 SHA256，再使用受控 JPEG，最长边 768，每图最多 1024 个估算 token。
- 候选图片按顺序取前 N 张，评分文本最多 12000 字符。查询图片超限时明确降级。最终回答受独立的[上下文预算](configuration.md#图片与上下文)约束。
- 检查模型身份、返回数量、索引唯一性和分数范围。所有批次通过后按分数稳定降序排序。模型采用 no/yes 分类，分数表示相关性。
- 超时、连接错误、非法分数或部分响应时丢弃全部部分评分，保留召回顺序。搜索返回 `degraded` 和警告，问答把提示写入消息。来源校验或召回失败不能通过降级绕过。
