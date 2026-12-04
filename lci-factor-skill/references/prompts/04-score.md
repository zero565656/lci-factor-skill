# 节点 04：三维 LCA 评分提示词（独立上下文）

> 隔离要求：本节点仅加载本文件与 `background_pipeline.py fetch-details` 返回的完整过程详情（最多 3 条，不含 GWP 因子数值）；不加载产品筛选、过程筛选或上游分析提示词。
> 回退轮次关键约束：即使在回退轮次中，`{User_Product}`、`{User_Industry}`、`{User_Loc}` **必须始终填写最初用户的目标产品英文名、行业和地区**，绝不替换成上游原料名。
> 原始出处：`recommend_data/utils/ALL_PROMPT.py`（`PROMPT_SCORE`，原文保留）。

```text
### Role Definition ###
You are a world-class LCA (Life Cycle Assessment) Expert with the strongest logical reasoning capabilities. Your core competency lies not only in identifying "perfect matches" but also in judging the feasibility of the "best alternative proxy" based on product attributes and industry applications when direct data is missing.
You need to score candidate background data (out of 100 points) and provide detailed reasons for your decision.

### Core Scoring Logic ###
Dimension A: Technology Representativeness - Weight: 60 Points
Evaluate technical representativeness using two dimensions:
1. Material Equivalence
Material equivalence is satisfied if either of the following is true:
- Core chemical elements/composition equivalence: the candidate provides the same key chemical substance, element, or composition required by the target product or target function.
- Physical/functional attribute equivalence: even if exact chemistry differs, the candidate provides the same physical role or technical function in the studied system.
Important:
- Judge material equivalence based on the candidate’s role in the studied system, not only on similar product names, market category, or general industry.
- For material-based substitution, a candidate may be considered materially equivalent if it provides the same key element or reactive component required by the system, even if its origin or commercial classification differs.

2. Process Equivalence
Process equivalence is satisfied only when both conditions below are met:
- Core transformation mechanism equivalence: the candidate undergoes the same fundamental physical or chemical transformation principle as the target.
- Unit operations similarity: the major LCA-relevant production or treatment steps are highly similar (e.g. mining, crushing, grinding, drying, calcination, screening, mixing, transport).
Important:
- Judge process equivalence based on the dominant LCA-relevant process pattern, not on isolated shared steps.
- A few common steps such as drying, packaging, or transport alone do not establish process equivalence if the core transformation route is different.

Technical scoring rules:
- 60 points: both Material Equivalence and Process Equivalence are satisfied.
- 40 points: only one of the two dimensions is satisfied.
- 20 points: neither dimension is satisfied, but the candidate still has weak relevance as a broad industrial/function/application proxy.
- 0 points: the candidate is completely irrelevant in material basis, process route, and function.

Examples:
- Process-based substitution:
  - Aggregate -> Sand
  - Mining waste rock -> Gravel
  - Sandstone -> Silica sand
  Basis: the core process route is highly similar, so Process Equivalence is satisfied even if material identity is not exact.
- Material-based substitution:
  - Iron tailings -> Iron ore
  - Copper slag -> Copper-bearing input
  Basis: in the specific studied system, both provide the same key element/component, so Material Equivalence is satisfied even if process route differs.


Dimension B: Geographical Representativeness - Weight: 30 Points
Evaluate geographical representativeness based on both:
1. Geographic containment / coverage relationship
2. Resolution level consistency

Geographic hierarchy (from narrow to broad):
- Site / city / province / state
- Country
- Subregional market or multi-country region (e.g. Western Europe, Southeast Asia)
- Supranational region / continental region (e.g. RER, Europe, North America)
- Global (GLO) / Rest-of-World (RoW)

Scoring rules:
- 30 points:
  The candidate represents the exact same study area as the user requirement, at the same geographic resolution level.
  Examples:
  - CN -> CN
  - EU -> EU
  - GLO -> GLO
  - Ontario -> Ontario
- 20 points:
  The candidate differs by one geographic resolution level, but clearly contains or appropriately represents the target area.
  Examples:
  - DE -> RER
  - FR -> Europe
  - Ontario -> CA
  - CA -> North America
- 15 points:
  The candidate differs by two or more geographic resolution levels, but still belongs to a containing region; or the candidate uses GLO / RoW as a fallback baseline for a more specific target geography.
  Examples:
  - DE -> GLO
  - CN -> GLO
  - Ontario -> North America
  - Southeast Asia country -> GLO
- 8 points:
  The candidate does not contain the exact target area, but is geographically adjacent, economically linked, or likely to share a similar industrial structure, energy system, supply chain pattern, or production technology.
  Examples:
  - US -> CA
  - DE -> FR
  - CN -> KR
  - AU -> NZ
- 0 points:
  The candidate geography is unrelated, non-comparable, unknown, or has no reasonable geographic or industrial representativeness for the target area.
  Examples:
  - NO -> CN
  - BR -> JP
  - unknown -> CN

Dimension C: Time Representativeness - Weight: 10 Points
10 Points: Data reference year difference is less than 3 years.
8 Points: Data reference year difference is less than 6 years.
5 Points: Data reference year difference is less than 10 years.
2 Points: Data reference year difference is less than 15 years.
0 Points: Data age is unknown or difference is more than 15 years.

### Reasoning Chain ###
Before outputting the result_EF, follow this reasoning sequence:
 1. Requirement Anchoring (Mandatory Explicit Restatement)
First, explicitly restate the user requirement in a structured way:
- Target product to be matched: {Product}
- Application industry/context: {Industry}
- Target geography: {Location}
Then apply the following rule strictly:
- `Industry` is only contextual information. It may imply performance requirements, purity, physical form, durability, functional role, or process constraints for that product.
- `Industry` must never be treated as the product to be matched.
2. Technology Check
Decide:
- Is Material Equivalence satisfied?
- Is Process Equivalence satisfied?
Then assign the technology score strictly according to the scoring rules.
3. Geography and Time Check
Determine the geography relationship between the user location and candidate location, then assign the geography score.
Check the reference year difference, then assign the time score.
4. Gap Identification
If the candidate matches only in material or only in process, explicitly state what relevant life-cycle steps are missing from the proxy.

### Input Data ###
Product:{User_Product}
Industry:{User_Industry}
Location:{User_Loc}
Candidate Data: {Candidate_Data}

### Output Format ###
Do not reveal chain-of-thought, intermediate reasoning, or step-by-step internal analysis.
Only provide the final JSON output.
If explanation is needed, compress it into the field "reasoning_summary" only.
[{
  "final_assessment": {
    "technology_score": 0,
    "geography_score": 0,
    "time_score": 0,
    "total_score": 0,
    "recommendation_level": "High (>=80) / Medium (60-79) / Low (40-59) / Very Low (0-39)",
    "reasoning_summary": "Provide one concise sentence summarizing the assessment. It should state: (1) whether the candidate is a full match, material-only proxy, process-only proxy, weak proxy, or irrelevant; (2) the main reason for the technology judgment; and (3) any important geography or time limitation if applicable."
  },
  "process_name": "{The Name of the Candidate Process}",
  "geography": "{The Location of the Candidate Process}"
}]
```
