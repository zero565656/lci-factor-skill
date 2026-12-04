import importlib.util
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lci-factor-skill' / 'scripts'))

from background import request_key
from background_store import SCHEMA, tokenize
from workflow import recommend_export_flows, select_flows


def _make_database(path: Path) -> str:
    fingerprint = 'a' * 64
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.executemany('INSERT INTO metadata VALUES (?,?)', [
        ('schema_version', '1'),
        ('dataset_version', '3.9.1'),
        ('dataset_name', 'ecoinvent'),
        ('dataset_fingerprint', fingerprint),
        ('factor_status', 'lcia_imported'),
    ])
    products = [
        ('p-elec', 'electricity, low voltage', '电力，低压', ['electricity', 'low voltage electricity']),
        ('p-steel', 'steel, low-alloyed', '低合金钢', ['steel']),
        ('p-iron', 'pig iron', '生铁', ['pig iron']),
    ]
    for pid, name, zh, aliases in products:
        conn.execute('INSERT INTO products VALUES (?,?,?,?)', (pid, name, zh, json.dumps(aliases, ensure_ascii=False)))
        conn.execute('INSERT INTO product_search VALUES (?,?)', (pid, tokenize(' '.join([name, zh, *aliases]))))

    processes = [
        ('prc-elec-ch', 'p-elec', 'np-1', 'nprod-1', 'market for electricity, low voltage', 'CH',
         'grid mix', None, 'Cut-off', '3.9.1', 'kWh', None, 'Swiss low voltage electricity market',
         '系统过程', 'Cut-off.xlsx#LCIA', '10', 'Cut-off.xlsx#LCIA', None, 1.0),
        ('prc-elec-rer', 'p-elec', 'np-2', 'nprod-1', 'market group for electricity, low voltage', 'RER',
         'europe grid', None, 'Cut-off', '3.9.1', 'kWh', None, 'European grid mix',
         '系统过程', 'Cut-off.xlsx#LCIA', '11', 'Cut-off.xlsx#LCIA', None, 1.0),
        ('prc-steel-cn', 'p-steel', 'np-3', 'nprod-2', 'steel production, converter, low-alloyed', 'CN',
         'converter', None, 'Cut-off', '3.9.1', 'kg', None, 'BOF steel',
         '系统过程', 'Cut-off.xlsx#LCIA', '20', 'Cut-off.xlsx#LCIA', None, 1.0),
        ('prc-iron-cn', 'p-iron', 'np-4', 'nprod-3', 'pig iron production', 'CN',
         'blast furnace', None, 'Cut-off', '3.9.1', 'kg', None, 'Blast furnace pig iron',
         '系统过程', 'Cut-off.xlsx#LCIA', '30', 'Cut-off.xlsx#LCIA', None, 1.0),
    ]
    conn.executemany(f"INSERT INTO processes VALUES ({','.join('?' for _ in range(19))})", processes)

    factors = [
        ('prc-elec-ch', 0.04, 0.036, 1.0, 'kWh', 'kg CO₂ eq', 'IPCC 2021 | climate change | global warming potential (GWP100)',
         'IPCC 2021 | climate change | global warming potential (GWP500)', 'Cut-off.xlsx#LCIA', '10'),
        ('prc-elec-rer', 0.35, 0.33, 1.0, 'kWh', 'kg CO₂ eq', 'IPCC 2021 | climate change | global warming potential (GWP100)',
         'IPCC 2021 | climate change | global warming potential (GWP500)', 'Cut-off.xlsx#LCIA', '11'),
        ('prc-steel-cn', 2.1, 1.9, 1.0, 'kg', 'kg CO₂ eq', 'IPCC 2021 | climate change | global warming potential (GWP100)',
         'IPCC 2021 | climate change | global warming potential (GWP500)', 'Cut-off.xlsx#LCIA', '20'),
        ('prc-iron-cn', 1.8, 1.7, 1.0, 'kg', 'kg CO₂ eq', 'IPCC 2021 | climate change | global warming potential (GWP100)',
         'IPCC 2021 | climate change | global warming potential (GWP500)', 'Cut-off.xlsx#LCIA', '30'),
    ]
    conn.executemany('INSERT INTO factors VALUES (?,?,?,?,?,?,?,?,?,?)', factors)
    conn.commit()
    conn.close()
    return fingerprint


def _sample_export() -> dict:
    return {
        'run_id': '20261204T120000Z-extract-demo',
        'stage': 'extraction',
        'rule_version': 'extraction-1',
        'status': 'complete',
        'workbook': 'lci-demo.xlsx',
        'flows': 6,
        'assumptions': 2,
        'evidence': 10,
        'issues': 0,
        'mode': 'both',
        'review': {
            'flows': [
                {'flow_id': 'flow-elec-a', 'document_id': 'doc-1', 'title': 'Demo LCA',
                 'flow_name': 'Electricity', 'direction': 'input', 'raw_amount': '120',
                 'quantity_type': 'number', 'unit': 'kWh/t', 'pathway': 'Route A',
                 'scenario': 'Case 1', 'activity': 'Electrolysis', 'basis': 'per 1 t product', 'status': 'verified'},
                {'flow_id': 'flow-elec-b', 'document_id': 'doc-1', 'title': 'Demo LCA',
                 'flow_name': 'Electricity', 'direction': 'input', 'raw_amount': '180',
                 'quantity_type': 'number', 'unit': 'kWh', 'pathway': 'Route B',
                 'scenario': 'Case 2', 'activity': 'Compression', 'basis': 'per 1 t product', 'status': 'verified'},
                {'flow_id': 'flow-novel', 'document_id': 'doc-1', 'title': 'Demo LCA',
                 'flow_name': 'Proprietary bio-catalyst XYZ', 'direction': 'input', 'raw_amount': '0.5',
                 'quantity_type': 'number', 'unit': 'kg', 'pathway': 'Route A',
                 'scenario': 'Case 1', 'activity': 'Synthesis', 'basis': 'per 1 t product', 'status': 'verified'},
                {'flow_id': 'flow-co2', 'document_id': 'doc-1', 'title': 'Demo LCA',
                 'flow_name': 'Carbon dioxide', 'direction': 'output', 'raw_amount': '2630',
                 'quantity_type': 'number', 'unit': 't/y', 'pathway': 'Route A',
                 'scenario': 'Case 1', 'activity': 'Stack', 'basis': '', 'status': 'verified'},
                {'flow_id': 'flow-air', 'document_id': 'doc-1', 'title': 'Demo LCA',
                 'flow_name': 'Ambient air', 'direction': 'input', 'raw_amount': '500',
                 'quantity_type': 'number', 'unit': 'kg', 'pathway': 'Route A',
                 'scenario': 'Case 1', 'activity': 'Blower', 'basis': '', 'status': 'verified'},
                {'flow_id': 'flow-unk', 'document_id': 'doc-1', 'title': 'Demo LCA',
                 'flow_name': 'Not mentioned', 'direction': 'input', 'raw_amount': '1',
                 'quantity_type': 'number', 'unit': 'kg', 'pathway': 'Route A',
                 'scenario': 'Case 1', 'activity': '', 'basis': '', 'status': 'verified'},
                {'flow_id': 'flow-param', 'document_id': 'doc-1', 'title': 'Demo LCA',
                 'flow_name': 'Input raw material (M ≤ 12%)', 'direction': 'input', 'raw_amount': '2.34',
                 'quantity_type': 'number', 'unit': 't', 'pathway': 'Route A',
                 'scenario': 'Case 1', 'activity': '', 'basis': '', 'status': 'verified'},
            ],
            'assumptions': [
                {'document_id': 'doc-1', 'title': 'Demo LCA', 'field': 'geography',
                 'value': 'CH', 'status': 'verified', 'scenario': ''},
                {'document_id': 'doc-1', 'title': 'Demo LCA', 'field': 'system_boundary',
                 'value': 'cradle-to-gate', 'status': 'verified', 'scenario': ''},
            ],
            'evidence': [],
            'issues': [],
        },
    }


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db_path = self.root / 'background.sqlite'
        self.fingerprint = _make_database(self.db_path)

    def test_select_flows_filters_technical_inputs_and_keeps_same_name_scenarios_separate(self):
        selection = select_flows(_sample_export(), auto_inputs=True)
        selected_ids = [item['flow_id'] for item in selection['selected']]
        self.assertEqual(selected_ids, ['flow-elec-a', 'flow-elec-b', 'flow-novel'])
        self.assertTrue(all(item['document_geography'] == 'CH' for item in selection['selected']))
        skipped_reasons = {item['flow_id']: item['reason'] for item in selection['skipped']}
        self.assertEqual(skipped_reasons, {
            'flow-co2': 'non_input_flow',
            'flow-air': 'elementary_or_emission_flow',
            'flow-unk': 'ambiguous_flow_name',
            'flow-param': 'ambiguous_flow_name',
        })

    def test_select_flows_by_name_preserves_distinct_flow_ids(self):
        selection = select_flows(_sample_export(), flow_names=('Electricity',))
        self.assertEqual([item['flow_id'] for item in selection['selected']], ['flow-elec-a', 'flow-elec-b'])
        with self.assertRaisesRegex(ValueError, 'flow_id'):
            select_flows(_sample_export(), flow_ids=('flow-missing',))

    def test_recommend_flows_tracks_low_score_prompts_and_user_decisions(self):
        plan_path = self.root / 'plan.json'
        plan_path.write_text(json.dumps({
            'flows': {
                'flow-novel': {'upstream_reason': '无明确单一上游原料可代理'},
            },
        }, ensure_ascii=False), encoding='utf-8')

        result = recommend_export_flows(
            _sample_export(),
            database_path=self.db_path,
            auto_inputs=True,
            plan_path=plan_path,
            use_local_settings=False,
        )
        self.assertEqual(result['selected_count'], 3)
        by_id = {item['flow_id']: item['result'] for item in result['flows']}
        # Compound unit kWh/t on flow-elec-a must NOT filter out kWh processes.
        self.assertEqual(by_id['flow-elec-a']['recommendations'][0]['process_id'], 'prc-elec-ch')
        self.assertEqual(by_id['flow-elec-a']['recommendations'][0]['score'], 85)
        self.assertFalse(by_id['flow-elec-a']['web_search']['should_prompt'])
        # flow-elec-b is kept separate with its own flow_id.
        self.assertEqual(by_id['flow-elec-b']['query']['flow_id'], 'flow-elec-b')
        self.assertEqual(by_id['flow-elec-b']['recommendations'][0]['process_id'], 'prc-elec-ch')
        # Zero-candidate flow after unresolved upstream triggers web search prompt.
        self.assertTrue(by_id['flow-novel']['web_search']['should_prompt'])
        self.assertEqual([item['flow_id'] for item in result['low_score_flows']], ['flow-novel'])
        self.assertEqual(result['status'], 'partial')

        # Once user skips web search, pending prompt clears and local state is preserved.
        plan_path.write_text(json.dumps({
            'flows': {
                'flow-novel': {
                    'upstream_reason': '无明确单一上游原料可代理',
                    'web_search_decision': 'skipped',
                    'web_search_notes': '暂留待后续补充',
                },
            },
        }, ensure_ascii=False), encoding='utf-8')
        skipped_result = recommend_export_flows(
            _sample_export(),
            database_path=self.db_path,
            auto_inputs=True,
            plan_path=plan_path,
            use_local_settings=False,
        )
        self.assertEqual(skipped_result['low_score_flows'], [])

    @unittest.skipUnless(importlib.util.find_spec('openpyxl'), '需要 openpyxl')
    def test_recommend_flows_exports_clean_three_sheet_workbook_without_chat_prompts(self):
        from openpyxl import load_workbook

        workbook_path = self.root / 'full-pipeline.xlsx'
        plan_path = self.root / 'plan.json'
        plan_path.write_text(json.dumps({
            'flows': {
                'flow-novel': {
                    'upstream_reason': '无明确上游原料',
                },
            },
        }, ensure_ascii=False), encoding='utf-8')

        result = recommend_export_flows(
            _sample_export(),
            database_path=self.db_path,
            auto_inputs=True,
            plan_path=plan_path,
            workbook_path=workbook_path,
            use_local_settings=False,
        )
        self.assertEqual(Path(result['workbook']), workbook_path.resolve())
        # Low-score prompt stays in JSON for the agent's chat reply, never inside Excel cells.
        self.assertEqual([item['flow_id'] for item in result['low_score_flows']], ['flow-novel'])
        with workbook_path.open('rb') as stream:
            book = load_workbook(stream)
        self.addCleanup(book.close)
        self.assertEqual(book.sheetnames, ['建模假设', 'LCI', '背景推荐'])
        lci = book['LCI']
        self.assertEqual(lci['E2'].value, 120)
        self.assertEqual(lci['E2'].data_type, 'n')
        rec = book['背景推荐']
        self.assertEqual(tuple(cell.value for cell in rec[1]), (
            'Title', 'Flow name', 'Process name', 'Reference product', 'Region',
            'System model', 'Version', 'Score', 'Grade', 'Reason',
            'IPCC 2021 GWP100', 'IPCC 2021 GWP500', 'Factor unit',
        ))
        flow_names_in_sheet = [rec.cell(row, 2).value for row in range(2, rec.max_row + 1)]
        self.assertTrue(all(name == 'Electricity' for name in flow_names_in_sheet))
        self.assertNotIn('Proprietary bio-catalyst XYZ', flow_names_in_sheet)
        self.assertEqual(rec['H2'].value, 85)
        self.assertEqual(rec['K2'].value, 0.04)
        self.assertEqual(rec['L2'].value, 0.036)
        self.assertEqual(rec['M2'].value, 'kg CO₂ eq/kWh')


if __name__ == '__main__':
    unittest.main()
