"""Publish extraction results with the research workbooks' data columns."""

from collections import defaultdict
from decimal import Decimal
from pathlib import Path
import re
import tempfile


FLOW_COLUMNS = (
    ('id', 'ID'), ('title', 'Title'), ('flow_name', 'Flow name'),
    ('direction', 'Input/Output'), ('amount', 'Amount'), ('unit', 'Unit'),
    ('pathway', 'Pathway'), ('activity', 'Activity'),
)
ASSUMPTION_COLUMNS = (
    ('id', 'ID'), ('title', '文献名称'), ('system_boundary', '系统边界'),
    ('functional_unit', '功能单位'), ('reference_product', '参考产品'), ('geography', '地理范围'),
    ('lcia_method', '影响评价方法'), ('impact_categories', '影响类别'), ('impact_results', '影响结果'),
)
RECOMMENDATION_COLUMNS = (
    ('title', 'Title'), ('flow_name', 'Flow name'),
    ('process_name', 'Process name'), ('reference_product', 'Reference product'),
    ('region', 'Region'), ('system_model', 'System model'), ('dataset_version', 'Version'),
    ('score', 'Score'), ('grade', 'Grade'), ('reason', 'Reason'),
    ('gwp100', 'IPCC 2021 GWP100'), ('gwp500', 'IPCC 2021 GWP500'),
    ('factor_unit', 'Factor unit'),
)
NUMERIC_KEYS = frozenset({
    'amount', 'score', 'gwp100', 'gwp500',
})
ILLEGAL_XML_TEXT = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]')


def _modeling_rows(assumptions, labels):
    documents = defaultdict(list)
    for record in assumptions:
        documents[record['document_id']].append(record)
    for document_id, records in documents.items():
        row = {'id': labels[document_id], 'title': records[0].get('title')}
        scenarios = {record['scenario'] for record in records if record.get('scenario')}
        fields = defaultdict(dict)
        for record in records:
            scopes = fields[record['field']].setdefault(record['value'], {})
            scopes[record.get('scenario') or ''] = None
        for field, values in fields.items():
            entries = []
            for value, scopes in values.items():
                if '' in scopes or (len(scopes) > 1 and set(scopes) == scenarios and field != 'impact_results'):
                    entries.append(value)
                else:
                    entries.append(f"{', '.join(scopes)}: {value}")
            row[field] = '; '.join(entries)
        yield row


def _set_value(cell, key, value):
    if value is None or value == '':
        return
    if key in NUMERIC_KEYS and isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        number = Decimal(str(value))
        if not number.is_finite() or (number and not -307 <= number.adjusted() <= 307):
            raise ValueError(f'{cell.parent.title}!{cell.coordinate} 数值超出 Excel 可用范围')
        cell.value = value
        return
    text = ILLEGAL_XML_TEXT.sub(lambda match: f'\\u{ord(match[0]):04x}', str(value))
    if len(text.encode('utf-16-le')) // 2 > 32767:
        raise ValueError(f'{cell.parent.title}!{cell.coordinate} 文本超过 Excel 的 32767 字符限制')
    cell.value = text
    # Source data can start with '=' or contain an Excel error marker.
    cell.data_type = 's'


def _reopen_and_check(path, tables):
    from openpyxl import load_workbook

    with path.open('rb') as source:
        checked = load_workbook(source, read_only=True)
        try:
            if checked.sheetnames != [name for name, _, _ in tables]:
                raise ValueError('Excel 工作表与导出约定不一致')
            for name, columns, records in tables:
                rows = checked[name].iter_rows()
                if tuple(cell.value for cell in next(rows)) != tuple(header for _, header in columns):
                    raise ValueError(f'{name} 工作表的字段与导出约定不一致')
                count = 0
                for row in rows:
                    count += 1
                    if any(cell.data_type in ('f', 'e') for cell in row):
                        raise ValueError(f'{name} 工作表含有公式或错误单元格')
                if count != len(records):
                    raise ValueError(f'{name} 工作表的记录数与导出输入不一致')
        finally:
            checked.close()


def write_workbook(path: Path, *, flows: list[dict], assumptions: list[dict],
                   recommendations: list[dict] | None = None) -> None:
    """Write and verify a new workbook before replacing the published file."""
    try:
        from openpyxl import Workbook
    except ImportError as error:
        raise RuntimeError('Excel 导出需要 openpyxl，请在当前 Python 环境安装该依赖。') from error

    visible_assumptions = [row for row in assumptions if row['status'] == 'verified']
    doc_rows = [*flows, *visible_assumptions, *(recommendations or ())]
    document_ids = dict.fromkeys(row['document_id'] for row in doc_rows if row.get('document_id'))
    labels = {document_id: f'ID{index}' for index, document_id in enumerate(document_ids, start=1)}
    clean_flows = []
    for row in flows:
        amount = row.get('amount')
        pathway = '; '.join(dict.fromkeys(value for value in (row.get('pathway'), row.get('scenario')) if value))
        clean_flows.append(dict(row, id=labels[row['document_id']], pathway=pathway,
                                amount=row.get('raw_amount') if amount is None else amount))
    tables = [('建模假设', ASSUMPTION_COLUMNS, list(_modeling_rows(visible_assumptions, labels))),
              ('LCI', FLOW_COLUMNS, clean_flows)]
    if recommendations is not None:
        tables.append(('背景推荐', RECOMMENDATION_COLUMNS, [dict(row) for row in recommendations]))
    tables = tuple(tables)
    book = Workbook()
    book.remove(book.active)
    temporary = None
    try:
        for name, columns, records in tables:
            sheet = book.create_sheet(name)
            sheet.append([header for _, header in columns])
            for index, record in enumerate(records, start=2):
                for column_index, (key, _) in enumerate(columns, start=1):
                    cell = sheet.cell(index, column_index)
                    _set_value(cell, key, record.get(key))

        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f'.{path.stem}-',
                                         suffix='.xlsx', delete=False) as staging:
            temporary = Path(staging.name)
        book.save(temporary)
        _reopen_and_check(temporary, tables)
        temporary.replace(path)
    finally:
        book.close()
        if temporary is not None:
            temporary.unlink(missing_ok=True)
