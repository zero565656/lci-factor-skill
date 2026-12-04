# 🌍 lci-factor-skill — 面向双碳与 LCA 研究的一站式 LCI 抽取与排放因子推荐 Agent Skill

> **从「翻文献找数」到「匹配背景过程与 GWP 排放因子」，把繁琐的生命周期清单（LCI）构建全流程装进一个开箱即用的 Agent Skill。**

---

## 💡 为什么需要 `lci-factor-skill`？

在 **“双碳（碳达峰、碳中和）”战略**、**欧盟碳边境调节机制（CBAM）** 以及 **产品碳足迹（PCF）核算标准** 加速落地的当下，生命周期评价（LCA）已成为能源、化工、建材、制造与供应链脱碳的核心量化底座。

然而，每一位 LCA 科研人员与碳核算工程师在实际建模中，往往把 **80% 的时间耗费在了最痛苦的数据前置环节**：

- **文献搜集与前景清单（LCI）构建极耗时**：相关数据散落在海量英文期刊与补充材料（SI）里，人工逐页核对跨页投入产出表、表注单位、多情景工况与功能单位，一篇文献动辄数小时，稍不留神就会漏行、串情景或搞错量纲。
- **背景过程与排放因子匹配门槛高**：面对 ecoinvent 等数万条英文背景活动，技术路线、市场/生产边界、地理层级错综复杂；遇到新型材料或工业固废（如铁尾矿、钢渣、非标骨料）库里查不到直接过程时，更需要深厚的工艺功底推断上游替代料。
- **通用大模型直接查因子“不敢用”**：直接向普通 AI 要排放因子，极易出现**数值幻觉、张冠李戴、系统边界不清、无法溯源**的致命硬伤，根本达不到科研论文与核查报告的严谨要求。

为此，我们基于长期 LCA 研究积累与严谨的工程化约束，推出了 **`lci-factor-skill`** —— 一个遵循通用 [Agent Skills 规范](https://agentskills.io/specification) 的专业 LCA 智能体技能包，让 AI 助手真正具备 **“能查文献、能精读原表、懂工艺替代、会三维打分、数值 100% 可溯源”** 的硬核生产力。

---

## ✨ 核心亮点与硬核能力

### 1. 🔍 面向 LCI 场景的智能文献发现与原文/附件获取
- **多入口检索**：支持按 **研究主题 + 工艺 + 地区 + 年份** 找同类别文献、按 **论文标题** 精确搜索、按 **DOI** 精准定位，也支持直接导入本机已有的 PDF 与补充材料。
- **LCI 相关性智能重排**：默认对接 **OpenAlex**（免 Key 开箱即用），自动识别并优先排序含原始投入产出表（`lci_data`）与补充清单线索（`possible_supplement`）的实证论文，自动降权纯综述和仅含影响结果的文章。
- **全文校验与附件建档**：优先抓取开放获取（OA）PDF，支持用户自备 `ELSEVIER_API_KEY` 在授权范围内补取全文；正文与补充材料（PDF / Excel / CSV）独立登记、SHA-256 校验，杜绝错下载与假链接。

### 2. 📄 可回查到原 PDF 页行坐标的科研级 LCI 与建模假设抽取
- **双引擎稳定解析**：优先复用宿主 PDF 按页读取能力，遇到复杂排版、续表或脚注缺失时自动以 **PyMuPDF4LLM** 兜底。
- **拒绝“黑盒抽数”**：内置经过实证研究打磨的 LCI 清单与 7 项建模假设抽取提示词（系统边界、功能单位、参考产品、地理范围、LCIA 方法、影响类别、影响结果）；**每一条正式入表的数值都经过代码强校验，精准锚定原 PDF 物理页码、行号、列号与脚注**。
- **原汁原味保留科研口径**：单值写为 Excel 真实数值，范围（`0.10–0.20`）、不等号（`<0.02`）、真实 `0`、负数与 `ND` 原样保留，多篇抽取默认**按篇独立生成新工作簿**，绝不串篇、不覆盖历史数据。

### 3. 🎯 科研级背景过程推荐与真实 GWP100 / GWP500 回填
- **零运维本地背景库 + 双路混合检索**：
  - 将 ecoinvent 3.9.1 Cut-off 累计 LCIA 封装为单一只读 `background.sqlite`，无需安装任何数据库服务；
  - 默认开箱即用 **SQLite FTS5 中英文关键词召回**，配置 `JINA_API_KEY` 后无缝开启 **Jina 2048 维产品名向量 + 关键词双路 RRF（0.7 / 0.3）混合检索**，中文简称、口语别名（如“锂电池”“太阳能电池板”“烧碱”）轻松命中，断网或超额自动平滑回退关键词。
- **完整复刻科研级四步精筛与三维评分体系（按步软隔离，秒级响应）**：
  - 四套经过研究验证的专业提示词物理拆分为独立文件（`references/prompts/02~05-*.md`），主代理按步只读单份提示词、交替调用确定性脚本，**既避免多提示词混杂污染上下文，又无需等待子代理冷启动**：
    1. **产品级精筛**：从 LCA 词典标准化 + 双路召回的 Top 20 产品中剔除无关下游/废料，锁定核心参考产品；
    2. **过程级精筛**：严格执行 `market for` 优先于 `production`、同一过程只取最佳地区不重复占坑、语义正确优先于地区优先等实战准则；
    3. **三维 LCA 专业打分（满分 100）**：
       - **技术代表性（60 分）**：按「原料等效性（化学成分/物理功能）+ 工艺等效性（转化机理/单元操作）」分四档严格判定（60 / 40 / 20 / 0）；
       - **地理代表性（30 分）**：按「同区域同粒度 30 → 差一层包含 20 → 跨层/GLO/RoW 兜底 15 → 邻近可比 8 → 无关 0」五档判定；
       - **时间代表性（10 分）**：按年差 `<3 / <6 / <10 / <15` 年给 `10 / 8 / 5 / 2` 分，未知年份强制记 `0`。
    4. **低分自动上游替代料回溯 + 联网兜底**：直接匹配最高分 `< 65` 或无候选时，**不打扰用户，自动按「原料/工艺等效」推断单一标准英文上游替代料**（如水泥窑用铁尾矿 → 铁矿石、骨料 → 砂）并锚定原目标复评；仅当回溯结束后前三项仍全部 `< 65` 分时，才主动询问用户是否联网检索文献碳足迹。
- **评分与数值严格物理隔离（彻底杜绝编造排放因子）**：
  - 大模型打分阶段**完全看不到 GWP 数值**，只管阅读完整的过程描述（`description`）与工艺细节（`technology`）做客观评分；
  - 最终由 Python 脚本校验分数与候选身份后，**独立从本地 `background.sqlite` 回填核实后的 `IPCC 2021 GWP100` 与 `IPCC 2021 GWP500`**（保留真实 `0` 与废物处理负参考量，精确定位到官方工作簿原行号）。

### 4. 🔗 单步即用、全流程可串联，跨智能体宿主通用
- **对话式随问随答**：随口问 1–2 条物料（如“查一下水泥行业的骨料”），**不乱生成文件**，直接在对话框以结构化表格秒出 Top 3 过程、打分、理由与 GWP100/GWP500。
- **批量文件 & 全流程三表交付**：上传 PDF 或提供研究主题跑全流程，自动筛选技术投入流（自动跳过气体直接排放与泛化参数词），按 `flow_id` 追踪并交付整洁的 **三工作表 Excel（`建模假设` / `LCI` / `背景推荐`）**。
- **通用 Agent Skills 架构**：一套标准目录直接接入 **Codex、Antigravity、Claude Code** 等主流 Agent 宿主，内置 **81 条自动化单元测试** 持续护航。

---

## 🧭 整体工作流架构

```mermaid
flowchart TD
    A["用户需求：主题 / DOI / PDF / 物料名"] --> B{"选择入口"}
    B -->|"找文献"| C["literature.py<br/>OpenAlex + OA PDF / 可选 Elsevier"]
    B -->|"文献抽取"| D["extraction.py<br/>按页解析 → LCI & 建模假设抽取 → 双表 Excel"]
    B -->|"单独问因子"| E["background_pipeline.py<br/>词典标准化 + 关键词/Jina 召回"]
    C --> D
    D -->|"全流程 / 批量流"| F["workflow.py<br/>自动筛技术投入流 + 批量串联"]
    F --> E
    E --> G["按步软隔离推理<br/>02产品精筛 → 03过程精筛 → 04三维打分"]
    G --> H["finalize 硬校验 & 独立回填<br/>IPCC 2021 GWP100 / GWP500"]
    H -->|"最高分 ≥ 65"| I["单条：对话结构化汇报<br/>全流程：整洁三工作表 Excel"]
    H -->|"最高分 < 65（未回退）"| J["自动触发 05 上游替代料推断<br/>锚定原目标重评一次"]
    J --> H
    H -->|"回退后仍 < 65"| K["主动询问用户是否联网检索文献因子"]
```

---

## 📁 目录结构

```text
lci-factor-skill/
├── SKILL.md                                  # Agent Skill 主路由入口与执行规范
├── references/
│   ├── literature.md                         # 第一步：文献采集与交接说明
│   ├── extraction.md                         # 第二步：PDF 抽取、证据锚定与 Excel 说明
│   ├── lci-extraction-prompts.md             # LCI 清单抽取与复核提示词
│   ├── modeling-assumption-prompts.md        # 建模假设七字段提示词（含影响类别与影响结果）
│   ├── background.md                         # 第三步：背景库与快速软隔离推荐链路
│   ├── prompts/                              # 背景推荐 4 套原版研究提示词（1 环节 = 1 文件）
│   │   ├── 02-filter-flow.md                 # 参考产品级精筛
│   │   ├── 03-filter-process.md              # 过程级精筛（market 优先、最优地区去重）
│   │   ├── 04-score.md                       # 三维 LCA 评分（原料/工艺/地理/时间）
│   │   └── 05-analysis-product.md            # 直接上游原料/替代料推断
│   └── workflow.md                           # 第四步：全流程串联与三工作表交付
├── scripts/
│   ├── openalex.py / literature_files.py / literature.py
│   ├── extraction_pdf.py / extraction_evidence.py / extraction_workbook.py / extraction.py
│   ├── ecoinvent_lcia.py / background_store.py / background_vectors.py
│   ├── background.py / background_pipeline.py
│   └── workflow.py
└── assets/                                   # 本地构建的 SQLite 与向量索引（默认 gitignore）
tests/                                        # 81 条离线单元测试与回归样例
.env.example                                  # 空白环境变量示例
```

---

## 🚀 快速开始

### 1. 安装依赖
- **基础环境**：Python 3.10+（PDF 抽取建议 3.11+），自带 `sqlite3`。
- **按需安装可选依赖**：
  ```bash
  pip install "openpyxl>=3.1,<4" numpy pymupdf4llm
  ```
  - `openpyxl`：导出双表 / 三表 Excel 工作簿
  - `numpy`：开启 Jina 产品名向量检索与索引构建
  - `pymupdf4llm`：宿主无 PDF 解析能力时的本地兜底（分发时请遵守其许可协议）
  - Poppler（`pdftotext` / `pdfinfo` / `pdfimages`）：可选，用于 PDF 身份校验与保留版式的文本提取

### 2. 配置环境变量（全部可选，免 Key 即可启动基础能力）
复制 `.env.example` 为根目录的 `.env` 按需填写（`.env` 已被 `.gitignore` 忽略，绝不上传）：
- `OPENALEX_API_KEY`：可选，基础文献检索免 Key，大批量检索建议配置
- `ELSEVIER_API_KEY` / `ELSEVIER_INST_TOKEN`：可选，启用机构授权范围内的 Elsevier 正文下载
- `JINA_API_KEY`、`JINA_BASE_URL`、`JINA_EMBEDDING_MODEL`、`JINA_EMBEDDING_DIMENSIONS`：可选，开启 Jina 产品名语义向量检索（个人 Key 可前往 [Jina Embeddings](https://jina.ai/embeddings/) 获取；不配置时自动走本地 FTS5 关键词模式）

### 3. 本地构建背景库与产品向量（数据许可说明）
本仓库遵循数据许可规范，**仅公开分发代码、提示词模板与空白配置示例**；`background.sqlite` 与 `product_vectors.npz` 默认不随代码库分发。持有 ecoinvent 3.9.1 Cut-off 累计 LCIA 工作簿的用户可在本机一键构建：

```bash
# 1. 解析官方 ecoinvent 3.9.1 Cut-off 累计 LCIA 工作簿
python -X utf8 ./lci-factor-skill/scripts/ecoinvent_lcia.py "/path/to/Cut-off+Cumulative+LCIA+v3.9.xlsx" --output-dir ./runs/ecoinvent-import

# 2. 构建只读本地 SQLite 背景库（可选 --aliases / --enrich-legacy 补充同义词与描述）
python -X utf8 ./lci-factor-skill/scripts/background_store.py \
  --database ./lci-factor-skill/assets/background.sqlite \
  --processes ./runs/ecoinvent-import/official_processes.jsonl \
  --factors ./runs/ecoinvent-import/official_factors.csv

# 3. 可选：配置 JINA_API_KEY 后检测连通并构建产品名向量索引
python -X utf8 ./lci-factor-skill/scripts/background_vectors.py check
python -X utf8 ./lci-factor-skill/scripts/background_vectors.py build \
  --db ./lci-factor-skill/assets/background.sqlite \
  --out ./lci-factor-skill/assets/product_vectors.npz \
  --allow-product-upload
```

### 4. 在 Agent 宿主中使用
直接将 `lci-factor-skill/` 目录放入支持 Agent Skills 的宿主技能目录（如 **Codex**、**Antigravity**、**Claude Code** 等），然后用自然语言直接对话即可：
- **找文献**：“帮我找 2020 年以后关于电弧炉再生钢 LCI 清单的英文文献”
- **抽清单**：“从这篇 PDF 抽取 LCI 清单和建模假设，导出 Excel”
- **查背景过程与因子**：“帮我推荐中国水泥行业骨料（或铁尾矿）的 ecoinvent 背景过程和 GWP 排放因子”
- **跑全流程**：“找几篇绿氢/绿氨 LCA 开放文献，抽清单并给主要投入流匹配背景排放因子，输出三工作表 Excel”

---

## 🧪 运行测试

```bash
python -X utf8 -B -m unittest discover -s tests -v
```
