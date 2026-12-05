# 全流程串联与三工作表交付

本参考用于「找文献 → PDF 抽取 → 指定或自动筛选清单流 → 背景过程与因子批量推荐 → 三表 Excel」全流程，以及已存在第二阶段 `export-*.json` 时的批量流推荐。

## 运行命令

从开发目录运行。`workflow.py` 位于 `lci-factor-skill/scripts/workflow.py`，依赖第二阶段 `extraction.py export` 生成的 `export-*.json` 回执。

```powershell
# 1. 查看并筛选待匹配清单流（默认自动筛出明确的技术投入流）
python -X utf8 .\lci-factor-skill\scripts\workflow.py select-flows --export '.\runs\<抽取任务ID>\export-<id>.json' --auto-inputs

# 2. 按用户指定的流名或 flow_id 批量推荐，并生成三工作表 Excel（建模假设 / LCI / 背景推荐）
# 默认 --embedding auto（已配 JINA_API_KEY 自动启用 2048 维混合检索，未配自动走关键词）
python -X utf8 .\lci-factor-skill\scripts\workflow.py recommend-flows `
  --export '.\runs\<抽取任务ID>\export-<id>.json' `
  --flow-name 'Electricity' --flow-name 'Natural gas' `
  --workbook '.\runs\<抽取任务ID>\lci-with-factors.xlsx' `
  --output '.\runs\<抽取任务ID>\workflow-recommend.json'

# 3. 结合宿主复核草稿、上游回溯参数与低分联网决策，重新发布三表 Excel
python -X utf8 .\lci-factor-skill\scripts\workflow.py recommend-flows `
  --export '.\runs\<抽取任务ID>\export-<id>.json' `
  --auto-inputs `
  --plan '.\runs\<抽取任务ID>\recommend-plan.json' `
  --workbook '.\runs\<抽取任务ID>\lci-with-factors.xlsx' `
  --output '.\runs\<抽取任务ID>\workflow-recommend.json'
```

## 清单流筛选规则

1. **优先匹配用户指定的流**：支持 `--flow-id` 精确指定和 `--flow-name` 按流名指定。同名但情景、工艺（`Pathway`）、活动（`Activity`）或单位不同的流各自保留独立的 `flow_id`，分别执行推荐，不合并。
2. **默认自动筛选技术投入流（`--auto-inputs`）**：仅保留 `direction == "input"` 且流名明确的技术系统投入流；产出产品（`output`）、直接排放/基本流（如 `Carbon dioxide`、`Emissions to air`、`Wastewater`、`Ambient air` 等）及语义不明的占位项（如 `Not mentioned`、`Total`）留在 `LCI` 表中，不自动送背景推荐，并在 `skipped` 记录跳过原因。
3. **复合单位保护**：清单表中常见的复合比率单位（如 `kWh/t`、`t/y`、`Nm3/t`）不会直接拿去硬过滤 ecoinvent 参考单位（如 `kWh`、`kg`），原清单量、单位和基准记入查询上下文，供宿主模型核对适用口径。

## 批量复核配置 `plan.json`

需要按流定制地区、工艺、上游原料、宿主语义复核分或记录低分联网决策时，传入 `--plan plan.json`：

```json
{
  "defaults": {
    "system_model": "Cut-off"
  },
  "flows": {
    "flow-example-1": {
      "pipeline_result": "rec-flow-1/final.json"
    },
    "flow-example-2": {
      "product": "electricity, low voltage",
      "region": "CH",
      "scope": "market"
    }
  }
}
```

每条流优先通过 `pipeline_result` 接入五节点解耦推荐脚本 `background_pipeline.py finalize` 的核验结果（生成回执时务必传入对应的 `--flow-id`，且目标产品名与清单流名或 `plan.json` 中的 `product` 保持一致；导入时会校验 `flow_id`、数据库指纹与查询条件，并按当前库重新回填因子数值）；未提供 `pipeline_result` 时自动调用 `background.py` 规则初评。

## 低分联网询问与单次触发

- 对每条清单流，先完成直接匹配；最高分低于 65 或无候选时，**默认先尝试一次直接上游原料回溯**（或填 `upstream_reason` 标记无法确定上游原料），回溯完成前不询问用户上网。
- **回溯结束后，最终前三项都低于 65 分**（包括仅有一两项低于 65 或零候选；**恰好 65 分视为达到门槛**），结果在 `low_score_flows` 列出待确认项，由智能体向用户询问：
  > “库里没找到合适的背景过程，要我去网上找找有没有可用的排放因子吗？”
- **用户同意**：仅针对本次查询启动第一步 `literature.py` 搜集文献，并直接复用 [建模假设抽取提示词](modeling-assumption-prompts.md) 从文献抽取含影响类别、影响结果、功能单位与系统边界的七项字段；在 `plan.json` 中记录 `web_search_decision: "agreed"`。
- **用户跳过**：保留本地推荐结果及适用差异说明，在 `plan.json` 中记录 `web_search_decision: "skipped"`。

## 三工作表交付与部分失败处理

- `建模假设`（8 列）与 `LCI`（7 列）均直接面向用户阅读，不在 Excel 中展示内部 `ID` 或 `Flow ID`（相关唯一标识保留在 `export-*.json` 与 `workflow-recommend.json` 中用于内部绑定与校验）。
- 新增第三张工作表 **`背景推荐`**，保持整洁的 12 列结构：`Title`、`Flow name`、`Pathway`（区分同名流的不同工艺/情景）、`Process name`（完整不拆分的 `活动名 | 参考产品 | Cutoff, S`）、`Region`、`Version`、`Score`、`Grade`、`Reason`、`IPCC 2021 GWP100`、`IPCC 2021 GWP500`、`Factor unit`（如 `kg CO₂ eq/m3`、`kg CO₂ eq/kWh`）。
- **Excel 只写入有实际匹配结果的推荐行**：`flow_id`、过程文档链接、待上游回溯状态和低分联网询问话术仅保存在 `workflow-recommend.json` 任务回执中，不在 Excel 表格中写入技术 ID 列、空行或对话提示语。
- 遇到缺全文、缺附件、单篇抽取失败或某条流无本地匹配时，任务状态记为 `partial`，保留失败原因与缺口，继续交付已成功部分的 Excel 与推荐结果。

## 跨宿主运行前提

- 通用目录结构遵循 Agent Skills 规范，可在 Codex 及其他支持 Agent Skills 的智能体宿主中复用同一套 `SKILL.md`、`references/` 与 `scripts/`。
- 运行脚本需宿主能读写任务目录并执行带 `sqlite3` 的 Python 3.10+（PDF 抽取建议 3.11+）；Excel 导出需 `openpyxl`，向量检索需 `numpy`，联网文献检索与 Jina 检索需可访问对应外部服务。
