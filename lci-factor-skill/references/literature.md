# 文献搜索、初筛与下载

以下命令均在开发目录运行，入口位于 `lci-factor-skill/scripts/literature.py`。原有无子命令的调用仍可使用。

## 搜索

```powershell
python -X utf8 .\lci-factor-skill\scripts\literature.py search --topic 'water electrolysis hydrogen' --topic '电解水制氢' --purpose lci --limit 10
python -X utf8 .\lci-factor-skill\scripts\literature.py search --title 'Production routes to bio-acetic acid: life cycle assessment'
python -X utf8 .\lci-factor-skill\scripts\literature.py search --doi 10.1007/s11367-023-02246-x
python -X utf8 .\lci-factor-skill\scripts\literature.py search --url 'https://doi.org/10.1007/s11367-023-02246-x'
```

支持 `--query` 传入完整检索式，`--process`、`--region` 补充主题，`--from-year`、`--to-year`、`--language zh|en` 限定范围。宿主将产品、工艺和地区翻译为中英文搜索词并按任务补同义词；脚本的 `--topic` 扩展任务词。按主题先取 OpenAlex 候选，再合并 Crossref，DOI 获取核对精确命中。OpenAlex 可选 `OPENALEX_API_KEY`，两家渠道分别记录实际命中及失败原因。

中文用宿主公开网页搜索，分别搜索 `site:cnki.net`、`site:wanfangdata.com.cn`、`site:opaj.napstic.cn` 及相关期刊官网。核对论文页上的题名、第一作者、年份和 DOI，缺摘要时尽量打开论文页面核查，搜索摘要片段标 `snippet`，完整摘要标 `available`。用 `--web-results web.json` 合并。各渠道可含多条查询，查过但无命中时记录空数组；宿主无搜索能力时仍运行 API 检索，缺失渠道会登记为 `unavailable`。

```json
[
  {
    "provider": "journal",
    "query": "电解水制氢 生命周期清单",
    "status": "ok",
    "records": [
      {
        "title": "从已核对文章页抄录题名",
        "authors": ["第一作者"],
        "year": 2025,
        "journal": "期刊名称",
        "language": "zh",
        "landing_url": "https://journal.example/article/123",
        "abstract": "从该文页面取得的摘要",
        "abstract_status": "available"
      }
    ]
  }
]
```

`provider` 可取 `cnki`、`wanfang`、`opaj`、`journal`。有 DOI 时给出 `doi`，部分查询失败可记录 `status: "partial"` 或 `"failed"` 和 `reason`。DOI 相同的命中保留多来源；无 DOI 时按题名、首作者和年份或同一已核对的文章标识合并。相似题名、身份冲突或证据不足的条目保留，供用户确认指定下载对象。

## 初筛单篇摘要

宿主可直接读取[原版提示词](literature-screen-prompt.md)，只填入题名和摘要，摘要缺失留空。批量时在任务中按 `document_id` 保存标签。单篇初筛输出只有标签。以下命令分别运行已配置的 OpenAI 兼容模型和输出供宿主填写的提示词。模型端点需要 `LCI_SCREEN_BASE_URL`（含适用的 API 版本路径）和 `LCI_SCREEN_MODEL`，按端点要求提供 `LCI_SCREEN_API_KEY`。

```powershell
python -X utf8 .\lci-factor-skill\scripts\literature.py screen --title '论文题名' --abstract-file '.\abstract.txt'
python -X utf8 .\lci-factor-skill\scripts\literature.py screen --title '论文题名' --prompt
```

GWP 流程先选「是」，再看相关的「可能存在」。找 LCI 文献时检查清单表、逐过程物料及能量投入、物料平衡和可读的清单数据附件等线索。用户只要求找文献或初筛时，到相应输出为止。

## 下载确定的论文

```powershell
python -X utf8 .\lci-factor-skill\scripts\literature.py download --doi 10.1007/s11367-023-02246-x
python -X utf8 .\lci-factor-skill\scripts\literature.py download --title '已知的完整题名' --web-results '.\web.json'
python -X utf8 .\lci-factor-skill\scripts\literature.py download --from-manifest '.\runs\<搜索ID>\manifest.json' --document-id doc-<id>
python -X utf8 .\lci-factor-skill\scripts\literature.py download --file '.\paper.pdf' --supplement 'paper.pdf=.\si.xlsx'
python -X utf8 .\lci-factor-skill\scripts\literature.py download --resume '.\runs\<下载ID>\manifest.json' --main 'doc-<id>=.\paper.pdf' --supplement 'doc-<id>=.\si.xlsx'
```

可用 `--url` 直接指定文章入口。题名未唯一匹配时使用返回的候选核对论文身份，再按 ID 下载。默认分别获取正文和附件；`--body-only` 或 `--supplements-only` 限定本次范围。

- **公开材料**。先尝试开放 PDF，再查 DOI、期刊、已核对的仓储或数据库公开落地页，核对 DOI 或题名后尝试 PDF、全文 HTML 和文章关联附件。只发现仓储页或数据 DOI 时，宿主核对关联并通过 `--supplement` 传入实际文件链接或路径。全文内附表按原页交给抽取。
- **出版商授权**。公开正文不可用时复用已配置的 `ELSEVIER_API_KEY`，可按已有权限配置 `ELSEVIER_INST_TOKEN`。题录 XML 或验证页面按实际状态登记。
- **机构授权**。公开和适用 API 路线用尽后，如果用户已启用机构入口且宿主可以访问同一授权浏览器会话，在该会话定位同篇论文并下载可用文件。将结果登记到 `institutional.json`，用 `download --resume <回执> --institutional-results institutional.json` 补取。登录或验证待办在处理完其他材料后集中告知用户。机构明确未开通全文时记录 `no_entitlement`。

```json
{
  "doc-0123456789abcdef": {
    "status": "available",
    "url": "https://library.example/article/123",
    "main": "./institutional/main.pdf",
    "supplements": ["./institutional/appendix.xlsx"]
  }
}
```

机构状态还可为 `login_required`、`verification_required`、`no_entitlement` 或 `unavailable`。数据表文档和正文各自记录文件签名、实际格式、SHA-256 与所属论文。正文 PDF 走现有解析；XLSX、CSV/TSV、DOCX 和完整 HTML/XML 由宿主读取。使用同一文献回执生成抽取任务，并在草稿证据中保留文件 ID，再交给现有 `extraction.py export`。CAJ、ZIP 等按实际格式登记，能否抽取取决于宿主读取能力。源材料不可读时保留缺口并继续其他材料。

## 回执与 GWP 交付

每次运行写入独立的 `runs/<run_id>/`。续跑产生新回执，沿用原 `document_id`，复用哈希校验通过的文件。

| 文件 | 内容 |
| --- | --- |
| `manifest.json` | 实际执行渠道、查询、状态、待补项和两份逐行记录 |
| `documents.jsonl` | 论文身份、题录、各来源摘要、文章入口、正文与附件各自的记录 |
| `files.jsonl` | 已验证的文件、实际格式、来源、文件 ID、所属论文、哈希、解析状态 |
| `files/` | 按文件 ID 保存的正文与附件 |

主动查 GWP 与获准的背景联网回退复用同一链路。选中的论文先按现有建模假设抽取流程生成 `export-*.json`，再执行：

```powershell
python -X utf8 .\lci-factor-skill\scripts\workflow.py factor-route --direct
python -X utf8 .\lci-factor-skill\scripts\workflow.py factor-route --local-result '.\final.json' --decision agreed
python -X utf8 .\lci-factor-skill\scripts\workflow.py literature-gwp --manifest '.\runs\<下载ID>\manifest.json' --export '.\runs\<抽取ID>\export-<id>.json' --output '.\gwp.json'
```

`literature-gwp` 可接收多份抽取回执，也可只传下载回执汇报当前缺口。交付保留原始数值字符串及单位、情景或功能单位和出处，并保留实际读取的文件版本。解析不明确的 LCIA 文本进入 `review_queue`，由宿主回看标注的页码或表号。用户询问具体产品、地域或工艺时，按实际适用范围选择结果。
