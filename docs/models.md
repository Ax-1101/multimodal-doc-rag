# 本地模型与 MinerU

四个模型分别负责回答、向量编码、重排和 PDF 解析。项目启动入口读取[统一配置](configuration.md)，模型服务仅绑定本机。下表列出项目配置与 MinerU 示例，实际模型 ID 以各服务 `/v1/models` 为准。

| 用途 | 模型与服务 ID | 端点 | 上下文长度 | 显存比例 |
| --- | --- | --- | ---: | ---: |
| 视觉问答 | Qwen3.5-4B · `rag-vlm` | 8100/v1 | 16384 | 0.32 |
| 图文向量 | Qwen3-VL-Embedding-2B · `rag-embedding` | 8102/v1 | 8192 | 0.15 |
| 相关性评分 | Qwen3-VL-Reranker-2B · `rag-reranker` | 8103/score | 8192 | 0.15 |
| 解析推理 | MinerU 配套 VLM · `mineru-vlm` | 8104 | 8192 | 0.18 |

显存比例是各服务的启动参数。实际用量还受上下文、图片、并发和同卡进程影响。启动前用 `nvidia-smi`、`ss -ltn` 核对显存和端口，逐个验证就绪。保留共享的 8000 服务，计入同卡预算。

## 依赖和目录

以下 Linux Bash 命令从项目根目录执行。按[部署指南](deployment.md)准备 py312。项目后端依赖清单不包含完整 GPU 推理栈，须另外准备兼容驱动、CUDA、PyTorch、MinerU 和 vLLM。下例沿用默认目录，私有配置采用其他路径时同步替换。

```bash
conda activate py312
export RAG_ROOT="$PWD"
export HF_HOME="$RAG_ROOT/.cache/huggingface"
export MINERU_HOME="$RAG_ROOT/mineru"
export MINERU_CONFIG="$MINERU_HOME/config.yaml"
mkdir -p "$RAG_ROOT/models" "$RAG_ROOT/model-templates" "$MINERU_HOME" "$HF_HOME"
command -v mineru-kit
command -v vllm
python -c "import importlib.metadata as m; print(m.version('vllm'), m.version('mineru'))"
python -m pip check
```

历史环境为 MinerU 4.1.7 和 vLLM 0.25.1。曾报告 MinerU 要求 `openai<3` 而环境安装了 3.48.0，未确认解决。升级前同时检查解析和推理依赖，避免直接修改共享环境。

## 下载权重与评分模板

首次准备需要下载源或已校验的离线副本。保留权重、配置、tokenizer 和 processor，固定验证过的 revision。已有文件时先核对，避免覆盖。

```bash
hf download Qwen/Qwen3.5-4B \
  --local-dir "$RAG_ROOT/models/Qwen3.5-4B"

hf download Qwen/Qwen3-VL-Embedding-2B \
  --local-dir "$RAG_ROOT/models/Qwen3-VL-Embedding-2B"

hf download Qwen/Qwen3-VL-Reranker-2B \
  --local-dir "$RAG_ROOT/models/Qwen3-VL-Reranker-2B"

VLLM_VERSION="$(python -c 'import importlib.metadata as m; print(m.version("vllm"))')"
curl -fL \
  "https://raw.githubusercontent.com/vllm-project/vllm/v${VLLM_VERSION}/examples/pooling/score/template/qwen3_vl_reranker.jinja" \
  -o "$RAG_ROOT/model-templates/qwen3_vl_reranker.jinja"
```

也可通过 ModelScope 下载同名仓库。重排模板须匹配安装的 vLLM 版本；没有同名发布标签时从对应版本源码取得并核验。启动器使用 `RERANK_TEMPLATE_PATH` 加载模板并配置分类模型。

先下载并校验 MinerU 权重，再设置外部推理端点，避免跳过本地 VLM 权重检查。advanced 与 standard 共用模型，basic 仅使用小模型。

```bash
mineru-kit models download \
  --tier standard \
  --small-backend torch \
  --vlm-engine vllm \
  --source huggingface

mineru-kit models verify \
  --tier standard \
  --small-backend torch \
  --vlm-engine vllm

mineru-kit models show
```

## MinerU 配置

默认模型位于 `$MINERU_HOME/models`，改动 `model.base_dir` 后应核对 `mineru-kit models show`。专用 VLM 由安装的 MinerU 版本管理。将下列内容合并到项目的 `MINERU_CONFIG`，保留原有必要设置。

```yaml
model:
  source: local
  small_backend: torch
  vlm:
    engine: vllm
    server_url: http://127.0.0.1:8104
    model: mineru-vlm
    max_concurrency: 2
    http_timeout: 600
```

CLI 负责解析 PDF，8104 仅提供推理。`server_url` 须为带端口的 `http://127.0.0.1` 地址。专用 VLM 验收窗口为 8192，避免强制覆盖模型长度限制。小模型仍在 CLI 进程内执行。已缓存权重时可用 `MINERU_DEVICE_MODE=cpu`、`MINERU_OFFLINE=true` 和 `MINERU_CPU_THREADS=2` 复现 CPU 小模型设置。

## 启动与检查

若使用 `bash start.sh`，无需重复手动启动。单独调试时，每个前台进程在各自终端中激活 py312，并选择相同的 `RAG_ENV_FILE`。

| 命令 | 检查项 |
| --- | --- |
| `bash scripts/start_vlm.sh` | `LLM_MODEL_PATH` 指向完整权重。核对文本与实际图片输入后开启 `LLM_VISION_ENABLED` |
| `python scripts/start_embedding.py` | pooling 模式，验证图文均输出 2048 维向量 |
| `python scripts/start_reranker.py` | pooling 模式，验证 `/score` 返回完整图文评分 |
| `bash scripts/start_mineru_vlm.sh` | 从 YAML 读取地址和别名，通过 `mineru-kit vlm-server` 启动 |

以 8100 为例检查健康和模型身份。`EMPTY` 仅适用于未配置鉴权的本机服务。API key 不应写入版本库。

```bash
curl -fsS http://127.0.0.1:8100/health
curl -fsS http://127.0.0.1:8100/v1/models
```

在独立工作目录验证解析，替换输入和输出路径。示例中的 VLM HTTP 超时为 600 秒，Worker 的 CLI 总超时默认为 1800 秒。

```bash
mineru-kit parse /absolute/path/input.pdf \
  --format zip \
  -o /absolute/path/output.zip \
  --tier advanced
```

检查 ZIP 中的 Markdown、JSON、页码与实际图片关联。后续见[文件与证据处理](architecture.md#mineru-与文件存储)、[向量回填与重排](vector-retrieval.md)和[业务复验](verification.md)。

## 参考资料

- [Qwen3.5-4B](https://huggingface.co/Qwen/Qwen3.5-4B)：视觉问答模型。
- [Qwen3-VL-Embedding-2B](https://huggingface.co/Qwen/Qwen3-VL-Embedding-2B)、[Qwen3-VL-Reranker-2B](https://huggingface.co/Qwen/Qwen3-VL-Reranker-2B)：多模态检索和排序模型。
- [vLLM Qwen3.5 部署](https://docs.vllm.ai/projects/recipes/en/latest/Qwen/Qwen3.5.html)、[引擎参数](https://docs.vllm.ai/en/stable/configuration/engine_args/)：运行参数与资源配置。
- [Embedding API](https://docs.vllm.ai/en/latest/models/pooling_models/embed/)、[图文 Embedding 用例](https://github.com/vllm-project/vllm/blob/main/examples/pooling/embed/vision_embedding_online.py)：输入格式和模板处理。
- [Scoring API](https://docs.vllm.ai/en/latest/models/pooling_models/scoring/)、[Qwen3-VL 重排模板](https://github.com/vllm-project/vllm/blob/main/examples/pooling/score/template/qwen3_vl_reranker.jinja)：评分配置及输入格式。
- [MinerU 安装](https://opendatalab.github.io/MinerU/quick_start/)、[依赖声明](https://github.com/opendatalab/MinerU/blob/master/pyproject.toml)：隔离环境与版本依赖。
- [MinerU tiers](https://opendatalab.github.io/MinerU/usage/tiers/)、[模型下载及配置](https://opendatalab.github.io/MinerU/usage/model_source/)、[CLI](https://opendatalab.github.io/MinerU/usage/cli_tools/)：解析分级、模型位置和调用方式。
- [MinerU VLM 启动实现](https://github.com/opendatalab/MinerU/blob/master/mineru/kit/vlm_server/vllm_server.py)、[专用 VLM 模型卡](https://huggingface.co/opendatalab/MinerU2.5-Pro-2605-1.2B)：默认专用模型及 logits processor。
