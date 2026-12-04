# 🌍 lci-factor-skill

> **面向“双碳”与生命周期评价（LCA）研究的一站式智能体技能包（Agent Skill）——从文献搜集、清单抽取到背景过程与碳排放因子推荐，一步到位。**

---

## 💡 为什么需要 `lci-factor-skill`？

在 **“碳达峰、碳中和”**、**欧盟碳边境调节机制（CBAM）** 与 **产品碳足迹（PCF）** 核算全面推进的背景下，生命周期评价（LCA）已成为能源、化工、建材、制造与供应链脱碳的核心量化底座。

但在一线科研与碳核算工作中，最消耗精力的往往是模型计算之前的数据准备阶段：
- **数据收集麻烦**：相关研究散落在海量文献与补充材料中，人工翻阅 PDF、逐行核对投入产出表、单位脚注与建模假设，极易耗时且出错；
- **背景过程与因子推荐困难**：面对数万条专业背景数据库记录，匹配合适的工艺路线、地理代表性与系统边界高度依赖专家经验；遇到非标材料或工业固废更是无从下手；
- **通用 AI 难以直接用于科研**：直接询问普通大模型容易出现编造数值、口径混乱、无法回查原文的硬伤。

为此，我们推出了 **`lci-factor-skill`** —— 遵循通用 [Agent Skills 规范](https://agentskills.io/specification)，将科研级 LCA 数据获取、清单抽取与背景因子推荐能力封装为即插即用的智能体技能，大幅压缩前置数据调研周期，让每条结果都**有据可查、逻辑清晰、直接可用**。

---

## ✨ 核心能力

- **📚 智能文献搜集与全文获取**：支持按研究主题、论文标题、DOI 快速检索同类别 LCA 文献，自动优先筛选含清单数据的实证论文，支持开放获取（OA）PDF 与补充材料归档，并可扩展个人授权下载渠道。
- **📄 可溯源的 PDF 清单与建模假设抽取**：自动抽取文献中的生命周期清单（LCI）与核心建模假设，逐条关联原文出处，按篇输出规范整洁的 Excel 工作簿，告别繁琐人工抄表与数值幻觉。
- **🎯 专业级背景过程与碳排放因子推荐**：对接本地 ecoinvent 3.9.1 背景库，支持关键词与可选语义向量混合检索；融合 LCA 领域专业评判逻辑进行多维打分，库内无合适过程时自动触发上游替代料回溯，并独立查库回填核实后的 **IPCC 2021 GWP100 / GWP500** 排放因子；本地仍无合适结果时可按需联网检索文献因子。
- **⚡ 灵活交付、跨宿主即插即用**：单条询问在对话中直接输出结构化推荐报告；上传文献或批量任务一键串联输出整洁的三工作表 Excel（`建模假设` / `LCI` / `背景推荐`）。一套 Skill 直接适配 **Codex、Antigravity、Claude Code** 等主流智能体平台。

---

## 🚀 快速开始

### 1. 环境准备
- Python 3.10+（PDF 抽取建议 3.11+），自带 `sqlite3`。
- 按需安装可选依赖：
  ```bash
  pip install "openpyxl>=3.1,<4" numpy pymupdf4llm
  ```

### 2. 配置环境变量（可选，基础能力免 Key 开箱即用）
复制 `.env.example` 为项目根目录的 `.env`，按需填写个人 Key（`.env` 默认被 `.gitignore` 忽略）：
- `OPENALEX_API_KEY`：批量文献检索可选配置
- `ELSEVIER_API_KEY` / `ELSEVIER_INST_TOKEN`：可选，启用授权范围内的 Elsevier 下载
- `JINA_API_KEY`：可选，开启语义向量混合检索（可前往 [Jina Embeddings](https://jina.ai/embeddings/) 获取；未配置时自动使用本地关键词模式）

### 3. 本地构建背景库（数据许可说明）
本仓库仅分发代码、提示词与配置示例，不含受许可限制的第三方原始数据。持有 ecoinvent 3.9.1 Cut-off 累计 LCIA 工作簿的用户可在本机导入构建：

```bash
# 1. 解析官方 ecoinvent 3.9.1 Cut-off 累计 LCIA 工作簿
python -X utf8 ./lci-factor-skill/scripts/ecoinvent_lcia.py "/path/to/Cut-off+Cumulative+LCIA+v3.9.xlsx" --output-dir ./runs/ecoinvent-import

# 2. 构建本地只读背景库
python -X utf8 ./lci-factor-skill/scripts/background_store.py \
  --database ./lci-factor-skill/assets/background.sqlite \
  --processes ./runs/ecoinvent-import/official_processes.jsonl \
  --factors ./runs/ecoinvent-import/official_factors.csv

# 3. 可选：构建产品语义向量索引
python -X utf8 ./lci-factor-skill/scripts/background_vectors.py check
python -X utf8 ./lci-factor-skill/scripts/background_vectors.py build \
  --db ./lci-factor-skill/assets/background.sqlite \
  --out ./lci-factor-skill/assets/product_vectors.npz \
  --allow-product-upload
```

### 4. 在 Agent 宿主中使用
将 `lci-factor-skill/` 目录放入支持 Agent Skills 的宿主技能目录后，直接自然语言对话即可：
- **搜文献**：“帮我找近五年关于再生钢或绿氨 LCI 清单的英文文献”
- **抽清单**：“从这篇 PDF 抽取 LCI 清单和建模假设，导出 Excel”
- **查背景因子**：“帮我推荐中国水泥行业骨料 / 铁尾矿的背景过程和 GWP 排放因子”
- **全流程**：“找几篇相关开放文献，抽取清单并为主要投入流匹配背景排放因子，输出三工作表 Excel”

---

## 🧪 运行测试

```bash
python -X utf8 -B -m unittest discover -s tests -v
```
