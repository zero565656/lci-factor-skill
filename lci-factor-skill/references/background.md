# 背景库与快速软隔离推荐链路

## 一、研究主链与按步软隔离（单条查询主会话直跑，不起子代理）

背景数据推荐完整保留研究项目 `recommend_data` 的 **「产品召回 → 产品精筛 → 过程精筛 → 三维评分 → 低分自动上游回退」** 主链（去除长期记忆快捷命中与写回），主模型直接理解用户问句提取产品中英文名、行业与地区；单条或少量查询**直接在当前主会话运行脚本并按步按需读取单份提示词文件（软隔离，避免起子代理冷启动耗时）**：

| 步骤 | 执行方式 | 读取文件 / 运行脚本 | 输入与输出（最小数据面） |
| --- | --- | --- | --- |
| **Step 1 · 产品召回** | 直接跑脚本 | `scripts/background_pipeline.py recall-products` | 主模型直接传入英文/中文产品名 → LCA 词典标准化 + 双路 RRF（语义 0.7 / 关键词 0.3）返回 Top 20 `reference_products` |
| **Step 2 · 产品级精筛** | 主会话软隔离 | 按需仅读 [02-filter-flow.md](prompts/02-filter-flow.md) | 从 Top 20 筛出最多 3 个 `reference_product` |
| **Step 3 · 过程展开与精筛** | 脚本 + 软隔离 | `list-processes --product-name ...` → 按需仅读 [03-filter-process.md](prompts/03-filter-process.md) | 脚本输出轻量 `{process_name, geography}`（上限 500）→ 按 `market for` 优先、同过程只留最佳地区筛出最多 3 个不同过程 |
| **Step 4 · 详情回填与打分** | 脚本 + 软隔离 | `fetch-details --pick "过程名|地区"` → 按需仅读 [04-score.md](prompts/04-score.md) | 脚本回填完整 `description` 与 `technology`（**不含 GWP 数值**）→ 严格按 `PROMPT_SCORE` 打分 |
| **Step 5 · 校验与因子回填** | 直接跑脚本 | `scripts/background_pipeline.py finalize` | 校验 60/30/10 范围与未知年份 `time_score=0`，过滤 `<40` 取 Top 3，独立从 SQLite 回填真实 GWP100/GWP500 |
| **回退轮（若 `< 65`）** | 主会话软隔离 | 按需仅读 [05-analysis-product.md](prompts/05-analysis-product.md) | 推断 1 个标准英文上游替代料，用上游原料名重跑 Step 1–3，**Step 4 打分仍强制锚定最初用户目标**，最后合并送入 `finalize` |

### 免落盘快速命令示例

```powershell
# 1. 产品召回（支持 --embedding jina 或默认 keyword）
python -X utf8 .\lci-factor-skill\scripts\background_pipeline.py recall-products --product-en 'aggregate' --product-cn '骨料' --embedding jina

# 2. 按 02-filter-flow.md 筛出的产品名直接展开轻量过程列表（无需写中间文件）
python -X utf8 .\lci-factor-skill\scripts\background_pipeline.py list-processes --product-name 'gravel, crushed' --product-name 'gravel, round'

# 3. 按 03-filter-process.md 筛出的过程直接回填完整描述与工艺（不含 GWP）
python -X utf8 .\lci-factor-skill\scripts\background_pipeline.py fetch-details --pick 'market for gravel, crushed|RoW' --pick 'market for gravel, round|RoW'

# 4. 按 04-score.md 打分后校验并回填 GWP100 / GWP500（支持 --direct-scores 文件或 --direct-scores-json）
python -X utf8 .\lci-factor-skill\scripts\background_pipeline.py finalize --product-en 'aggregate' --product-cn '骨料' --industry 'cement' --retrieval-mode 'jina+keyword' --direct-scores .\runs\rec-demo\scores.json
```

## 二、快速单命令基线（`background.py`）

需要离线快速粗排或自动化回归时，也可使用 `scripts/background.py`（内置规则初评已与 `PROMPT_SCORE` 的地理与时间分档对齐，并支持 `--include-candidates` + `--assessment` 复核）：

```powershell
python -X utf8 .\lci-factor-skill\scripts\background.py --product '低压电力' --region '瑞士' --unit kWh --scope market
```

## 三、交付形式与低分联网询问

- **单条或少量（几条）直接询问**：脚本只输出结构化 JSON，**不生成 Excel**；智能体直接在对话中以结构化表格或分条清单汇报过程名、参考产品、地区、系统模型与版本、总分/分项分/等级、推荐理由，以及 IPCC 2021 GWP100、GWP500 与完整因子单位。
- **上传文件或批量流匹配**：结合 [全流程串联与三工作表交付](workflow.md) 使用 `workflow.py recommend-flows --workbook` 输出整洁的 Excel（支持在 `plan.json` 的 `pipeline_result` 字段直接传入各流的 `background_pipeline.py finalize` 结果）。
- **低分联网询问**：
  - **恰好 65 分达到门槛**：最终最高分 `≥ 65` 时，`web_search.status = "not_needed"`（`should_prompt: false`），直接输出本地结果。
  - **待上游回溯**：直接匹配最高分 `< 65` 且尚未执行回退轮（或未标明无法回退）时，`web_search.status = "pending_upstream"`（`should_prompt: false`），**绝不提前问用户上网，默认先自动执行节点 05 上游替代料回溯**。
  - **触发询问**：回退轮结束（或确认无合理上游原料）后，最终前三项全部 `< 65` 分（含仅有一两项低分或零候选）时，`web_search.status = "prompt_user"`（`should_prompt: true`），向用户询问：
    > “库里没找到合适的背景过程，要我去网上找找有没有可用的排放因子吗？”
  - **用户同意后**：仅启动本次文献查询，复用 `scripts/literature.py` 与 [建模假设抽取提示词](modeling-assumption-prompts.md) 提取含影响类别、影响结果、功能单位与系统边界的七项字段。
  - **用户跳过时**：保留本地结果与适用差异说明，不发起联网搜索。

## 四、因子口径与本地库构建

`factors` 分别给出 GWP100 与 GWP500、原列名、原始数据行、分子单位、参考产品基准及合并后的 `factor_unit`（如 `kg CO₂ eq/kWh`、`kg CO₂ eq/kg`、`kg CO₂ eq/m3`）。保留原值和符号（包括真实零值与废物处理 `-1` 负参考量），缺项使用空值。

本地验收源为 ecoinvent 3.9.1 Cut-off 累计 LCIA 工作簿（`Allocation, cut-off by classification`）。构建本地库命令：

```powershell
python -X utf8 .\lci-factor-skill\scripts\ecoinvent_lcia.py 'C:\data\Cut-off累计LCIA.xlsx' --output-dir .\runs\ecoinvent-import
python -X utf8 .\lci-factor-skill\scripts\background_store.py --database .\lci-factor-skill\assets\background.sqlite --processes .\runs\ecoinvent-import\official_processes.jsonl --factors .\runs\ecoinvent-import\official_factors.csv
```

## 五、Jina 向量检索配置

可在项目根目录的本地 `.env` 中配置 `JINA_API_KEY`、`JINA_BASE_URL`、`JINA_EMBEDDING_MODEL` 和 `JINA_EMBEDDING_DIMENSIONS`（变量名见 `.env.example`；个人 Key 可前往 [Jina Embeddings](https://jina.ai/embeddings/) 领取）。构建向量包前确认数据授权允许发送产品名称。

```powershell
python -X utf8 .\lci-factor-skill\scripts\background_vectors.py check
python -X utf8 .\lci-factor-skill\scripts\background_vectors.py build --db .\lci-factor-skill\assets\background.sqlite --out .\lci-factor-skill\assets\product_vectors.npz --allow-product-upload
```

本地配置锁定为 `jina-embeddings-v4` 的 2048 维向量。配置缺失、服务故障或索引指纹不符时，结果自动回退到关键词模式并在 `retrieval.reason` 记录原因。
