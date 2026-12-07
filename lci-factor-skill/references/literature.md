# 文献采集与交接

## 运行

在开发目录中运行以下命令。Python 3.10 或以上即可进行题录检索。验证 PDF 优先使用 `pymupdf`（未安装时退回 PATH 中的 Poppler `pdftotext`）。脚本会记录无法验证 PDF 的原因。

```powershell
python -X utf8 .\lci-factor-skill\scripts\literature.py --topic 'recycled steel' --process 'electric arc furnace' --region 'China' --from-year 2020 --limit 5
python -X utf8 .\lci-factor-skill\scripts\literature.py --title 'Life-Cycle based methods for sustainable product development' --limit 3
python -X utf8 .\lci-factor-skill\scripts\literature.py --doi 10.1016/j.jclepro.2025.146120
python -X utf8 .\lci-factor-skill\scripts\literature.py --pdf '.\paper.pdf' --supplement 'paper.pdf=.\inventory.xlsx'
```

可重复传入 `--topic`、`--title`、`--query`、`--doi`、`--pdf` 和 `--supplement`。`--query` 传入自定义检索词。`--limit` 限制主题、题名及自定义检索选出的数量，单独指定的 DOI 始终保留。地区和工艺是检索关键词，结果是否符合用户的研究范围仍需依据论文内容判断。`--metadata-only` 只查题录，保留已知获取线索。

OpenAlex 基础检索默认不需要 Key，批量检索可设置 `OPENALEX_API_KEY`。想使用 Elsevier 补取可设置 `ELSEVIER_API_KEY`，有机构令牌时设置 `ELSEVIER_INST_TOKEN`。在本机环境设置变量，变量名见项目根目录的 `.env.example`。运行清单只记录凭证配置状态。可用额度与访问权限以服务返回为准。 [OpenAlex 认证](https://help.openalex.org/api/authentication/) · [Elsevier 正文检索 API](https://dev.elsevier.com/documentation/FullTextRetrievalAPI.wadl)

用 `--main 'DOI=路径或直链'` 补登记已核清来源的正文 PDF。用 `--supplement 'DOI=路径或直链'` 登记已确认关联的附件，未提供 DOI 的本地正文可用 `--pdf` 对应的文件名作为关联标识。只发现线索时使用 `--expect-supplement DOI`。采集入口能保存 PDF 和常见表格附件。登记时保留正文与附件各自的获取和关联状态，后续环节再读取清单表格内容。

## 查看结果

每次运行使用新的 `runs/<run_id>/`，也可通过 `--runs-dir` 更改父目录。命令打印该次运行的 `manifest.json` 位置。

| 文件 | 内容 |
| --- | --- |
| `manifest.json` | 任务 ID、阶段、输入摘要、规则版本、配置状态、实际查询及命中数、输出位置 |
| `documents.jsonl` | 每篇论文一条，含题名、DOI、落地页、正文状态、附件状态、尝试记录及文件 ID |
| `files.jsonl` | 每份成功登记的文件一条，含所属文献、关联类型、来源、获取渠道、实际格式、版本、访问状态、哈希和解析状态 |
| `files/` | 正文与附件，按稳定文件 ID 命名 |

正文状态包括可用 PDF、仅有 XML 或 HTML、仅题录、权限不足、限流和校验失败。附件状态分为可用、部分可用、获取失败、有线索但缺失、情况未知。`parse_ready_file_ids` 指向可交给后续环节的已登记文件。批次中某篇失败时可继续处理其他文献。`partial` 表示有检索、获取或附件缺口，具体原因记录到条目。所有发现请求均失败且没有文件时，命令退出码为 1，仍保留结果清单。

## 验收命令

在开发目录运行离线回归。联网验收为第二条命令。它包含一个基础主题检索，以及开放全文、仅题录和有结构化补充清单的三个已知 DOI。最后一个案例的附件由出版者明确链接到 Zenodo。 [出版者原文](https://link.springer.com/article/10.1007/s11367-023-02246-x) · [Zenodo 补充清单](https://zenodo.org/records/8311383)

```powershell
python -X utf8 -B -m unittest discover -s tests -v
python -X utf8 .\lci-factor-skill\scripts\literature.py --query 'life cycle inventory' --limit 1 --doi 10.1016/j.jclepro.2025.146120 --doi 10.1007/bf02978462 --doi 10.1007/s11367-023-02246-x --supplement '10.1007/s11367-023-02246-x=https://zenodo.org/records/8311383/files/SI2%20LCI%20data.xlsx?download=1' --expect-supplement 10.1016/j.jclepro.2025.146120
```

验收时应看到开放 PDF 保留实际版本、订阅样本保留题录、Zenodo XLSX 单独关联到论文。航空燃料论文已有补充数据线索，本例保留附件缺口，因此任务状态为 `partial`。
