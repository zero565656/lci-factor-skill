import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lci-factor-skill' / 'scripts'))
import literature


def read_rows(path):
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]


def work(doi, urls=(), tags=()):
    return {
        'title': f'Lifecycle study {doi}', 'doi': doi, 'year': 2024,
        'metadata_source': 'openalex', 'metadata_status': 'found',
        'open_pdf_locations': [dict(url=url, version='publishedVersion') for url in urls],
        'relevance_tags': list(tags),
    }


class LiteratureRunTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name)

    def run_cli(self, *arguments):
        with contextlib.redirect_stdout(io.StringIO()):
            return literature.main(['--runs-dir', str(self.workspace / 'runs'), *arguments])

    def run_dir(self):
        return next((self.workspace / 'runs').iterdir())

    def fake_file(self, source, destination, **kwargs):
        path = destination.with_suffix('.pdf' if kwargs.get('expected_format') == 'pdf' else '.xlsx')
        path.write_bytes(b'accepted by file adapter')
        return {'path': str(path), 'format': path.suffix[1:], 'sha256': 'a' * 64,
                'identity_status': 'verified', 'identity_reason': None}

    def test_open_pdf_metadata_only_and_supplement_are_independent(self):
        records = [
            work('10.1234/open', ['https://journals.example/open.pdf']),
            work('10.1234/closed'),
            work('10.1234/si', tags=['possible_supplement']),
        ]
        query_log = [{'provider': 'openalex', 'query': 'recycled steel life cycle inventory',
                      'status': 'ok', 'count': 3}]
        with patch.object(literature, 'discover', return_value=(records, query_log)), \
                patch.object(literature, 'fetch_file', side_effect=self.fake_file):
            exit_code = self.run_cli(
                '--topic', 'recycled steel', '--supplement',
                '10.1234/si=https://data.example/si.xlsx?download=1',
            )
        self.assertEqual(exit_code, 0)
        docs = read_rows(self.run_dir() / 'documents.jsonl')
        files = read_rows(self.run_dir() / 'files.jsonl')
        manifest = json.loads((self.run_dir() / 'manifest.json').read_text(encoding='utf-8'))
        self.assertEqual([doc['main_status'] for doc in docs],
                         ['available_pdf', 'metadata_only', 'metadata_only'])
        self.assertEqual(docs[-1]['supplement_status'], 'available')
        self.assertEqual(manifest['status'], 'complete')
        self.assertEqual(manifest['discovery'], query_log)
        self.assertEqual([entry['relationship'] for entry in files], ['main', 'supplement'])
        self.assertEqual(files[-1]['document_id'], docs[-1]['document_id'])
        self.assertIn('download=1', files[-1]['source_url'])
        self.assertTrue((self.run_dir() / files[-1]['path']).is_file())

    def test_failed_pdf_is_not_registered_next_document_still_runs(self):
        records = [work('10.1234/bad', ['https://journals.example/bad.pdf']),
                   work('10.1234/good', ['https://journals.example/good.pdf'])]

        def fetch(url, destination, **kwargs):
            if url.endswith('bad.pdf'):
                raise literature.AcquisitionError('identity_mismatch', 'paper title differs')
            return self.fake_file(url, destination, **kwargs)

        with patch.object(literature, 'discover', return_value=(records, [])), \
                patch.object(literature, 'fetch_file', side_effect=fetch):
            self.assertEqual(self.run_cli('--query', 'test', '--expect-supplement', '10.1234/bad'), 0)
        docs = read_rows(self.run_dir() / 'documents.jsonl')
        self.assertEqual(docs[0]['main_status'], 'identity_mismatch')
        self.assertEqual(docs[0]['supplement_status'], 'missing')
        self.assertEqual(docs[1]['main_status'], 'available_pdf')
        self.assertEqual(len(read_rows(self.run_dir() / 'files.jsonl')), 1)

    def test_local_pdf_and_named_attachment_do_not_call_network(self):
        paper = self.workspace / 'paper.pdf'
        attachment = self.workspace / 'si.xlsx'
        paper.touch()
        attachment.touch()
        with patch.object(literature, 'discover') as discover, \
                patch.object(literature, 'fetch_file') as fetch, \
                patch.object(literature, 'register_file', side_effect=self.fake_file):
            self.assertEqual(self.run_cli('--pdf', str(paper), '--supplement', f'paper.pdf={attachment}'), 0)
        discover.assert_not_called()
        fetch.assert_not_called()
        files = read_rows(self.run_dir() / 'files.jsonl')
        self.assertEqual(len(files), 2)
        self.assertEqual(files[0]['document_id'], files[1]['document_id'])

    def test_local_or_malformed_urls_from_openalex_are_not_read_as_uploads(self):
        records = [work('10.1234/untrusted', ['C:/private.pdf'])]
        with patch.object(literature, 'discover', return_value=(records, [])), \
                patch.object(literature, 'register_file') as register:
            self.assertEqual(self.run_cli('--doi', '10.1234/untrusted'), 0)
        register.assert_not_called()

    def test_missing_local_body_is_reported_as_missing_file(self):
        with patch.object(literature, 'register_file', side_effect=literature.AcquisitionError(
                'not_found', 'local_file_not_found')):
            self.assertEqual(self.run_cli('--pdf', str(self.workspace / 'missing.pdf')), 0)
        doc = read_rows(self.run_dir() / 'documents.jsonl')[0]
        self.assertEqual(doc['main_status'], 'not_found')

    def test_elsevier_fallback_keeps_actual_format_and_omits_key(self):
        def fetch(source, destination, **kwargs):
            if kwargs.get('accept') == 'application/pdf':
                raise literature.AcquisitionError('invalid_file', 'no PDF response')
            self.assertEqual(kwargs.get('elsevier_key'), 'local-secret')
            path = destination.with_suffix('.xml')
            path.write_text('<article/>', encoding='utf-8')
            return {'path': str(path), 'format': 'xml', 'sha256': 'a' * 64,
                    'identity_status': 'verified', 'identity_reason': None}

        with patch.dict(literature.os.environ, {'ELSEVIER_API_KEY': 'local-secret'}), \
                patch.object(literature, 'discover', return_value=([work('10.1016/j.test')], [])), \
                patch.object(literature, 'fetch_file', side_effect=fetch):
            self.assertEqual(self.run_cli('--doi', '10.1016/j.test'), 0)
        docs = read_rows(self.run_dir() / 'documents.jsonl')
        self.assertEqual(docs[0]['main_status'], 'xml_only')
        for name in ['manifest.json', 'documents.jsonl', 'files.jsonl']:
            self.assertNotIn('local-secret', (self.run_dir() / name).read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
