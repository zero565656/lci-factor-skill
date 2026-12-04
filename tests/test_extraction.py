import contextlib
from decimal import Decimal
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lci-factor-skill' / 'scripts'))
from extraction import main, prepare_job
from extraction_evidence import collect_records


def anchor(line, role, *, file_id='one-pdf', **kwargs):
    return dict(source_file_id=file_id, page=1, start_line=line, end_line=line,
                role=role, **kwargs)


def row(name, raw_amount, **kwargs):
    return dict(flow_name=name, raw_amount=raw_amount, unit='kg', direction='input',
                scenario='Case A', review='confirmed', **kwargs)


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.job = {'mode': 'both', 'issues': [], 'documents': [
            {'document_id': 'one', 'title': 'Study one'}, {'document_id': 'two', 'title': 'Study two'},
        ], 'sources': [
            {'document_id': 'one', 'source_file_id': 'one-pdf', 'format': 'pdf', 'pages': [{
                'page': 1, 'page_label': '22', 'status': 'ok', 'text': '\n'.join([
                    'Table 2. Inputs to Case A and Case B', '| Flow | Case A | Case B |',
                    '| Steel | 0 | 91 |', '| Fuel | −2.4 | 5 |', '| Water | <0.01 | 6 |',
                    '| Fibre | ND | 7 |', '| Salt | | 8 |', '| Sand | 1–3 | 9 |',
                    'Amounts in kg per product. Case A is cradle-to-gate.',
                ]),
            }]},
            {'document_id': 'two', 'source_file_id': 'two-pdf', 'format': 'pdf', 'pages': [{
                'page': 1, 'status': 'ok', 'text': 'Secret second study; 91 kg steel',
            }]},
        ]}

    def flow(self, line, name, raw, **options):
        references = [anchor(line, 'row', column_index=2, table='Table 2'), anchor(2, 'header'),
                      anchor(1, 'direction'), anchor(9, 'footnote')]
        return row(name, raw, evidence=references, **options)

    def test_quantity_types_source_spans_dedup_and_footnote(self):
        flows = [self.flow(index, name, raw, basis='per product') for index, (name, raw) in enumerate(
            [('Steel', '0'), ('Fuel', '−2.4'), ('Water', '<0.01'), ('Fibre', 'ND'), ('Salt', ''),
             ('Sand', '1–3')], start=3)]
        draft = {'document_id': 'one', 'flows': [*flows, flows[0]]}
        records = collect_records(self.job, [draft])
        self.assertEqual([item['amount'] for item in records['flows']],
                         [Decimal(0), Decimal('-2.4'), None, None, None, None])
        self.assertEqual([item['quantity_type'] for item in records['flows']],
                         ['number', 'number', 'inequality', 'nd', 'blank', 'range'])
        self.assertEqual(len({item['flow_id'] for item in records['flows']}), 6)
        evidence = {record['evidence_id']: record for record in records['evidence'] if record.get('evidence_id')}
        anchor_record = evidence[records['flows'][0]['evidence_ids'][0]]
        self.assertEqual((anchor_record['page_label'], anchor_record['quote']), ('22', '| Steel | 0 | 91 |'))

    def test_correct_row_wrong_scenario_column_does_not_publish(self):
        records = collect_records(self.job, [{'document_id': 'one', 'flows': [self.flow(3, 'Steel', '91')]}])
        self.assertFalse(records['flows'])
        self.assertTrue(any(item['reason'] == 'quantity_not_at_source' for item in records['issues']))

    def test_combined_unit_cell_works_and_inequality_cannot_be_stripped(self):
        self.job['sources'][0]['pages'][0]['text'] += '\nSteel  2630 kg\nEnergy input <0.01 kg'
        inline = row('Steel', '2630', evidence=[anchor(10, 'row', column_index=2),
                                               anchor(1, 'direction')])
        wrong = row('Energy input', '0.01', evidence=[anchor(11, 'row'), anchor(1, 'direction')])
        records = collect_records(self.job, [{'document_id': 'one', 'flows': [inline, wrong]}])
        self.assertEqual([item['amount'] for item in records['flows']], [Decimal(2630)])
        self.assertTrue(any(item['reason'] == 'quantity_not_at_source' for item in records['issues']))

    def test_foreign_source_or_page_is_rejected(self):
        flow = self.flow(3, 'Steel', '0')
        flow['evidence'][0]['source_file_id'] = 'two-pdf'
        records = collect_records(self.job, [{'document_id': 'one', 'flows': [flow]}])
        self.assertFalse(records['flows'])
        self.assertTrue(any(item['reason'] == 'invalid_evidence' for item in records['issues']))

    def test_assumption_evidence_is_checked_per_case_and_field(self):
        evidence = [anchor(9, 'text'), anchor(1, 'scenario')]
        records = collect_records(self.job, [{'document_id': 'one', 'assumptions': [
            dict(field='system_boundary', scenario='Case A', value='cradle-to-gate',
                 review='confirmed', evidence=evidence),
            dict(field='geography', scenario='Case B', value='New Zealand',
                 review='confirmed', evidence=evidence),
        ]}])
        verified = [item for item in records['assumptions'] if item['status'] == 'verified']
        self.assertEqual([(item['field'], item['scenario']) for item in verified], [('system_boundary', 'Case A')])
        self.assertTrue(any(item['reason'] == 'assumption_value_not_at_source' for item in records['issues']))

    def test_reported_impact_value_and_separate_unit_are_both_verified(self):
        records = collect_records(self.job, [{'document_id': 'one', 'assumptions': [
            dict(field='impact_results', scenario='Case A', value='0', unit='kg',
                 review='confirmed', evidence=[anchor(3, 'row', column_index=2),
                                               anchor(2, 'header'), anchor(9, 'footnote')]),
            dict(field='impact_results', scenario='Case A', value='91', unit='km',
                 review='confirmed', evidence=[anchor(3, 'row'), anchor(1, 'scenario')]),
        ]}])
        values = [item['value'] for item in records['assumptions'] if item['status'] == 'verified']
        self.assertEqual(values, ['0 kg'])

    def test_group_header_material_name_works_without_using_parameter_label_as_flow(self):
        self.job['sources'][0]['pages'][0]['text'] += (
            '\nAssumption for exhausted olive pomace\nInput raw material  2.34  kg'
        )
        grouped = row(
            'exhausted olive pomace',
            '2.34',
            evidence=[
                anchor(11, 'row', column_index=2),
                anchor(10, 'header'),
                anchor(11, 'direction'),
                anchor(9, 'footnote'),
            ],
        )
        records = collect_records(self.job, [{'document_id': 'one', 'flows': [grouped]}])
        self.assertEqual([item['flow_name'] for item in records['flows']], ['exhausted olive pomace'])
        self.assertEqual([item['amount'] for item in records['flows']], [Decimal('2.34')])


class ExtractionJobTests(unittest.TestCase):
    def test_prepared_stage_one_files_feed_scoped_parser_and_workbook(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            pdf = root / 'paper.pdf'
            pdf.write_bytes(b'input snapshot')
            digest = hashlib.sha256(pdf.read_bytes()).hexdigest()
            doc = {'document_id': 'one', 'title': 'Study one', 'main_status': 'available_pdf',
                   'supplement_status': 'missing', 'supplement_reason': 'Paper cites an attachment'}
            source = {'document_id': 'one', 'source_file_id': 'one-pdf', 'format': 'pdf',
                      'relationship': 'main', 'path': 'paper.pdf', 'sha256': digest}
            manifest = root / 'manifest.json'
            manifest.write_text(json.dumps({'run_id': 'literature', 'stage': 'literature', 'outputs': {
                'documents': 'documents.jsonl', 'files': 'files.jsonl'}}), encoding='utf-8')
            (root / 'documents.jsonl').write_text(json.dumps(doc), encoding='utf-8')
            (root / 'files.jsonl').write_text(json.dumps(source), encoding='utf-8')
            parsed = {'backend': 'host', 'pages': [{'page': 1, 'status': 'ok', 'text': 'Inventory'}], 'issues': []}
            with patch('extraction.parse_pdf', return_value=parsed) as parse:
                job = prepare_job(manifest, root / 'runs', mode='lci')
            parse.assert_called_once()
            with contextlib.redirect_stdout(io.StringIO()) as output:
                main(['pages', '--job', str(job), '--document-id', 'one', '--page', '1'])
            self.assertIn('Inventory', output.getvalue())
            draft = root / 'draft.json'
            draft.write_text('{"document_id":"one","flows":[]}', encoding='utf-8')
            with contextlib.redirect_stdout(io.StringIO()), patch('extraction.write_workbook') as export:
                main(['export', '--job', str(job), '--draft', str(draft)])
            self.assertEqual(set(export.call_args.kwargs), {'flows', 'assumptions'})
            receipt = json.loads(next(job.parent.glob('export-*.json')).read_text(encoding='utf-8'))
            self.assertTrue(any(item['reason'] == 'supplement_missing'
                                for item in receipt['review']['issues']))


if __name__ == '__main__':
    unittest.main()
