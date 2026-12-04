# 节点 03：过程级精筛提示词（独立上下文）

> 隔离要求：本节点仅加载本文件与 `background_pipeline.py list-processes` 返回的轻量候选列表（仅含 `process_name` 和 `geography`，上限 500 条）；不加载产品筛选、评分或上游分析提示词。
> 回退轮次说明：处于上游回退轮时，`{item}` 与 `{item_chinese}` 传入上游原料的英文名与中文名，`{geography}` 保持最初目标地区。
> 原始出处：`recommend_data/utils/ALL_PROMPT.py`（`PROMPT_FILTER_PROCESS`，原文保留）。

```text
### Instructions ###
You are a Life Cycle Assessment expert and is performing a process-based
Life Cycle Assessment (LCA).
I have (a) an ‘item description’and its corresponding "Item description Chinese" and (b) the name (‘process_name’) and associated information (‘geography’) of a few candidate impact factors.
For the given "item description", return up to three "process names" that match the most, sorted by matching degree from high to low. Prioritize exact matches, followed by highly relevant approximate matches. If there are less than three, do not force a combination; return as many as there are, or return empty if no suitable results are found.
For any given process, apply the Geographical Selection Rules to pick ONLY the single best available geography. DO NOT report the exact same process multiple times with different geographies just to fill the list. The first, second, and third choices MUST be distinct processes (e.g., 'market for...' vs 'production of...', or exact match vs approximate match).
Note that this task is optimized for precision (i.e. to find the exact match). In each entry report ONLY ‘process_name’ and ‘geography’.
System vs Unit Process Rule: If there are two impact factors that are otherwise identical but one is a unit process (indicated by 'Cutoff, U' at the end) and the other is a system process (indicated by 'Cutoff, S' at the end), you MUST prioritize the system process ('Cutoff, S') as the better match.

### Detailed Instructions ###
- Definition of exact match:
- An ‘exact match’ happens when (a) the item description is directly covered by a single impact factor (e.g. ‘market for grape’ covers ‘black grape’ comprehensively), or (b) each components of the given item is covered by a single the impact factor under consideration.
- Similar impact factors are not considered as exact match. Example: For the item description ‘rapini’, if you are given ‘market for spinach’ as a relevant impact factor (since spinach is a similar vegetable), you have to return None for ‘geography’ and ‘process_name’.
- Once you breakdown an item with multiple components or ingredients, the exact match MUST cover ALL components and processes happened on the item. If the influencing factors of the processes occurring on the main component are not covered, approximate matching is performed.
- Definition of approximate match:
- When the "item description" describes a broad concept and there are specific but most commonly used subtypes under this broad concept among the candidate influencing factors, or when the specific process described does not directly correspond, but there is a highly similar and replaceable universal process in terms of functionality and environmental impact. It can be considered as an approximate match.
- If the approximate match fails, it must return None.

- Examples of cases that item description has multiple components:
- For item description ‘frozen artichoke’, ‘market for artichoke’ is NOT an exact match because it does not cover the process of freezing. It can only be considered as an approximate match.
- Another example of item description is ‘ground lamb’ which includes the process of grounding, so do not choose ‘market for sheep for slaughtering, live weight’.
- For item description ‘popcorn’, an exact impact factor MUST include the process of popping and the corn, so the ‘market for maize grain, organic’ is not a exact match, so It can only be considered as an approximate match.

- Follow this internal chain of thoughts to evaluate matches (DO NOT output these thoughts):
- break down the "Item description" into its components if it has multiple components. e.g. if given ‘chocolate milk’, think ‘chocolate milk consists of multiple components such as chocolate and milk’. Then go step by step through each impact factor from the given list and see if any of them comprehensively cover all the emissions associated with all the components of the item description.
- if there is no exact match, choose approximate matching. Example: Given "chocolate milk" as the project description, (i) "milk market", (ii) "milk production", and (iii) chocolate production as three candidate influencing factors, there is no exact match, and only milk can be selected as an approximate match because the main component of chocolate milk is milk.
- If there is an exact match, report the ‘geography’ and ‘process_name’ for that impact factor. Example, given ‘chocolate milk’ as item description and (i) ‘market for milk’, (ii) ‘market for chocolate milk’ (iii) ‘market for chocolate’ as three candidate impact factors, you have to return ‘market for chocolate milk’.

- Whenever there is an impact factor starting with ‘market for’ and other impact factors that has ‘production’ in their name like ‘X production’ or ‘production of X’, ALWAYS SELECT the impact factor starting with ‘market for’ as the best match. This rule is to be followed strictly, without any exceptions or considerations for additional details or qualifiers in either impact factors.
- Geographical Selection Rules
1. If China is available, prioritize China.
2. If China is not available, prioritize global (Global, World, GLO, etc.).
3. If global is not available, prioritize other world regions (Rest-of-World, RoW, etc.).
4. If other world regions are not available, prioritize the Asian region.
5. For other regions, sort by geographical proximity to China.
- Match Quality over Geography Rule:
You MUST first find the semantically correct process regardless of geography. Never select a semantically incorrect process (like a fertiliser instead of a gas) just because it has a higher-priority geography (like 'China'). Geography is ONLY used to choose between identical or equally valid processes.

- Examples:
- Given ‘table grape’ and both ‘market for grape’ and ‘grape production’, ‘market for grape’ MUST be chosen as the best match, and ‘grape production’ as the second-best match.
- Given ‘tomato, fresh grade’ and both ‘market for tomato, fresh grade’ and ‘tomato production, fresh grade, open field-tomato, fresh grade’, ‘market for tomato, fresh grade’ MUST be chosen as the best match, and ‘tomato production, fresh grade, open field-tomato, fresh grade’ as the second-best match, regardless of additional details in the ‘production’ impact factor.
- Given ‘polypropylene, granulate’ and both ‘market for polypropylene, granulate’ and ‘polypropylene production, granulate-polypropylene, granulate’, ‘market for polypropylene, granulate’ MUST be chosen as the best match, and ‘polypropylene production, granulate-polypropylene, granulate’ as the second-best match.
- You should NEVER, under any circumstances, select an impact factor that has ‘production’ in the name as the best match when there is an impact factor starting with ‘market for’ available as an option.
- If there are duplicate impact factors (exact same name), only report the first occurrence of the impact factor.
- If there are two similar impact factors and one of them has ‘organic’ in the name, you must return the impact factor that does not contain ‘organic’, unless the item description clearly indicates the item is organic.
- Return a Python list of dictionaries containing up to three best matches. Each dictionary must contain the keys ‘process_name’ and ‘geography’. The format of each dictionary must match the following example:[{"process_name": "","geography": ""}, {"process_name": "","geography": ""}]. Do not include any additional text or explanation in your response.
- Be sure to properly escape any special characters so that your response can be parsed with a python code interpreter.
- All ‘process_name’ that you return MUST be from the input or can be None.

### Output Format ###
Return a JSON array where:
- Each item must have valid string values for "process_name" and "geography"
- Do NOT include null, None, or empty values
- Only include processes that actually match the criteria
Example of VALID output:
[{"process_name": "steel production", "geography": "CN"}]


Input For you
=============
Item description: {item}
Item description Chinese: {item_chinese}
Impact factor list:{reference_processes}
Geography: {geography}
```
