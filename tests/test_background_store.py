import csv
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lci-factor-skill' / 'scripts'))
from background_store import build_database, open_database, tokenize


NATIVE_PROCESS = '930d5eee-461f-477c-88af-8e22f7df252f'
NATIVE_PRODUCT = '78b212d7-3ba2-4e0d-9a85-30d4dd3ef09c'
SOURCE_URL = f'https://v391.ecoquery.ecoinvent.org/Details/LCI/{NATIVE_PROCESS}/{NATIVE_PRODUCT}'


class BackgroundStoreTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.processes = self.root / 'processes.jsonl'
        self.db = self.root / 'background.sqlite'

    def _jsonl(self, rows):
        self.processes.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf8')

    def _write_csv(self, name, rows):
        path = self.root / name
        with path.open('w', encoding='utf-8', newline='') as output:
            writer = csv.DictWriter(output, fieldnames=rows[0].keys())
            writer.writeheader()
            writer.writerows(rows)
        return path

    def _factor(self, **changes):
        return dict(dict(native_process_id=NATIVE_PROCESS, native_product_id=NATIVE_PRODUCT,
                         version='3.9.1', system_model='Cut-off', gwp100='0', gwp500='',
                         reference_quantity='1', reference_unit='kg', numerator_unit='kg CO₂ eq',
                         gwp100_name='IPCC 2021 | climate change | global warming potential (GWP100)',
                         gwp500_name='IPCC 2021 | climate change | global warming potential (GWP500)',
                         source='synthetic cumulative LCIA', source_row='Sheet1!2'), **changes)

    def _process(self, **changes):
        return dict(dict(process_name='market for copper', product_name='copper', region='CH',
                         version='3.9.1', system_model='Cut-off', source_url=SOURCE_URL,
                         native_process_id=NATIVE_PROCESS, native_product_id=NATIVE_PRODUCT,
                         reference_unit='kg'), **changes)

    def test_legacy_filters_unknown_provenance_and_indexes_aliases(self):
        label = 'market for copper | copper | Cutoff, S'
        legacy = dict(process_name=label, product_name='copper', description=f'Reference: {SOURCE_URL}',
                      geography='GLO', time='1900-01-20 - 1900-01-20', synonyms='铜市场 | 阴极铜')
        self._jsonl([{label: legacy}, {'external record': {'product_name':'copper'}},
                     {label: dict(legacy, description='Source unavailable')}])
        aliases = self.root / 'aliases.json'
        aliases.write_text(json.dumps({'cu cathode': 'copper'}), encoding='utf-8')
        build_database(self.db, process_path=self.processes, aliases_path=aliases)
        with closing(open_database(self.db)) as connection:
            rows = connection.execute('SELECT * FROM processes').fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['source_url'], SOURCE_URL)
            self.assertEqual(rows[0]['system_model'], 'Cut-off')
            self.assertIsNone(rows[0]['year'])
            self.assertIsNone(rows[0]['native_process_id'])
            self.assertIsNone(rows[0]['native_product_id'])
            self.assertEqual(connection.execute('SELECT count(*) FROM factors').fetchone()[0], 0)
            for value in ('cu cathode', '阴极铜'):
                found = connection.execute('SELECT product_id FROM product_search WHERE terms MATCH ?',
                                           ('"' + tokenize(value) + '"',)).fetchall()
                self.assertEqual(len(found), 1)
            with self.assertRaises(sqlite3.OperationalError):
                connection.execute('DELETE FROM products')

    def test_join_uses_full_identity_and_retains_zero_and_missing(self):
        competitor = 'cc10571a-a9bc-4a95-bf71-c38a37dfa0c7'
        self._jsonl([self._process(), self._process(region='DE', native_process_id=competitor),
                     self._process(system_model='APOS', reference_quantity=-1)])
        factors = self._write_csv('lcia.csv', [self._factor(), self._factor(system_model='APOS', gwp100='2.8',
                                                                          gwp500='4', reference_quantity='-1')])
        build_database(self.db, process_path=self.processes, factors_path=factors)
        with closing(open_database(self.db)) as connection:
            actual = connection.execute('''SELECT p.region,p.system_model,f.gwp100,f.gwp500,p.reference_unit,f.reference_quantity
                                           FROM processes p LEFT JOIN factors f USING(process_id)
                                           ORDER BY p.region,p.system_model''').fetchall()
            self.assertEqual([tuple(row) for row in actual],
                             [('CH', 'APOS', 2.8, 4.0, 'kg', -1.0), ('CH', 'Cut-off', 0.0, None, 'kg', 1.0),
                              ('DE', 'Cut-off', None, None, 'kg', None)])

    def test_process_crosswalk_attaches_only_explicit_native_pair(self):
        label = 'market for copper | copper | Cutoff, S'
        self._jsonl([{label: {'product_name':'copper', 'description':SOURCE_URL}}])
        build_database(self.db, process_path=self.processes)
        with closing(open_database(self.db)) as connection:
            process_id = connection.execute('SELECT process_id FROM processes').fetchone()[0]
        crosswalk = self._write_csv('process-map.csv', [dict(process_id=process_id, native_process_id=NATIVE_PROCESS,
                                    native_product_id=NATIVE_PRODUCT, version='3.9.1', system_model='Cut-off',
                                    reference_unit='kg', source='licensed crosswalk')])
        factors = self._write_csv('lcia.csv', [self._factor()])
        build_database(self.db, process_path=self.processes, process_map_path=crosswalk, factors_path=factors)
        with closing(open_database(self.db)) as connection:
            self.assertEqual(tuple(connection.execute('SELECT p.process_id,p.native_product_id,f.gwp100 FROM processes p '
                                                       'JOIN factors f USING(process_id)').fetchone()),
                             (process_id, NATIVE_PRODUCT, 0.0))

    def test_wrong_version_and_ambiguous_native_match_preserve_previous_database(self):
        self._jsonl([self._process()])
        build_database(self.db, process_path=self.processes)
        original = self.db.read_bytes()
        wrong = self._write_csv('wrong.csv', [self._factor(version='3.10')])
        with self.assertRaisesRegex(ValueError, '3.9.1'):
            build_database(self.db, process_path=self.processes, factors_path=wrong)
        self.assertEqual(self.db.read_bytes(), original)
        self._jsonl([self._process(), self._process(region='DE')])
        with self.assertRaisesRegex(ValueError, 'ambiguous'):
            build_database(self.db, process_path=self.processes)
        self.assertEqual(self.db.read_bytes(), original)


if __name__ == '__main__':
    unittest.main()
