# Multimodal Doc RAG · 企业技术文档多模态解析与图文检索问答系统

面向包含**复杂跨页表格、示意图与多栏版面**的企业技术手册 / 业务报告 PDF，提供从异步文档解析、结构化图文切块、多路混合召回与重排拒答，到页码/坐标级证据高亮溯源的端到端多模态 RAG 问答系统。

---

## 核心特性

1. **复杂版面解析与跨页表头继承**（`backend/app/services/mineru_artifacts.py`）
   - 基于 **MinerU** 保留正文、HTML 表格、图片与归一化 `bbox` 页码坐标，提取 `captions / footnotes` 与表格内嵌图片。
   - 跨页自动跳过页眉/页脚/页码块，识别跨页续表并继承前页表头，避免跨页参数表语义割裂；跨页持续追踪章节标题（`section_title`），为无图注孤立图片绑定同页相邻正文并显式标记 `text_origin='page_context'`。
2. **语义切块与「原文切片 / 检索增强文本」解耦**（`backend/app/services/chunking.py`、`evidence.py`）
   - 正文按段落/句末边界切分并保留重叠窗口（`overlap=150`），长表格多块切分自动在续块前置 `[续表表头]` 并注入 `[章节：...]` 元数据。
   - **严格保持 `text == block['text'][char_offset:char_end]`** 用于前端原文高亮与入库位置校验，检索增强文本独立存入 `search_text` 供 BM25、多模态向量与重排使用，兼顾检索精度与溯源准确性。
3. **双路混合召回、重排阈值门禁与显式降级**（`retrieval.py`、`reranker.py`、`rag.py`）
   - **Elasticsearch** 并发执行 BM25（`multi_match` 覆盖 `search_text` / `text`）与 `Qwen3-VL-Embedding-2B` 2048 维图文向量检索（支持以图搜图），经 **RRF（k=60）** 融合，并严格按 MySQL 当前有效文档版本做预过滤，防止重解析期间脏数据污染。
   - `Qwen3-VL-Reranker-2B` 精排后支持可配置双阈值门禁（`RERANK_MIN_SCORE` 过滤尾部噪音、`RERANK_REJECT_THRESHOLD` 对低置信度库外问题直接短路返回「依据不足」，省去无效 VLM 推理）；重排超时或异常时自动整组回退 RRF 并透出显式降级提示。
4. **防幻觉与安全边界**（`rag.py`）
   - 动态按 `RAG_CONTEXT_TOKEN_BUDGET` 与 `IMAGE_TOKEN_BUDGET / IMAGE_MAX_CONTEXT_BYTES` 裁剪图文上下文。
   - 强制校验模型输出的 `[S1]` 引用白名单（伪造编号直接拦截）；剥离模型生成的 Markdown 图片链接，所有展示图片均由服务端按真实证据记录拼接内部资源路径。
5. **可复现的评测与阈值标定工具链**（`scripts/eval_rag.py`、`scripts/reindex_enhanced.py`）
   - 内置消融评测脚本，一键对比 `bm25` / `hybrid_raw` / `hybrid_gated` 三组方案的 `Recall@K`、`MRR`、表格类命中率、库外拒答准确率、误拒率及端到端 P50/P95 延迟，并基于无门禁重排分数自动扫描最佳拒答阈值与输出 Bad Case 归因清单。

---

## 系统架构

```mermaid
flowchart LR
    UI["Vue 3 + TypeScript"] --> Nginx --> API["FastAPI"]
    API -->|文档/任务/会话状态| DB["MySQL"]
    API -->|异步解析任务| Queue["异步解析队列 + Worker"]
    Queue --> MinerU["MinerU 版面解析"]
    MinerU -->|跨页表头/章节规范化 + 结构化切块| ES["Elasticsearch (BM25 + 2048d Vector)"]
    API -->|版本隔离双路并发召回| R["BM25 + Qwen3-VL-Embedding (RRF)"]
    R --> ES
    R -->|Top-40 候选| RR["Qwen3-VL-Reranker + 阈值拒答门禁"]
    RR -->|通过阈值 + 预算裁剪| VLM["Qwen3.5-4B 图文问答"]
    RR -.->|低分短路拒答| API
    VLM -->|引用白名单校验 + 原文页码高亮| API
```

> **工程说明**：当前仓库的异步解析链路支持持久化队列与幂等恢复，用于隔离批量 PDF 解析与在线问答；检索与重排默认可在 `.env` 中按硬件条件分阶段开启（`RETRIEVAL_MODE`、`RERANK_ENABLED`、`LLM_VISION_ENABLED`）。

---

## 技术栈与模型栈

| 层级 | 组件 |
| :--- | :--- |
| **前后端框架** | FastAPI、SQLAlchemy 2、Alembic、Vue 3 (TypeScript)、Nginx |
| **存储与检索** | MySQL 8、Elasticsearch（BM25 + Dense Vector kNN）、Redis |
| **文档解析** | MinerU CLI（版面识别、HTML 表格抽取、坐标提取） |
| **本地模型（vLLM）** | `Qwen3.5-4B`（图文问答）、`Qwen3-VL-Embedding-2B`（多模态向量）、`Qwen3-VL-Reranker-2B`（多模态重排） |

---

## 快速开始

### 1. 环境准备与配置
完整解析与本地模型推理建议在 Linux GPU 环境运行；Windows 可直接运行 API、前端开发与离线单元测试。

```bash
cp .env.example .env
# 按服务器实际地址填写 MySQL / ES / 模型端口配置（真实凭据仅留在本地 .env）
```

详细初始化步骤（数据库迁移、ES 索引与向量回填、模型启动参数）见：
- [环境与部署](docs/deployment.md) ｜ [本地模型与显存规划](docs/models.md) ｜ [检索与重排切换](docs/vector-retrieval.md)

### 2. 一键检查与启停（Linux）
```bash
bash start.sh --check
bash start.sh
# 停止应用层服务（默认保留 GPU 模型进程免冷启动）
bash stop.sh --check
bash stop.sh
```

### 3. 运行离线单元测试
```bash
cd backend
pytest tests/test_rag_enhancements.py tests/test_evidence.py tests/test_reranker.py tests/test_rag.py tests/test_retrieval.py tests/test_vectors.py -k "not mysql" -q
```

---

## 评测与消融实验复现（GPU 服务器）

```bash
# 1. 免重跑 MinerU，直接基于已有解析产物回刷增强切块与跨页表头索引
python scripts/reindex_enhanced.py

# 2. 准备评测集（参考 scripts/eval_dataset.sample.jsonl，覆盖 text / table / image / reject 四类）
cp scripts/eval_dataset.sample.jsonl data/eval_dataset.jsonl

# 3. 一键运行三组消融对比 + Reranker 阈值标定 + Bad Case 归因报告
python scripts/eval_rag.py \
  --dataset data/eval_dataset.jsonl \
  --modes bm25,hybrid_raw,hybrid_gated \
  --top-k 5 \
  --output-json logs/eval_after.json \
  --output-md logs/eval_after.md
```

### 消融实验结果（5 份技术文档 PDF · 209 页 · 8,682 分块 · 60 题 Top-5 实测）

评测集包含 48 道可答题（正文 20 / 表格及目录 16 / 图示 12）与 12 道库外拒答题，全部在单卡 GPU 本地部署环境（`Qwen3.5-4B` + `Qwen3-VL-Embedding-2B` + `Qwen3-VL-Reranker-2B`）实测：

| 模式 | 页级 Recall@5 | MRR | 表格及目录 Recall@5 | 答案关键词覆盖率 | 库外拒答 | 可答题误拒率 | 引用越界失败 | 端到端 P50 / P95 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `bm25`（纯关键词基线） | 87.5% (42/48) | 0.7819 | 75.0% (12/16) | 50.3% | 100.0% (12/12) | 43.8% (21/48) | 1 | 1.45s / 7.88s |
| `hybrid_raw`（混合检索 + 重排无阈值） | **97.9%** (47/48) | **0.9497** | **100.0%** (16/16) | 73.6% | 100.0% (12/12) | 20.8% (10/48) | 1 | 4.19s / 7.03s |
| `hybrid_gated`（增强切块 + `0.66` 拒答阈值） | 95.8% (46/48) | 0.9288 | **100.0%** (16/16) | **75.7%** | **100.0%** (12/12) | **20.8%** (10/48) | **0** | 4.03s / **6.50s** |

**关键结论与 Bad Case 归因**：
- **拒答阈值标定**：基于 `hybrid_raw` 的 Top-1 重排分数按 `0.01` 步长（`0.00–1.00`）回放扫描，`0.66` 处 Balanced F1 达最优 **96.8%**（较原默认 `0.35` 阈值将库外检索阶段拦截率由 `8.3%` 提至 `100.0%`），并显著压低长尾 P95 延迟（`7.88s → 6.50s`）。
- **跨页续表核对**：6 道跨页表格/目录续页题在阈值组中答案与目标页核对全部通过（6/6），其中 3 道纯 BM25 未命中题在混合检索与重排后均升至 Rank 1。
- **剩余短板定位**：`hybrid_gated` 剩余 10 道可答题误拒中有 8 道检索已命中目标页（其中 6 道涉及读图细节），主要受限于 4B 小模型读图保守与图文上下文预算约束，后续将针对局部高分辨率裁剪与引用回退诊断继续优化。

---

## 目录结构

```text
backend/
  app/
    api/          FastAPI 路由与统一错误处理
    core/         Pydantic Settings 配置与日志
    models/       SQLAlchemy ORM 模型（文档、任务、会话、图片资源）
    services/     MinerU 规范化解析、语义切块、ES/向量检索、重排门禁、图文 RAG
    workers/      后台异步解析任务处理
  tests/          离线回归与边界单测（含跨页表头、阈值拒答与溯源校验）
frontend/         Vue 3 + TS 文档管理、PDF/证据对照查看与多模态问答页
infra/            Elasticsearch mapping、Nginx 配置与基础设施模板
scripts/          环境检查、向量回填、免重解析回刷（reindex_enhanced.py）与评测脚本（eval_rag.py）
docs/             架构、API、数据库、模型部署与验收文档
```

## 文档导航

| 文档 | 说明 |
| :--- | :--- |
| [系统架构](docs/architecture.md) | 任务流、图文分块与证据溯源校验设计 |
| [HTTP API](docs/api.md) | 上传、检索、问答与 PDF 原文查看接口说明 |
| [数据库设计](docs/database.md) | 表结构、Alembic 迁移与一致性约定 |
| [配置说明](docs/configuration.md) | 环境变量、预算限制与阈值默认值 |
| [部署与排错](docs/deployment.md) | 服务启停脚本、日志排查与运行边界 |
| [模型配置](docs/models.md) | 本地 vLLM 模型端口、显存分配与 MinerU 配置 |
| [检索与重排](docs/vector-retrieval.md) | 混合检索、向量索引回填切换与降级策略 |
| [验收记录](docs/verification.md) | 实测验收步骤与边界说明 |
