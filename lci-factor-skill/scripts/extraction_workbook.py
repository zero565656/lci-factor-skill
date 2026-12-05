"""Publish extraction results with the research workbooks' data columns."""

from collections import defaultdict
from decimal import Decimal
from pathlib import Path
import re
import tempfile


FLOW_COLUMNS = (
    ('title', 'Title'), ('flow_name', 'Flow name'),
    ('direction', 'Input/Output'), ('amount', 'Amount'), ('unit', 'Unit'),
    ('pathway', 'Pathway'), ('activity', 'Activity'),
)
ASSUMPTION_COLUMNS = (
    ('title', '文献名称'), ('system_boundary', '系统边界'),
    ('functional_unit', '功能单位'), ('reference_product', '参考产品'), ('geography', '地理范围'),
    ('lcia_method', '影响评价方法'), ('impact_categories', '影响类别'), ('impact_results', '影响结果'),
)
RECOMMENDATION_COLUMNS = (
    ('title', 'Title'), ('flow_name', 'Flow name'), ('pathway', 'Pathway'),
    ('process_name', 'Process name'), ('region', 'Region'), ('dataset_version', 'Version'),
    ('score', 'Score'), ('grade', 'Grade'), ('reason', 'Reason'),
    ('gwp100', 'IPCC 2021 GWP100'), ('gwp500', 'IPCC 2021 GWP500'),
    ('factor_unit', 'Factor unit'),
)
NUMERIC_KEYS = frozenset({
    'amount', 'score', 'gwp100', 'gwp500',
})
CENTER_KEYS = frozenset({
    'direction', 'unit', 'region', 'dataset_version', 'grade', 'factor_unit',
})
COLUMN_WIDTH_LIMITS = {
    'title': (18, 34),
    'flow_name': (14, 28),
    'pathway': (14, 30),
    'activity': (14, 26),
    'process_name': (28, 48),
    'reason': (26, 48),
    'system_boundary': (16, 30),
    'functional_unit': (16, 30),
    'reference_product': (16, 28),
    'geography': (12, 24),
    'lcia_method': (16, 30),
    'impact_categories': (16, 32),
    'impact_results': (22, 44),
    'direction': (13, 15),
    'amount': (12, 16),
    'unit': (10, 18),
    'region': (10, 16),
    'dataset_version': (10, 12),
    'score': (9, 12),
    'grade': (9, 12),
    'gwp100': (18, 20),
    'gwp500': (18, 20),
    'factor_unit': (14, 22),
}
ILLEGAL_XML_TEXT = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]')


def _display_width(value) -> int:
    text = str(value or '')
    if not text:
        return 0
    return max(
        sum(2 if ord(ch) > 127 else 1 for ch in line)
        for line in text.splitlines()
    )


def _apply_sheet_style(sheet, columns, records) -> None:
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    header_fill = PatternFill(fill_type='solid', fgColor='1F4E78')
    header_font = Font(name='Microsoft YaHei', size=10.5, bold=True, color='FFFFFF')
    header_align = Alignment(horizontal='center', vertical='center', wrap_text=True)
    header_border = Border(
        left=Side(style='thin', color='2E6699'),
        right=Side(style='thin', color='2E6699'),
        top=Side(style='thin', color='163A59'),
        bottom=Side(style='medium', color='163A59'),
    )

    body_font = Font(name='Microsoft YaHei', size=10, color='1A202C')
    grade_fonts = {
        '高': Font(name='Microsoft YaHei', size=10, bold=True, color='1E6B3A'),
        '中': Font(name='Microsoft YaHei', size=10, bold=True, color='9A6700'),
        '低': Font(name='Microsoft YaHei', size=10, bold=True, color='A53F2B'),
    }
    zebra_fill = PatternFill(fill_type='solid', fgColor='F5F8FB')
    white_fill = PatternFill(fill_type='solid', fgColor='FFFFFF')
    cell_border = Border(
        left=Side(style='thin', color='D9E2EC'),
        right=Side(style='thin', color='D9E2EC'),
        top=Side(style='thin', color='D9E2EC'),
        bottom=Side(style='thin', color='D9E2EC'),
    )
    align_left = Alignment(horizontal='left', vertical='center', wrap_text=True)
    align_center = Alignment(horizontal='center', vertical='center', wrap_text=True)
    align_right = Alignment(horizontal='right', vertical='center', wrap_text=True)

    sheet.row_dimensions[1].height = 28
    widths = []
    for col_idx, (key, header) in enumerate(columns, start=1):
        cell = sheet.cell(1, col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = header_align
        cell.border = header_border

        lo, hi = COLUMN_WIDTH_LIMITS.get(key, (12, 32))
        max_w = max([_display_width(header) + 4] + [
            _display_width(record.get(key)) + 3 for record in records
        ])
        col_width = max(lo, min(hi, max_w))
        widths.append(col_width)
        sheet.column_dimensions[get_column_letter(col_idx)].width = col_width

    for row_idx, record in enumerate(records, start=2):
        row_fill = zebra_fill if row_idx % 2 == 1 else white_fill
        max_lines = 1
        for col_idx, (key, _) in enumerate(columns, start=1):
            cell = sheet.cell(row_idx, col_idx)
            cell.fill = row_fill
            cell.border = cell_border
            if key == 'grade' and record.get(key) in grade_fonts:
                cell.font = grade_fonts[record.get(key)]
            else:
                cell.font = body_font
            if key in NUMERIC_KEYS and isinstance(cell.value, (int, float, Decimal)):
                cell.alignment = align_right
            elif key in CENTER_KEYS:
                cell.alignment = align_center
            else:
                cell.alignment = align_left

            text = str(cell.value or '')
            if text:
                col_w = max(widths[col_idx - 1] - 2, 8)
                lines = sum(max(1, (sum(2 if ord(ch) > 127 else 1 for ch in part) + col_w - 1) // col_w)
                            for part in text.splitlines())
                max_lines = max(max_lines, lines)
        sheet.row_dimensions[row_idx].height = max(22, min(110, 16 * max_lines + 6))

    sheet.freeze_panes = 'A2'
    last_col = get_column_letter(len(columns))
    sheet.auto_filter.ref = f'A1:{last_col}{max(1, len(records) + 1)}'
    sheet.views.sheetView[0].showGridLines = True


def _modeling_rows(assumptions):
    documents = defaultdict(list)
    for record in assumptions:
        documents[record['document_id']].append(record)
    for records in documents.values():
        row = {'title': records[0].get('title')}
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
    clean_flows = []
    for row in flows:
        amount = row.get('amount')
        pathway = '; '.join(dict.fromkeys(value for value in (row.get('pathway'), row.get('scenario')) if value))
        clean_flows.append(dict(row, pathway=pathway,
                                amount=row.get('raw_amount') if amount is None else amount))
    tables = [('建模假设', ASSUMPTION_COLUMNS, list(_modeling_rows(visible_assumptions))),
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
            _apply_sheet_style(sheet, columns, records)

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
