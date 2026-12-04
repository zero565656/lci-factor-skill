import importlib.util
from base64 import b64encode
from contextlib import closing
from http.client import IncompleteRead
import io
import json
from pathlib import Path
import sqlite3
import struct
import sys
import tempfile
from threading import Event
import unittest
from unittest.mock import patch
from urllib.error import HTTPError


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lci-factor-skill' / 'scripts'))
import background_vectors as vectors


class EmbeddingTests(unittest.TestCase):
    def test_load_v4_settings_with_fieldwise_environment_override(self):
        with tempfile.TemporaryDirectory() as temporary:
            local = Path(temporary) / '.env'
            local.write_text('JINA_API_KEY="file-key"\nJINA_BASE_URL=https://api.jina.ai/v1/\n'
                             'JINA_EMBEDDING_MODEL=jina-embeddings-v4\nJINA_EMBEDDING_DIMENSIONS=2048\n',
                             encoding='utf-8')
            with patch.dict(vectors.os.environ, {'JINA_API_KEY': 'env-key'}, clear=True):
                api_key, options = vectors.load_settings(local)
            self.assertEqual(api_key, 'env-key')
            self.assertEqual((options.model, options.dimensions, options.endpoint),
                             ('jina-embeddings-v4', 2048, 'https://api.jina.ai/v1/embeddings'))
            with patch.dict(vectors.os.environ, {'JINA_BASE_URL': 'https://elsewhere.example/v1'}, clear=True):
                with self.assertRaises(vectors.VectorUnavailable) as raised:
                    vectors.load_settings(local)
            self.assertEqual(raised.exception.reason, 'invalid_endpoint')

    def test_v4_uses_text_objects_and_requested_dimensions(self):
        options = vectors.EmbeddingOptions(model='jina-embeddings-v4', dimensions=2048)
        data = b64encode(struct.pack('<2048f', 1.0, *([0.0] * 2047))).decode('ascii')
        response = io.BytesIO(json.dumps({'model': 'jina-embeddings-v4', 'data': [
            {'index': 0, 'embedding': data},
        ]}).encode())
        with patch.object(vectors, 'urlopen', return_value=response) as request:
            result = vectors.embed(['steel'], 'test', 'retrieval.passage', options=options)
        self.assertEqual(len(result[0]), 2048)
        payload = json.loads(request.call_args.args[0].data)
        self.assertEqual(payload, {'input': [{'text': 'steel'}], 'model': 'jina-embeddings-v4',
                                   'task': 'retrieval.passage', 'dimensions': 2048, 'embedding_type': 'base64'})

    def test_v4_rejects_malformed_base64_and_supports_list_embeddings(self):
        options = vectors.EmbeddingOptions(model='jina-embeddings-v4', dimensions=2048)
        row = [1.0] + [0.0] * 2047
        for invalid in ('invalid!', b64encode(b'too short').decode('ascii')):
            with self.subTest(invalid=invalid):
                response = io.BytesIO(json.dumps({'data': [{'index': 0, 'embedding': invalid}]}).encode())
                with patch.object(vectors, 'urlopen', return_value=response):
                    with self.assertRaisesRegex(vectors.VectorUnavailable, 'invalid_response'):
                        vectors.embed(['steel'], 'test', 'retrieval.passage', options=options)
        response = io.BytesIO(json.dumps({'data': [{'index': 0, 'embedding': row}]}).encode())
        with patch.object(vectors, 'urlopen', return_value=response):
            self.assertEqual(vectors.embed(['steel'], 'test', 'retrieval.passage', options=options), [row])

    def embedding(self, index):
        return [float(i == index) for i in range(512)]

    def test_api_sends_only_names_and_task_and_respects_result_order(self):
        response = io.BytesIO(json.dumps({'data': [
            {'index': 1, 'embedding': self.embedding(1)},
            {'index': 0, 'embedding': self.embedding(0)},
        ]}).encode())
        with patch.object(vectors, 'urlopen', return_value=response) as request:
            result = vectors.embed(['steel', 'copper'], 'local-secret', 'retrieval.passage')
        self.assertEqual(result[0][0], 1.0)
        self.assertEqual(result[1][1], 1.0)
        sent = request.call_args.args[0]
        payload = json.loads(sent.data)
        self.assertEqual(payload['input'], ['steel', 'copper'])
        self.assertEqual(payload['task'], 'retrieval.passage')
        self.assertEqual(payload['model'], 'jina-embeddings-v5-text-small')
        self.assertEqual(payload['dimensions'], 512)
        self.assertNotIn('local-secret', sent.full_url)
        self.assertEqual(sent.unredirected_hdrs['Authorization'], 'Bearer local-secret')

    def test_quota_reports_only_safe_reason(self):
        failure = HTTPError('https://api.jina.ai/v1/embeddings', 429, 'local-secret', {}, io.BytesIO())
        with patch.object(vectors, 'urlopen', side_effect=failure):
            with self.assertRaises(vectors.VectorUnavailable) as error:
                vectors.embed(['steel'], 'local-secret', 'retrieval.query')
        self.assertEqual(error.exception.reason, 'quota')
        self.assertNotIn('local-secret', str(error.exception))

    def test_duplicate_response_indices_are_rejected(self):
        response = io.BytesIO(json.dumps({'data': [
            {'index': 0, 'embedding': self.embedding(0)},
            {'index': 0, 'embedding': self.embedding(1)},
        ]}).encode())
        with patch.object(vectors, 'urlopen', return_value=response):
            with self.assertRaises(vectors.VectorUnavailable) as error:
                vectors.embed(['steel', 'copper'], 'test', 'retrieval.passage')
        self.assertEqual(error.exception.reason, 'invalid_response')

    def test_transient_incomplete_response_is_retried(self):
        response = io.BytesIO(json.dumps({'data': [{'index': 0, 'embedding': self.embedding(0)}]}).encode())
        with (patch.object(vectors, 'urlopen', side_effect=[IncompleteRead(b'partial', 10), response]) as request,
              patch.object(vectors, 'sleep') as wait):
            rows = vectors.embed(['steel'], 'test', 'retrieval.passage')
        self.assertEqual(rows, [self.embedding(0)])
        self.assertEqual(request.call_count, 2)
        wait.assert_called_once_with(1)


@unittest.skipUnless(importlib.util.find_spec('numpy'), '需要 NumPy')
class IndexTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.database = self.root / 'background.sqlite'
        self.index = self.root / 'product_vectors.npz'
        with closing(sqlite3.connect(self.database)) as conn:
            conn.executescript('''
                CREATE TABLE metadata (key TEXT, value TEXT);
                INSERT INTO metadata VALUES ('dataset_fingerprint', 'sha-test');
                CREATE TABLE products (product_id TEXT, name TEXT, name_zh TEXT, aliases TEXT);
                INSERT INTO products VALUES ('p2', 'steel', '钢', '["galvanized steel"]');
                INSERT INTO products VALUES ('p1', 'copper', '铜', '["电解铜"]');
            ''')
            conn.commit()

    @staticmethod
    def unit(index):
        return [float(j == index) for j in range(512)]

    def test_v4_index_keeps_configuration_and_requires_same_model_for_lookup(self):
        options = vectors.EmbeddingOptions(model='jina-embeddings-v4', dimensions=2048)
        first = [1.0] + [0.0] * 2047
        second = [0.0, 1.0] + [0.0] * 2046
        with patch.object(vectors, 'embed', return_value=[first, second]) as passages:
            self.assertEqual(vectors.build_index(self.database, self.index, api_key='test',
                                                 allow_product_upload=True, options=options), 2)
        self.assertEqual(passages.call_args.kwargs, {'options': options})
        query = dict(dataset_fingerprint='sha-test', product_ids={'p1', 'p2'}, api_key='test', limit=1)
        with patch.object(vectors, 'embed', return_value=[second]) as queries:
            self.assertEqual(vectors.rank_products('钢', self.index, options=options, **query), ['p2'])
            with self.assertRaisesRegex(vectors.VectorUnavailable, 'index_mismatch'):
                vectors.rank_products('钢', self.index, **query)
        self.assertEqual(queries.call_count, 1)

    def test_build_and_ranking_bind_one_version_and_product_catalog(self):
        with patch.object(vectors, 'embed', return_value=[self.unit(0), self.unit(1)]) as passages:
            count = vectors.build_index(self.database, self.index, api_key='test', allow_product_upload=True)
        self.assertEqual(count, 2)
        self.assertEqual(passages.call_args.args, (['copper | 铜 | 电解铜', 'steel | 钢 | galvanized steel'],
                                                  'test', 'retrieval.passage'))
        with patch.object(vectors, 'embed', return_value=[self.unit(1)]) as queries:
            ranked = vectors.rank_products('  钢 ', self.index, dataset_fingerprint='sha-test',
                                            product_ids={'p1', 'p2'}, api_key='test', limit=2)
        self.assertEqual(ranked, ['p2', 'p1'])
        self.assertEqual(queries.call_args.args, (['钢'], 'test', 'retrieval.query'))
        with patch.object(vectors, 'embed') as queries:
            with self.assertRaises(vectors.VectorUnavailable) as error:
                vectors.rank_products('steel', self.index, dataset_fingerprint='other',
                                      product_ids={'p1', 'p2'}, api_key='test', limit=1)
        self.assertEqual(error.exception.reason, 'index_mismatch')
        queries.assert_not_called()

    def test_build_requires_explicit_product_upload_and_preserves_existing_file(self):
        self.index.write_bytes(b'previous index')
        with patch.object(vectors, 'embed') as request:
            with self.assertRaises(vectors.VectorUnavailable) as error:
                vectors.build_index(self.database, self.index, api_key='test', allow_product_upload=False)
        self.assertEqual(error.exception.reason, 'consent_required')
        self.assertEqual(self.index.read_bytes(), b'previous index')
        request.assert_not_called()

    def test_interrupted_build_reuses_completed_batches(self):
        self.index.write_bytes(b'previous index')
        with (patch.object(vectors, 'BATCH_SIZE', 1),
              patch.object(vectors, 'embed', side_effect=[[self.unit(0)], vectors.VectorUnavailable('network')])):
            with self.assertRaisesRegex(vectors.VectorUnavailable, 'network'):
                vectors.build_index(self.database, self.index, api_key='test', allow_product_upload=True)
        self.assertEqual(self.index.read_bytes(), b'previous index')
        cache = self.index.with_name(self.index.name + '.partial')
        self.assertEqual(len(list(cache.rglob('*.npy'))), 1)
        with patch.object(vectors, 'BATCH_SIZE', 1), patch.object(vectors, 'embed', return_value=[self.unit(1)]) as request:
            self.assertEqual(vectors.build_index(self.database, self.index, api_key='test', allow_product_upload=True), 2)
        request.assert_called_once_with(['steel | 钢 | galvanized steel'], 'test', 'retrieval.passage')
        self.assertFalse(cache.exists())
        with patch.object(vectors, 'embed', return_value=[self.unit(0)]):
            ranked = vectors.rank_products('copper', self.index, dataset_fingerprint='sha-test',
                                            product_ids={'p1', 'p2'}, api_key='test', limit=1)
        self.assertEqual(ranked, ['p1'])

    def test_parallel_batches_preserve_product_order(self):
        second_started = Event()

        def embed(batch, _key, _task):
            if batch[0].startswith('copper'):
                self.assertTrue(second_started.wait(2))
                return [self.unit(0)]
            second_started.set()
            return [self.unit(1)]

        with patch.object(vectors, 'BATCH_SIZE', 1), patch.object(vectors, 'embed', side_effect=embed):
            self.assertEqual(vectors.build_index(self.database, self.index, api_key='test',
                                                 allow_product_upload=True, workers=2), 2)
        with patch.object(vectors, 'embed', return_value=[self.unit(0)]):
            ranked = vectors.rank_products('copper', self.index, dataset_fingerprint='sha-test',
                                            product_ids={'p1', 'p2'}, api_key='test', limit=2)
        self.assertEqual(ranked, ['p1', 'p2'])

    def test_missing_setup_does_not_call_network(self):
        with patch.object(vectors, 'embed') as request:
            for key, reason in [(None, 'missing_key'), ('test', 'index_missing')]:
                with self.subTest(reason=reason), self.assertRaises(vectors.VectorUnavailable) as error:
                    vectors.rank_products('steel', self.index, dataset_fingerprint='sha-test',
                                          product_ids={'p1', 'p2'}, api_key=key, limit=1)
                self.assertEqual(error.exception.reason, reason)
        request.assert_not_called()

    def test_recommend_can_recall_a_product_only_from_a_matching_vector_index(self):
        from background import recommend
        from test_background import test_database

        connection = test_database()
        self.addCleanup(connection.close)
        connection.commit()
        snapshot = self.root / 'integration.sqlite'
        with closing(sqlite3.connect(snapshot)) as destination:
            connection.backup(destination)
        with patch.object(vectors, 'embed', return_value=[self.unit(0), self.unit(1), self.unit(2)]):
            vectors.build_index(snapshot, self.index, api_key='test', allow_product_upload=True)

        query = {'product': 'current from mains', 'region': 'CH', 'system_model': 'Cut-off',
                 'unit': 'kWh', 'year': 2022}
        keyword = recommend(connection, query, include_candidates=True, product_limit=1)
        self.assertEqual(keyword['recalled_products']['direct'], [])
        with patch.object(vectors, 'embed', return_value=[self.unit(1)]) as embedding:
            hybrid = recommend(connection, query, embedding_mode='jina', vector_path=self.index,
                               api_key='test', include_candidates=True, product_limit=1)
        self.assertEqual(hybrid['retrieval']['actual'], 'jina+keyword')
        self.assertEqual(hybrid['recalled_products']['direct'][0]['channels'], ['jina'])
        self.assertEqual(hybrid['recommendations'][0]['process_id'], 'a')
        self.assertEqual(hybrid['recommendations'][0]['factors']['gwp100'], 0)
        self.assertEqual(embedding.call_args.args, (['current from mains'], 'test', 'retrieval.query'))


if __name__ == '__main__':
    unittest.main()
