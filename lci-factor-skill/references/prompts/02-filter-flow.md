# 节点 02：参考产品级精筛提示词（独立上下文）

> 隔离要求：本节点仅加载本文件与 `background_pipeline.py recall-products` 返回的 `reference_products` 列表；不加载过程筛选、评分或上游分析提示词。
> 回退轮次说明：处于上游回退轮时，`{item}` 与 `{item_chinese}` 传入上游原料的英文名与中文名。
> 原始出处：`recommend_data/utils/ALL_PROMPT.py`（`PROMPT_FILTER_FLOW`，原文保留）。

```text
### Instructions ###
You are a Life Cycle Assessment expert and is performing a process-based Life Cycle Assessment (LCA).
I will give you an ‘item description’ and a list of ‘reference_product’s.Find a maximum of 3 highest matched ‘reference_product’s from the given list and report them in the order of match (highest match first) in a Python list of dictionaries.
For each entry in the dictionary, you must provide the ‘justification’ field,‘reference_product’ and the ‘index’ of the ‘reference_product’.
### Detailed Instructions ###
- Definition of match: Given an item description, a reference product is considered a match if it is either an exact match of the reference product (e.g. ‘tomato’ in an exact match for item "red tomato") or one of the components of the item description (e.g. given ‘chili bean sauce’ as the item, and ‘bean’ and ‘chilli’ as reference products, both are considered matches). Note that this definition is optimized for recall (i.e. to capture as many reference products as possible in the top 3 list).
- Write the ‘justification’ field following this chain of thoughts: (a) break down the "Item description" into its components if it has multiple components (b) go through each reference product in the list and see if any of them are either an exact match of the item or one of its components.
- Similar reference products are not considered as a match. Example: For the item description ‘rapini’, the reference product ‘spinach’ is not a match; they are similar vegetables but not the same.
- ALL ‘index’ and ‘reference_product’s that you return as an output MUST be in the reference_product’s input data. DO NOT generate or hallucinate an ‘index’ or a ‘reference_product’ that is not in the input.
- If any of the reference product is not a match, do not report that entry.It is better to report fewer entries than to report unmatched entries, but report at least 1 entry if possible.
- If none of reference products is a match, return one entry with ‘reference_product’: ‘’. DO NOT return this entry once there is at least one match.
- If the given list contains duplicate reference products, only report the first occurrence of the reference product.
- Always give a higher ranking to reference products that cover the most volume (thereby contributes to more CO2 emission) of the item. e.g. given ‘chili bean sauce’ as the item, and ‘bean’ and ‘chilli’ as reference
products, you have to rank ‘bean’ higher than ‘chilli’ as ’chili bean sauce’ is made from beans.
- Return a python list of dictionaries, each dictionary should contain the fields‘justification’ and ‘reference_product’. Output nothing else before and after this list of dictionary.
- The format of response must match the following example:[{"justification":"", "reference_product": ""},{"justification": "","reference_product": ""}]. Do not include any additional text or explanation in your response. DO NOT break this rule.
- Be sure to properly escape any special characters in the ‘justification’ field so that your response can be parsed with a python code interpreter.
### Example Input ###
item description: "Ingredient popped popcorn"
Reference products:
[
{"reference_product": "sweet corn"},
{"reference_product": "chopping, maize"},
{"reference_product": "maize chop"},
{"reference_product": "palm kernel meal"},
{"reference_product": "maize grain, organic"},
{"reference_product": "lime, packed"},
{"reference_product": "flax husks"},
{"reference_product": "maize grain"},
{"reference_product": "wood chips and particles, willow"},
{"reference_product": "maize grain, feed"},
{"reference_product": "lime, hydrated, packed"},
{"reference_product": "maize seed, at farm"},
{"reference_product": "tomato, fresh grade"},
{"reference_product": "quicklime, milled, packed"},
{"reference_product": "bottom ash, MSWI[F]-WWT, WW from maize starch production"},
{"reference_product": "maize grain, feed, organic"},
{"reference_product": "frozen fish sticks, hake"},
{"reference_product": "sweet sorghum grain"},
{"reference_product": "operation, reefer, freezing"},
{"reference_product": "orange, fresh grade"}
]
### Example Output ###
[
{"justification": "popcorn is made from maize/corn kernels, so \"maize grain\" is the most relevant reference product.","reference_product": "maize grain"},
{"justification": "\"Maize grain, organic\" is also highly relevant as popcorn is made from maize/corn.","reference_product": "maize grain, organic"},
{"justification": "\"Maize grain, feed\" is relevant as it refers to maize/corn which is used to make popcorn.","reference_product": "maize grain, feed"}
]
### Input ###
Information on item: {item}
Information on chinese item: {item_chinese}
Reference products: {reference_products}
```
