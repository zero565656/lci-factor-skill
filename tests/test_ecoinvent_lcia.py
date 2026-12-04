import csv
import json
from pathlib import Path
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lci-factor-skill' / 'scripts'))

from ecoinvent_lcia import convert_workbook


ACTIVITY = '11111111-1111-4111-8111-111111111111'
PRODUCT = '22222222-2222-4222-8222-222222222222'


def worksheet(rows):
    sheet = ET.Element('worksheet')
    grid = ET.SubElement(sheet, 'sheetData')
    for index, row in enumerate(rows, start=1):
        node = ET.SubElement(grid, 'row', r=str(index))
        for column, value in row.items():
            cell = ET.SubElement(node, 'c', r=f'{column}{index}', t='inlineStr')
            ET.SubElement(ET.SubElement(cell, 'is'), 't').text = value
    return ET.tostring(sheet)


def source(path, *, version='3.9.1, December 2022', product=PRODUCT, duplicate=False):
    metadata = [
        {'A': 'Publisher', 'B': 'ecoinvent Association'},
        {'A': 'Database Version', 'B': version},
        {'A': 'System model', 'B': 'Allocation, cut-off by classification'},
    ]
    scores = [
        {'F': 'Method', 'G': 'IPCC 2021 no LT', 'NM': 'IPCC 2021', 'NO': 'IPCC 2021'},
        {'F': 'Category', 'G': 'climate change no LT', 'NM': 'climate change', 'NO': 'climate change'},
        {'F': 'Indicator', 'G': 'global warming potential (GWP100) no LT',
         'NM': 'global warming potential (GWP100)', 'NO': 'global warming potential (GWP500)'},
        {'A': 'Activity UUID_Product UUID', 'B': 'Activity Name', 'C': 'Geography',
         'D': 'Reference Product Name', 'E': 'Reference Product Unit', 'F': 'Reference Product Amount',
         'G': 'kg CO2-Eq', 'NM': 'kg CO2-Eq', 'NO': 'kg CO2-Eq'},
        {'A': f'{ACTIVITY}_{product}', 'B': 'demo activity', 'C': 'CH', 'D': 'demo product',
         'E': 'kg', 'F': '1', 'G': '12.0', 'NM': '0'},
    ]
    if duplicate:
        scores.append(scores[-1])
    with ZipFile(path, 'w') as archive:
        archive.writestr('xl/workbook.xml',
                         '<workbook xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                         '<sheets><sheet name="Read me " r:id="rId1"/>'
                         '<sheet name="LCIA" r:id="rId2"/></sheets></workbook>')
        archive.writestr('xl/_rels/workbook.xml.rels',
                         '<Relationships><Relationship Id="rId1" Target="worksheets/sheet1.xml"/>'
                         '<Relationship Id="rId2" Target="worksheets/sheet2.xml"/></Relationships>')
        archive.writestr('xl/worksheets/sheet1.xml', worksheet(metadata))
        archive.writestr('xl/worksheets/sheet2.xml', worksheet(scores))


class LciaImportTests(unittest.TestCase):
    def test_exact_columns_keep_zero_blank_and_native_identity(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            workbook = base / 'Misleading v3.9.xlsx'
            source(workbook)
            output = base / 'normalized'
            result = convert_workbook(workbook, output)
            self.assertEqual(result['process_count'], 1)
            process = json.loads((output / 'official_processes.jsonl').read_text(encoding='utf-8'))
            with (output / 'official_factors.csv').open(encoding='utf-8', newline='') as stream:
                factors = list(csv.DictReader(stream))
            self.assertEqual(process['native_process_id'], ACTIVITY)
            self.assertEqual(process['native_product_id'], PRODUCT)
            self.assertEqual(process['reference_unit'], 'kg')
            self.assertEqual(factors[0]['gwp100'], '0')
            self.assertEqual(factors[0]['gwp500'], '')
            self.assertEqual(factors[0]['source_row'], '5')

    def test_wrong_internal_release_is_rejected_even_if_filename_says_391(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            workbook = base / 'ecoinvent 3.9.1.xlsx'
            source(workbook, version='3.10, November 2023')
            output = base / 'normalized'
            with self.assertRaisesRegex(ValueError, '3[.]9[.]1'):
                convert_workbook(workbook, output)
            self.assertFalse(output.exists())

    def test_duplicated_native_identity_does_not_publish_partial_output(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            workbook = base / 'fixture.xlsx'
            source(workbook, duplicate=True)
            output = base / 'normalized'
            with self.assertRaisesRegex(ValueError, '重复'):
                convert_workbook(workbook, output)
            self.assertFalse(output.exists())


if __name__ == '__main__':
    unittest.main()
