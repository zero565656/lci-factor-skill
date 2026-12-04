import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lci-factor-skill' / 'scripts'))

from extraction_workbook import write_workbook


@unittest.skipUnless(importlib.util.find_spec('openpyxl'), '需要 openpyxl')
class WorkbookTests(unittest.TestCase):
    def setUp(self):
        from openpyxl import load_workbook

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / '抽取结果.xlsx'
        self.load = load_workbook

    def test_workbook_matches_reference_columns_and_keeps_scenarios(self):
        write_workbook(
            self.path,
            flows=[
                {'flow_id': 'flow-1', 'title': '=2+2', 'flow_name': 'Electricity',
                 'direction': 'input', 'amount': 0, 'unit': 'kWh', 'raw_amount': '0.00',
                 'document_id': 'doc-1', 'pathway': 'production', 'scenario': 'baseline'},
                {'document_id': 'doc-1', 'amount': -0.1, 'raw_amount': '-0.10', 'scenario': 'alternative'},
                {'document_id': 'doc-1', 'raw_amount': '<0.02'},
                {'document_id': 'doc-2', 'raw_amount': '0.10–0.20'},
                {'document_id': 'doc-2', 'raw_amount': 'ND'},
            ],
            assumptions=[dict(document_id='doc-1', title='Study A', scenario=scenario, field=field,
                              value=value, status=status) for scenario, field, value, status in (
                ('baseline', 'functional_unit', '1 kg', 'verified'),
                ('alternative', 'functional_unit', '1 kg', 'verified'),
                ('baseline', 'impact_results', '0.84 kg CO2-eq/kg', 'verified'),
                ('alternative', 'impact_results', '3.93 kg CO2-eq/kg', 'verified'),
                ('alternative', 'geography', 'unsupported', 'unverified'),
            )],
        )
        with self.path.open('rb') as stream:
            book = self.load(stream)
        self.addCleanup(book.close)
        self.assertEqual(book.sheetnames, ['建模假设', 'LCI'])
        flows = book['LCI']
        self.assertEqual(tuple(cell.value for cell in flows[1]),
                         ('ID', 'Title', 'Flow name', 'Input/Output', 'Amount', 'Unit', 'Pathway', 'Activity'))
        self.assertEqual([(flows[f'E{index}'].value, flows[f'E{index}'].data_type)
                          for index in (2, 3)], [(0, 'n'), (-0.1, 'n')])
        self.assertEqual([flows[f'E{index}'].value for index in range(4, 7)], ['<0.02', '0.10–0.20', 'ND'])
        self.assertEqual(flows['B2'].data_type, 's')
        self.assertEqual(flows['B2'].value, '=2+2')
        self.assertEqual((flows['G2'].value, flows['G3'].value), ('production; baseline', 'alternative'))
        modeling = book['建模假设']
        self.assertEqual(tuple(cell.value for cell in modeling[1]),
                         ('ID', '文献名称', '系统边界', '功能单位', '参考产品', '地理范围',
                          '影响评价方法', '影响类别', '影响结果'))
        self.assertEqual(modeling.max_row, 2)
        self.assertEqual((modeling['A2'].value, flows['A2'].value, flows['A3'].value, flows['A5'].value),
                         ('ID1', 'ID1', 'ID1', 'ID2'))
        self.assertEqual(modeling['D2'].value, '1 kg')
        self.assertIsNone(modeling['F2'].value)
        self.assertEqual(modeling['I2'].value, 'baseline: 0.84 kg CO2-eq/kg; alternative: 3.93 kg CO2-eq/kg')
        self.assertTrue(all(sheet.freeze_panes is None and sheet.auto_filter.ref is None
                            and all(cell.style_id == 0 for cell in sheet[1]) for sheet in book))

    def test_oversize_text_preserves_existing_delivery(self):
        write_workbook(self.path, flows=[], assumptions=[])
        original = self.path.read_bytes()
        with self.assertRaisesRegex(ValueError, '32767'):
            write_workbook(self.path, flows=[{'document_id': 'doc-1', 'title': '中' * 32768}], assumptions=[])
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_failed_reopen_preserves_existing_delivery_and_removes_temp_file(self):
        write_workbook(self.path, flows=[], assumptions=[])
        original = self.path.read_bytes()
        with patch('openpyxl.load_workbook', side_effect=ValueError('invalid workbook')):
            with self.assertRaisesRegex(ValueError, 'invalid workbook'):
                write_workbook(self.path, flows=[], assumptions=[])
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_three_sheet_workbook_uses_clean_recommendation_columns(self):
        write_workbook(
            self.path,
            flows=[
                {'flow_id': 'flow-elec-1', 'document_id': 'doc-1', 'title': 'Study A',
                 'flow_name': 'Electricity', 'direction': 'input', 'amount': 12.5,
                 'raw_amount': '12.5', 'unit': 'kWh', 'pathway': 'Route A', 'activity': 'Electrolysis'},
            ],
            assumptions=[
                {'document_id': 'doc-1', 'title': 'Study A', 'field': 'geography',
                 'value': 'CH', 'status': 'verified'},
            ],
            recommendations=[
                {'document_id': 'doc-1', 'title': 'Study A',
                 'flow_name': 'Electricity',
                 'process_name': 'market for electricity, low voltage',
                 'reference_product': 'electricity, low voltage', 'region': 'CH',
                 'system_model': 'Cut-off', 'dataset_version': '3.9.1',
                 'score': 85, 'grade': '高',
                 'reason': '产品与地区一致', 'gwp100': 0.0, 'gwp500': 0.036,
                 'factor_unit': 'kg CO₂ eq/kWh'},
            ],
        )
        with self.path.open('rb') as stream:
            book = self.load(stream)
        self.addCleanup(book.close)
        self.assertEqual(book.sheetnames, ['建模假设', 'LCI', '背景推荐'])
        rec = book['背景推荐']
        self.assertEqual(tuple(cell.value for cell in rec[1]), (
            'Title', 'Flow name', 'Process name', 'Reference product', 'Region',
            'System model', 'Version', 'Score', 'Grade', 'Reason',
            'IPCC 2021 GWP100', 'IPCC 2021 GWP500', 'Factor unit',
        ))
        self.assertEqual(rec['A2'].value, 'Study A')
        self.assertEqual(rec['B2'].value, 'Electricity')
        self.assertEqual((rec['H2'].value, rec['H2'].data_type), (85, 'n'))
        self.assertEqual((rec['K2'].value, rec['K2'].data_type), (0, 'n'))
        self.assertEqual((rec['L2'].value, rec['L2'].data_type), (0.036, 'n'))
        self.assertEqual(rec['M2'].value, 'kg CO₂ eq/kWh')

if __name__ == '__main__':
    unittest.main()
