import json
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lci-factor-skill' / 'scripts'))
from background import recommend, request_key


def test_database():
    database = sqlite3.connect(':memory:')
    database.row_factory = sqlite3.Row
    database.executescript('''
        CREATE TABLE metadata(key, value);
        INSERT INTO metadata VALUES ('dataset_version','3.9.1'), ('dataset_fingerprint','mock-fingerprint');
        CREATE TABLE products(product_id, name, name_zh, aliases);
        CREATE VIRTUAL TABLE product_search USING fts5(product_id UNINDEXED, terms);
        CREATE TABLE processes(process_id, product_id, native_process_id, native_product_id, name, region,
             technology, year, system_model, version, reference_unit, source_url, description, process_type);
        CREATE TABLE factors(process_id, gwp100, gwp500, reference_quantity, reference_unit,
             numerator_unit, gwp100_name, gwp500_name, source, source_row);
    ''')
    for product_id, name, name_zh in (('p-power', 'electricity, low voltage', '低压电力'),
                                       ('p-steel', 'steel', '钢材'), ('p-ore', 'iron ore', '铁矿石')):
        database.execute('INSERT INTO products VALUES (?,?,?,?)',
                         (product_id, name, name_zh, json.dumps([name_zh])))
        database.execute('INSERT INTO product_search VALUES (?,?)', (product_id, name + ' ' + name_zh))
    for process_id, product_id, name, region, year, model, unit, technology in (
        ('a', 'p-power', 'market for electricity, low voltage', 'CH', 2021, 'Cut-off', 'kWh', 'grid mix'),
        ('b', 'p-power', 'market for electricity, low voltage', 'DE', 2018, 'Cut-off', 'kWh', 'grid mix'),
        ('c', 'p-power', 'market for electricity, low voltage', 'CH', None, 'APOS', 'kWh', 'grid mix'),
        ('d', 'p-steel', 'steel production', 'CN', 2010, 'Cut-off', 'kg', 'blast furnace'),
        ('e', 'p-ore', 'iron ore mine operation', 'CN', 2021, 'Cut-off', 'kg', 'open pit'),
    ):
        database.execute('INSERT INTO processes VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                         (process_id, product_id, f'native-{process_id}', product_id, name, region,
                          technology, year, model, '3.9.1', unit, 'https://source.example/doc', '', None))
    for process_id, gwp100, gwp500 in (('a', 0.0, 2.5), ('b', 4.0, None)):
        database.execute('INSERT INTO factors VALUES (?,?,?,?,?,?,?,?,?,?)',
                         (process_id, gwp100, gwp500, 1, 'kWh', 'kg CO₂ eq',
                          'GWP100', 'GWP500', 'demo/cumulative-lcia.csv', '7'))
    return database


class BackgroundTests(unittest.TestCase):
    def setUp(self):
        self.database = test_database()
        self.addCleanup(self.database.close)

    def test_keyword_sorts_same_name_geographies_and_keeps_zero_and_missing(self):
        result = recommend(self.database, dict(product='低压电力', region='瑞士', system_model='Cut-off',
                                                year=2022, unit='kWh'))
        self.assertEqual(result['retrieval']['actual'], 'keyword')
        by_id = {row['process_id']: row for row in result['recommendations']}
        self.assertEqual(list(by_id), ['a', 'b'])
        self.assertEqual(by_id['a']['factors']['gwp100'], 0)
        self.assertEqual(by_id['a']['factors']['gwp500'], 2.5)
        self.assertIsNone(by_id['b']['factors']['gwp500'])
        self.assertTrue(by_id['b']['factors']['missing']['gwp500'])

    def test_precise_model_filter_preserves_unknown_year_and_no_factor_link(self):
        result = recommend(self.database, dict(product='electricity, low voltage', system_model='APOS',
                                                region='CH', year=2020))
        row, = result['recommendations']
        self.assertEqual(row['process_id'], 'c')
        self.assertIsNone(row['year'])
        self.assertEqual(row['scores']['time'], 0)
        self.assertIsNone(row['factors']['gwp100'])

    def test_factor_unit_filters_even_if_process_unit_is_missing(self):
        self.database.execute("UPDATE processes SET reference_unit=NULL WHERE process_id='a'")
        result = recommend(self.database, dict(product='低压电力', region='CH', unit='kg'))
        self.assertNotIn('a', [row['process_id'] for row in result['recommendations']])

    def test_reordered_chinese_alias_and_explicit_market_scope(self):
        self.database.execute("UPDATE products SET name_zh='电力，低压', aliases='[]' WHERE product_id='p-power'")
        self.database.execute("INSERT INTO processes SELECT 'g', product_id, 'native-g', native_product_id, "
                              "'heat and power co-generation', region, technology, year, system_model, version, "
                              "reference_unit, source_url, description, process_type FROM processes WHERE process_id='a'")
        result = recommend(self.database, dict(product='低压电力', region='CH', scope='market'))
        self.assertEqual(result['recommendations'][0]['product']['matched_alias'], '电力，低压')
        self.assertNotIn('g', [row['process_id'] for row in result['recommendations']])

    def test_exact_product_does_not_admit_keyword_only_alternatives(self):
        self.database.execute("INSERT INTO product_search VALUES ('p-power', 'steel')")
        result = recommend(self.database, dict(product='steel', region='CH'), include_candidates=True)
        self.assertEqual([row['process_id'] for row in result['candidates']['direct']], ['d'])

    def test_one_upstream_round_keeps_original_target_and_threshold(self):
        query = dict(product='steel', technology='electric arc furnace', region='CN', year=2021)
        direct_result = recommend(self.database, query)
        self.assertEqual(direct_result['upstream']['status'], 'needed')
        assessment = {'request_sha256': request_key(query), 'dataset_fingerprint': 'mock-fingerprint', 'direct': [
            dict(process_id='d', technology=25, geography=30, time=9, reason='different technology'),
        ], 'upstream': [
            dict(process_id='e', technology=20, geography=30, time=10, reason='different reference product'),
        ]}
        result = recommend(self.database, query, assessment=assessment, upstream_product='iron ore',
                           upstream_reason='Proxy for iron-bearing feedstock.', include_candidates=True)
        self.assertEqual(result['query']['product'], 'steel')
        self.assertEqual(result['upstream']['status'], 'attempted')
        self.assertEqual([row['match_type'] for row in result['recommendations']], ['direct', 'upstream_proxy'])
        self.assertEqual(result['recommendations'][1]['scores']['technology'], 20)
        self.assertTrue(result['recommendations'][1]['proxy_difference'])
        assessment['direct'][0]['time'] = 10
        with self.assertRaisesRegex(ValueError, '65'):
            recommend(self.database, query, assessment=assessment, upstream_product='iron ore',
                      upstream_reason='Proxy for iron-bearing feedstock.')

    def test_assessment_rejects_wrong_candidate_score_and_injected_factor(self):
        query = dict(product='低压电力', system_model='Cut-off', region='CH')
        row = dict(process_id='c', technology=60, geography=30, time=10, reason='outside model')
        assessment = {'request_sha256': request_key(query), 'dataset_fingerprint': 'mock-fingerprint', 'direct': [row]}
        with self.assertRaisesRegex(ValueError, 'process_id'):
            recommend(self.database, query, assessment=assessment)
        row.update(process_id='a', technology=61)
        with self.assertRaisesRegex(ValueError, 'technology'):
            recommend(self.database, query, assessment=assessment)
        row.update(technology=60, gwp100=91)
        with self.assertRaisesRegex(ValueError, '字段'):
            recommend(self.database, query, assessment=assessment)

    def test_failed_vectors_report_keyword_fallback_and_foreign_index_ids_are_ignored(self):
        from background_vectors import VectorUnavailable

        query = dict(product='低压电力', region='CH')
        with patch('background.rank_products', side_effect=VectorUnavailable('quota')):
            result = recommend(self.database, query, embedding_mode='jina', vector_path=Path('v.npz'))
        self.assertEqual(result['retrieval']['actual'], 'keyword')
        self.assertEqual(result['retrieval']['reason'], 'quota')
        self.assertTrue(result['recommendations'])

    def test_displays_at_most_three_candidates_at_or_above_40(self):
        query = dict(product='低压电力')
        assessment = {'request_sha256': request_key(query), 'dataset_fingerprint': 'mock-fingerprint', 'direct': [
            dict(process_id='a', technology=40, geography=0, time=0, reason='matching'),
            dict(process_id='b', technology=39, geography=0, time=0, reason='weak'),
            dict(process_id='c', technology=48, geography=0, time=0, reason='matching'),
        ]}
        result = recommend(self.database, query, assessment=assessment)
        self.assertEqual([row['score'] for row in result['recommendations']], [48, 40])

    def test_preserves_full_description_and_technology_without_truncation(self):
        long_description = 'Detailed process boundary ' + ('x' * 600) + ' end-marker'
        long_technology = 'Detailed route ' + ('y' * 600) + ' tech-end'
        self.database.execute(
            "UPDATE processes SET description=?, technology=? WHERE process_id='a'",
            (long_description, long_technology),
        )
        result = recommend(self.database, dict(product='低压电力', region='CH', system_model='Cut-off'),
                           include_candidates=True)
        self.assertEqual(result['recommendations'][0]['description'], long_description)
        self.assertEqual(result['recommendations'][0]['technology'], long_technology)
        self.assertEqual(result['candidates']['direct'][0]['description'], long_description)
        self.assertEqual(result['candidates']['direct'][0]['technology'], long_technology)

    def test_web_search_prompt_boundaries_after_upstream(self):
        self.database.execute(
            "INSERT INTO processes VALUES ('d2','p-steel','native-d2','p-steel','steel production alt','CN',"
            "'arc',2015,'Cut-off','3.9.1','kg','https://source.example/d2','',NULL)"
        )
        self.database.execute(
            "INSERT INTO processes VALUES ('d3','p-steel','native-d3','p-steel','steel production third','CN',"
            "'bof',2014,'Cut-off','3.9.1','kg','https://source.example/d3','',NULL)"
        )
        query = dict(product='steel', technology='electric arc furnace', region='CN', year=2021)

        # Before upstream round is resolved, web_search waits for upstream.
        before_upstream = recommend(self.database, query)
        self.assertEqual(before_upstream['upstream']['status'], 'needed')
        self.assertEqual(before_upstream['web_search']['status'], 'pending_upstream')
        self.assertFalse(before_upstream['web_search']['should_prompt'])

        # Boundary 64 / 63 / 60 after upstream -> prompt user for web search.
        low_top3 = {
            'request_sha256': request_key(query),
            'dataset_fingerprint': 'mock-fingerprint',
            'direct': [
                dict(process_id='d', technology=30, geography=30, time=4, reason='64 pts'),
                dict(process_id='d2', technology=30, geography=30, time=3, reason='63 pts'),
                dict(process_id='d3', technology=30, geography=30, time=0, reason='60 pts'),
            ],
            'upstream': [
                dict(process_id='e', technology=20, geography=30, time=8, reason='58 pts upstream'),
            ],
        }
        res_64 = recommend(self.database, query, assessment=low_top3, upstream_product='iron ore',
                           upstream_reason='Upstream iron feedstock')
        self.assertEqual([row['score'] for row in res_64['recommendations']], [64, 63, 60])
        self.assertEqual(res_64['web_search']['status'], 'prompt_user')
        self.assertTrue(res_64['web_search']['should_prompt'])
        self.assertEqual(res_64['web_search']['best_final_score'], 64)
        self.assertIn('网上', res_64['web_search']['prompt'])

        # Boundary 65 / 62 / 60 after upstream -> threshold met, keep local result without prompting.
        met_top3 = {
            'request_sha256': request_key(query),
            'dataset_fingerprint': 'mock-fingerprint',
            'direct': [
                dict(process_id='d', technology=30, geography=30, time=2, reason='62 pts'),
                dict(process_id='d2', technology=30, geography=30, time=0, reason='60 pts'),
            ],
            'upstream': [
                dict(process_id='e', technology=25, geography=30, time=10, reason='65 pts upstream'),
            ],
        }
        res_65 = recommend(self.database, query, assessment=met_top3, upstream_product='iron ore',
                           upstream_reason='Upstream iron feedstock')
        self.assertEqual([row['score'] for row in res_65['recommendations']], [65, 62, 60])
        self.assertEqual(res_65['web_search']['status'], 'not_needed')
        self.assertFalse(res_65['web_search']['should_prompt'])
        self.assertEqual(res_65['web_search']['best_final_score'], 65)

        # Single candidate at 58 with unresolved upstream -> prompt user.
        single_58 = {
            'request_sha256': request_key(query),
            'dataset_fingerprint': 'mock-fingerprint',
            'direct': [dict(process_id='d', technology=28, geography=30, time=0, reason='58 pts')],
        }
        res_58 = recommend(self.database, query, assessment=single_58,
                           upstream_reason='No clear single upstream feedstock')
        self.assertEqual([row['score'] for row in res_58['recommendations']], [58])
        self.assertEqual(res_58['upstream']['status'], 'unresolved')
        self.assertEqual(res_58['web_search']['status'], 'prompt_user')
        self.assertTrue(res_58['web_search']['should_prompt'])

        # Zero candidates with unresolved upstream -> prompt user.
        zero_res = recommend(self.database, dict(product='nonexistent novel catalyst', region='CN'),
                             upstream_reason='No identifiable upstream proxy in library')
        self.assertEqual(zero_res['recommendations'], [])
        self.assertEqual(zero_res['web_search']['status'], 'prompt_user')
        self.assertTrue(zero_res['web_search']['should_prompt'])
        self.assertIsNone(zero_res['web_search']['best_final_score'])


if __name__ == '__main__':
    unittest.main()
