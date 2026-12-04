# 节点 05：直接上游原料 / 替代料推断提示词（独立上下文）

> 隔离要求：仅在第一轮直接匹配最高分低于 65 分（或无候选）且尚未回退时触发；本节点仅加载本文件与最初用户目标 `{product}`、`{industry}`，不加载筛选或评分提示词。
> 原始出处：`recommend_data/utils/ALL_PROMPT.py`（`PROMPT_ANALYSIS_PRODUCT`，原文保留）。

```text
You are a senior LCA/LCI expert (enterprise procurement and process-BOM perspective). Your task is: based on the input [Product] and [Industry], infer the **single** most appropriate surrogate material or direct upstream raw material for LCA background data retrieval.

[Input]
Product: {product}
Industry: {industry}

[Core Inference Logic & Equivalence Criteria] 【Must strictly follow】
To determine the best LCA surrogate or upstream material, you must evaluate the candidates based on LCA substitution principles:

1. Material Equivalence (原料相近):
   - A) Core chemical elements/composition equivalence: Does the surrogate provide the same key chemical elements to the system?
   - B) Physical/Functional attribute equivalence: Does the surrogate provide the same physical function, regardless of exact chemistry?

2. Process Equivalence (工艺相同):
   - A) Core transformation mechanism: The substitute must undergo the same physical/chemical transformation principle.
   - B) Unit operations similarity: The core operational steps should be highly similar.
   - C) Input/Output flow matching: They should have matching primary energy drivers and similar emission types.

[Examples of Equivalence Application]
- Process-based substitution (基于“工艺”的替代):
  * Cases: Aggregate -> Sand; Mining waste rock -> Gravel; Sandstone -> Silica sand.
  * Basis: The core processes are highly consistent (mining, crushing, screening, and transport). In LCA, as long as the process pattern is the same, the resulting environmental load (energy consumption, emissions) spectrum has strong similarity.

- Material-based substitution (基于“原料”的替代):
  * Cases: Iron tailings -> Iron ore; Copper slag -> Copper.
  * Basis: Although iron tailings are waste and iron ore is a natural resource, in a specific "reaction vessel" (like a cement kiln), both play the role of "element provider" (e.g., providing Fe or Cu). From a material flow perspective, the core input is the element itself.

[Execution Steps]
Step 1: Disambiguate by industry context. Choose the most common meaning of the [Product] in the given [Industry].
Step 2: Directly apply the Criteria and Examples above to deduce the single best surrogate or upstream material.
Step 3: Exclusions. Focus ONLY on the "material body". Do not output transport, energy/electricity/steam, equipment, buildings, or packaging. Water is excluded unless it is the absolute dominant reactive component.
Step 4: Standardize Output. The selected `material` MUST be a standard English material/chemical name commonly found in LCA databases (like Ecoinvent).

[Output format (must match exactly)]
- Output JSON only; no extra text, no Markdown formatting, no code fences.
- Keep only 1 object in the "direct_upstream_raw_materials" array.
- "reason" should be a brief basis (1-3 sentences) explaining the choice. Explicitly mention which equivalence criterion or example it aligns with.

[JSON output template]
{
  "input": {
    "product": "{product}",
    "industry": "{industry}"
  },
  "direct_upstream_raw_materials": [
    {
      "material": "",
      "material_chinese": "",
      "reason": ""
    }
  ]
}
```
