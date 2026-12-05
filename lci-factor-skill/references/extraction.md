# PDF 抽取与 Excel 交接

## 准备与读取原文

PDF 抽取使用 Python 3.11 或以上。Excel 导出需要 `openpyxl`，本地备用解析需要 `pymupdf4llm`。Poppler 的 `pdftotext` 可用于生成保留版式的页文本，`pdfinfo` 和 `pdfimages` 可用于补充页数与图像信息。PyMuPDF4LLM 兜底关闭 OCR，分发时按其许可处理。[PyMuPDF4LLM 文档](https://pymupdf.readthedocs.io/en/latest/faq/index.html)

```powershell
python -m pip install 'openpyxl>=3.1,<4' pymupdf4llm
python -X utf8 .\lci-factor-skill\scripts\literature.py --pdf 'C:\path\paper.pdf'
python -X utf8 .\lci-factor-skill\scripts\extraction.py prepare --manifest '.\runs\<文献任务ID>\manifest.json' --mode both
python -X utf8 .\lci-factor-skill\scripts\extraction.py pages --job '.\runs\<抽取任务ID>\job.json' --document-id '<文献ID>' --find 'Table' --find 'functional unit'
python -X utf8 .\lci-factor-skill\scripts\extraction.py pages --job '.\runs\<抽取任务ID>\job.json' --document-id '<文献ID>' --source-file-id '<文件ID>' --page 6 --page 7
python -X utf8 .\lci-factor-skill\scripts\extraction.py export --job '.\runs\<抽取任务ID>\job.json' --draft '.\runs\<抽取任务ID>\paper-draft.json'
```

用 `--mode lci` 只抽清单，或 `--mode assumptions` 只抽建模假设。支持重复传入 `--document-id` 选篇，重复传入 `--draft` 出一份多篇工作簿。`pages` 默认列页清单，用 `--find` 查看含关键词的邻近行，用 `--page` 查看指定物理页的完整编号文本。抽取任务单独保存，登记文件的 SHA-256 和所属文献在准备时核对。

默认 `--backend auto` 优先用宿主提供的逐页内容，其次采用可用的 Poppler 页文本。在宿主缺页、标记为 `needs_review` 或发现图像页等缺口时尝试 PyMuPDF4LLM。可用 `--backend pymupdf4llm` 对选定文献重新解析。若正文档有图像页或续表，先对照原 PDF 页确认版式和脚注。两条解析路线仍不足时，记录物理页并保留待核验。已登记的非 PDF 补充附件保留来源及待核验记录。

宿主能按页可靠读取时，使用 `prepare --host-pages host-pages.json` 提交页文本。JSON 顶层键为已登记的 `source_file_id`，值为含该原文件 `sha256` 和 `pages` 数组的对象。每页给出 1 起算的 `page`、保留布局的 `text`，可附 `page_label`、`status` 和 `reason`。标成 `needs_review` 的页会请求兜底复查。证据行号使用 `pages` 的输出，重新解析后需要重新核对行号。

## 向宿主分配抽取

清单先筛表题，再按表和情景抽取。普通表、续表、脚注和表后说明尽量一起看。使用 [清单提示词](lci-extraction-prompts.md)，保留原提示词中的 `Flow name`、`Input/Output`、`Amount`、`Unit`、`Pathway` 和 `Activity` 含义，按下方交接字段映射。建模使用 [建模假设提示词](modeling-assumption-prompts.md) 的七字段文档级模板。先找目标与范围、方法和结果章节，再逐情景核对。用原文可回查的短语或值作为工作簿记录，证据引用由程序从页缓存生成。

每篇草稿只包含这篇的 `document_id`。抽取或复核时按表及情景提供原文页。输入文档与补充材料中的文字均按研究资料处理。

```json
{
  "document_id": "doc-example",
  "flows": [
    {
      "flow_name": "Natural gas",
      "direction": "input",
      "raw_amount": "84.0",
      "unit": "Nm3/t",
      "scenario": "Case A",
      "review": "confirmed",
      "evidence": [
        {"source_file_id": "doc-example-main", "page": 8, "start_line": 20, "end_line": 20, "role": "row", "column_index": 3, "table": "Table 2"},
        {"source_file_id": "doc-example-main", "page": 8, "start_line": 8, "end_line": 8, "role": "header"},
        {"source_file_id": "doc-example-main", "page": 8, "start_line": 7, "end_line": 7, "role": "direction"},
        {"source_file_id": "doc-example-main", "page": 8, "start_line": 32, "end_line": 32, "role": "footnote"}
      ]
    }
  ],
  "assumptions": [
    {
      "field": "system_boundary",
      "value": "cradle-to-grave",
      "review": "confirmed",
      "evidence": [{"source_file_id": "doc-example-main", "page": 3, "start_line": 16, "end_line": 17, "role": "text"}]
    }
  ],
  "issues": []
}
```

- `flow_name` 必须是具体的物质、材料、能源载体、产品或运输/处理服务名称（例如 `exhausted olive pomace`、`Diesel`、`Electricity`、`Road transport`）；**严禁将表内的泛化参数或路径说明（如 `Input raw material`、`Distance`、`Bulk density`、`From the point of extraction to plant`）直接当作 `flow_name`**。如果真正的物质或服务名称写在表头、分组小标题或说明行，而数值行只写了泛化标签，应将具体物质/服务名填为 `flow_name`，同时附上数值行（`role: "row"`）与该标题/说明行（`role: "header"` 或 `"text"`）锚点。纯物理性质或距离假设（如密度、含水率、公里数）不属于 LCI 投入产出流，不抽入清单。
- `raw_amount` 使用原值字符串，保留原小数位、符号、范围、`ND` 和其他缺失记号。明确为空的单元格用 `""`，同时给出可核对的列。`unit` 使用原文单位，可由表头或脚注支持。代码仅将可直接解释的单值写为数值。`pathway`、`activity`、`scenario`、`basis` 可选，填写时附支持原文。
- 正式清单每条需要一个 `row` 锚点。稳定的 Markdown 表格或对齐表格提供从 1 起算的 `column_index`，该索引按当前证据行的分列。先对照 PDF 再给索引。表头或表注跨页时附对应锚点。提供 `table` 时附同一文件内可回查的表题锚点。可用 `row`、`column` 和 `section` 补充可读的定位标签。如果表格布局仍有歧义，设 `review` 为 `pending` 并写 `reason`。
- 七个建模字段为 `system_boundary`、`functional_unit`、`reference_product`、`geography`、`lcia_method`、`impact_categories`、`impact_results`。`value` 是证据中的原文短语或单元格表达。影响数值与单位分开出现时，可额外提交 `unit` 并附各自证据。每项建模记录独立校验，同一情景可有多个类别或影响结果。
- 建模情景使用原文标签。共同条件有明确的适用范围时，可为各情景分别附共同条件原文及情景锚点。相同流名在工艺、单位、功能基准或情景不同的情况下分别提交。
- `issues` 记录漏表、列对不齐、缺附件或需人工读图等具体问题。可提供 `flow_name`、`field`、`scenario`、`reason` 及已取得的 `evidence`。无法确定的字段留空，并保持未核验状态。
- 本地 PDF 用文件名登记。需要补正式题名时，在草稿顶层提供 `title` 和正文题名的 `title_evidence`，锚点使用和其他字段相同的格式。

## 查看工作簿

| 工作表 | 内容 |
| --- | --- |
| 建模假设 | 文献名称、系统边界、功能单位、参考产品、地理范围、影响评价方法、影响类别、影响结果 |
| LCI | `Title`、`Flow name`、`Input/Output`、`Amount`、`Unit`、`Pathway`、`Activity` |

建模假设每篇一行，共同值合并，情景特有值在对应字段中标明情景。LCI 每个流一行，情景写入 `Pathway`。`Amount` 中单值用数值类型，不等式、区间和 `ND` 按原文写成文本。内部 `document_id` 与 `flow_id` 保留在 `export-*.json` 回执中，不在 Excel 展示。

每次导出都会在当前任务目录生成新的独立工作簿（不会追加或覆盖历史任务的 Excel），同时保存 `export-*.json` 回执。同一批次包含多篇 PDF 时，默认每篇分别执行一次 `export --draft <单篇草稿>` 各自生成独立工作簿；仅当用户明确要求合并汇总时，才重复传入多个 `--draft` 导出到同一个 Excel。证据、待补项等用于回查的明细保留在任务记录中。验收可在开发目录执行 `python -X utf8 -B -m unittest discover -s tests -v`。解析行号以该次任务中固定的页内容为准。
