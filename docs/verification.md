# 验收摘要与复现

以下是 **2026-11-13** 的历史验收结果。环境与端口见[部署记录](deployment.md#环境与资源边界)。当前服务状态需重新检查。

## 最终结果

| 范围 | 结论 |
| --- | --- |
| 后端回归 | 启用临时真实 MySQL 的全套测试 175 通过、3 跳过。随后新增的无依据来源清理用例单独运行，2 通过 |
| 前端 | 生产构建通过，模拟接口 Chromium 21 通过。真实 Nginx 批量上传和问答通过，重排浏览器专项 1 通过 |
| 异步解析 | basic 真实 Kafka 全链路与异常矩阵通过，覆盖重复消费、outbox 补偿、Worker 崩溃恢复、超时、索引失败、失败事件和旧版本隔离 |
| advanced | 六页样例约 62 秒完成，14 张图片关联，第 2 页检索命中 |
| 证据与查看 | 五份真实解析产物通过分块、字符切片及图片关联检查。真实浏览器能打开第 4 页来源，原生 PDF 引擎定位行为仍受浏览器影响 |
| 向量检索 | 图文均为 2048 维，8 份历史文档共 390 块回填、新增文档写入、双代切换与回退、范围过滤通过 |
| 图文重排 | Mate40 价格回答 6999，来源为第 4 页，原图与文档图实际进入模型。无依据问题不附无关来源，评分故障显式降级 |
| 启停 | 启动检查通过。停止脚本做过隔离测试与真实进程预览，未据此认定实际部署已停机 |

四模型共同驻留约 39108 / 49140 MiB。峰值并发、长期稳定性、最大多图负载和大规模相关性评测未完成。非 root、开机托管、鉴权和公网 TLS 尚未落实。[模型依赖冲突](models.md#依赖和目录)仍需确认。

## 基础回归

以下 Linux 命令从项目根目录执行，先准备[开发依赖](deployment.md#首次部署)和 Playwright Chromium。临时 MySQL 需要可执行的 mysqld，省略 `RAG_TEST_MYSQL_BINARY` 会跳过相应用例。请单独统计跳过项。

```bash
conda activate py312
(cd backend && RAG_TEST_MYSQL_BINARY=/usr/sbin/mysqld python -m pytest)
npm --prefix frontend run build
npm --prefix frontend run test:ui
```

如复用历史服务器的 Chromium 本地依赖，先确认目录存在，再于测试前执行 `export LD_LIBRARY_PATH="$PWD/runtime/browser-libs/extracted/usr/lib/x86_64-linux-gnu${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"`。

## 真实解析链路

需已运行的 Kafka、ES、视觉模型、可用的 MinerU 和指定六页 `test2.pdf`。测试会创建专属临时数据库、Topic、消费组和索引。仅在授权测试环境运行。

```bash
cd backend
RAG_TEST_MYSQL_BINARY=/usr/sbin/mysqld \
RAG_PIPELINE_PDF=/workspace/pdf/test2.pdf \
RAG_PIPELINE_KAFKA=127.0.0.1:9092 \
RAG_PIPELINE_ES=http://127.0.0.1:9200 \
RAG_PIPELINE_LLM=http://127.0.0.1:8100/v1 \
  /usr/local/miniconda3/envs/py312/bin/python -m pytest -x -q tests/test_pipeline_live.py
cd ..
```

## 向量和重排

先完成[索引回填与切换](vector-retrieval.md#回填与切换)，准备已解析的六页 `test2.pdf`。重排脚本会创建验收会话和图片，通过独立配置模拟评分故障。

```bash
export RAG_ENV_FILE=runtime/deployment/project.env
export RAG_RERANK_DOCUMENT='替换为已完成的样本文档UUID'
python scripts/verify_vectors.py
python scripts/verify_reranker.py --document-id "$RAG_RERANK_DOCUMENT" \
  --output runtime/reranker/acceptance.json
```

## 真实浏览器

页面须使用独立测试部署。上传用例会新增两份 PDF 和会话。重排用例需要上节的文档 ID 和第 4 页手机表格图片。两项测试使用不同图片，按实际位置替换路径。

```bash
export RAG_SERVER_URL=http://127.0.0.1:18080
RAG_SERVER_PDF=/workspace/pdf/test2.pdf \
RAG_SERVER_IMAGE="$PWD/data/tmp/mineru-verify/extract/images/page_0_image_5.jpg" \
  npm --prefix frontend run test:server -- pipeline.spec.ts

RAG_SERVER_IMAGE=/absolute/path/to/page4-phone-table.jpg \
  npm --prefix frontend run test:server -- reranker.spec.ts
```

确认用例实际运行。检查上传轮询、问答图像、页码、引用跳转和无依据拒答。测试数据、日志、截图和报告仅保存在本地忽略目录或专属测试资源中。
