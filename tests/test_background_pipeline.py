import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lci-factor-skill' / 'scripts'))

from background_pipeline import fetch_details, finalize_recommendation, list_processes, recall_products
from background_store import SCHEMA, tokenize
from background_vectors import VectorUnavailable


def _build_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.executemany('INSERT INTO metadata VALUES (?,?)', [
        ('schema_version', '1'),
        ('dataset_version', '3.9.1'),
        ('dataset_name', 'ecoinvent'),
        ('dataset_fingerprint', 'b' * 64),
        ('factor_status', 'lcia_imported'),
    ])
    products = [
        ('p-naoh', 'sodium hydroxide, without water, in 50% solution state', '氢氧化钠', ['caustic soda', 'NaOH']),
        ('p-iron', 'iron ore, crude ore, 46% Fe', '铁矿石', ['iron ore']),
        ('p-sand', 'sand', '砂', ['silica sand', 'sand']),
    ]
    for pid, name, zh, aliases in products:
        conn.execute('INSERT INTO products VALUES (?,?,?,?)', (pid, name, zh, json.dumps(aliases, ensure_ascii=False)))
        conn.execute('INSERT INTO product_search VALUES (?,?)', (pid, tokenize(' '.join([name, zh, *aliases]))))

    processes = [
        ('prc-naoh-cn', 'p-naoh', 'np-1', 'nprod-1',
         'market for sodium hydroxide, without water, in 50% solution state', 'CN',
         'Chlor-alkali membrane cell', None, 'Cut-off', '3.9.1', 'kg', None,
         'Full NaOH description ' + ('x' * 600), '系统过程', 'Cut-off.xlsx#LCIA', '100',
         'Cut-off.xlsx#LCIA', None, 1.0),
        ('prc-iron-glo', 'p-iron', 'np-2', 'nprod-2',
         'market for iron ore, crude ore, 46% Fe', 'GLO',
         'Open-pit iron mining and beneficiation', None, 'Cut-off', '3.9.1', 'kg', None,
         'Global iron ore market description', '系统过程', 'Cut-off.xlsx#LCIA', '200',
         'Cut-off.xlsx#LCIA', None, 1.0),
        ('prc-sand-cn', 'p-sand', 'np-3', 'nprod-3',
         'market for sand', 'CN',
         'Quarrying, crushing, screening', None, 'Cut-off', '3.9.1', 'kg', None,
         'Chinese sand market', '系统过程', 'Cut-off.xlsx#LCIA', '300',
         'Cut-off.xlsx#LCIA', None, 1.0),
    ]
    conn.executemany(f"INSERT INTO processes VALUES ({','.join('?' for _ in range(19))})", processes)

    factors = [
        ('prc-naoh-cn', 1.25, 1.18, 1.0, 'kg', 'kg CO₂ eq',
         'IPCC 2021 | climate change | global warming potential (GWP100)',
         'IPCC 2021 | climate change | global warming potential (GWP500)', 'Cut-off.xlsx#LCIA', '100'),
        ('prc-iron-glo', 0.062, 0.059, 1.0, 'kg', 'kg CO₂ eq',
         'IPCC 2021 | climate change | global warming potential (GWP100)',
         'IPCC 2021 | climate change | global warming potential (GWP500)', 'Cut-off.xlsx#LCIA', '200'),
        ('prc-sand-cn', 0.012, 0.011, 1.0, 'kg', 'kg CO₂ eq',
         'IPCC 2021 | climate change | global warming potential (GWP100)',
         'IPCC 2021 | climate change | global warming potential (GWP500)', 'Cut-off.xlsx#LCIA', '300'),
    ]
    conn.executemany('INSERT INTO factors VALUES (?,?,?,?,?,?,?,?,?,?)', factors)
    conn.commit()
    conn.close()


class BackgroundPipelineTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = Path(directory.name) / 'background.sqlite'
        _build_db(self.db_path)
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)

    def test_stage_bridges_standardize_alias_list_lightweight_and_hide_factors_before_scoring(self):
        # Step 2: LCA dictionary alias standardization ("caustic soda" -> canonical NaOH name)
        recalled = recall_products(self.conn, product_en='caustic soda', product_cn='烧碱')
        self.assertEqual(recalled['dict_synonyms'], ['sodium hydroxide, without water, in 50% solution state'])
        self.assertIn('sodium hydroxide, without water, in 50% solution state', recalled['reference_products'])

        # Step 4: Lightweight process listing has only process_name & geography, no descriptions or factors
        listed = list_processes(self.conn, ['sodium hydroxide, without water, in 50% solution state'])
        self.assertEqual(listed['count'], 1)
        self.assertEqual(listed['reference_processes'], [{
            'process_name': 'market for sodium hydroxide, without water, in 50% solution state',
            'geography': 'CN',
        }])

        # Step 6: Full details preserve full description & technology, strictly WITHOUT gwp100/gwp500
        details = fetch_details(self.conn, selections=listed['reference_processes'])
        self.assertEqual(details['count'], 1)
        item = details['candidate_data'][0]
        self.assertGreater(len(item['description']), 600)
        self.assertEqual(item['technology'], 'Chlor-alkali membrane cell')
        self.assertNotIn('gwp100', item)
        self.assertNotIn('gwp500', item)
        self.assertNotIn('factors', item)

    def test_finalize_runs_fallback_before_web_search_and_backfills_verified_factors(self):
        query = {'product_name_en': 'iron tailings', 'product_name_cn': '铁尾矿',
                 'industry': 'cement', 'geography': 'China'}

        # Direct round yields 50 pts (<65) -> must trigger fallback first, NEVER prompt web search yet.
        direct_scores = [{
            'final_assessment': {
                'technology_score': 20,
                'geography_score': 30,
                'time_score': 0,
                'total_score': 50,
                'recommendation_level': 'Low (40-59)',
                'reasoning_summary': 'Weak proxy in Chinese sand market; lacks Fe composition.',
            },
            'process_name': 'market for sand',
            'geography': 'CN',
        }]
        round1 = finalize_recommendation(self.conn, query=query, direct_scores=direct_scores)
        self.assertTrue(round1['needs_fallback'])
        self.assertEqual(round1['upstream']['status'], 'needed')
        self.assertEqual(round1['web_search']['status'], 'pending_upstream')
        self.assertFalse(round1['web_search']['should_prompt'])

        # Fallback round with PROMPT_ANALYSIS_PRODUCT ("iron ore") scored against original "iron tailings":
        # Material Equivalence (40) + GLO fallback (15) = 55 (<65) -> AFTER fallback, prompts web search!
        fallback_55 = [{
            'final_assessment': {
                'technology_score': 40,
                'geography_score': 15,
                'time_score': 0,
                'total_score': 55,
                'recommendation_level': 'Low (40-59)',
                'reasoning_summary': 'Material-only proxy providing Fe element; GLO fallback geography.',
            },
            'process_name': 'market for iron ore, crude ore, 46% Fe',
            'geography': 'GLO',
        }]
        round2_low = finalize_recommendation(
            self.conn, query=query, direct_scores=direct_scores, fallback_scores=fallback_55,
            fallback_material='iron ore', fallback_material_cn='铁矿石',
            fallback_reason='Material equivalence: iron provider for cement kiln.',
        )
        self.assertFalse(round2_low['needs_fallback'])
        self.assertEqual(round2_low['upstream']['status'], 'attempted')
        self.assertEqual([r['score'] for r in round2_low['recommendations']], [55, 50])
        self.assertEqual(round2_low['recommendations'][0]['match_type'], 'upstream_proxy')
        self.assertEqual(round2_low['recommendations'][0]['factors']['gwp100'], 0.062)
        self.assertEqual(round2_low['recommendations'][0]['factors']['factor_unit'], 'kg CO₂ eq/kg')
        self.assertEqual(round2_low['web_search']['status'], 'prompt_user')
        self.assertTrue(round2_low['web_search']['should_prompt'])

        # If fallback achieves >=65 (e.g., 40 material + 25/30 -> 70), no web search prompt!
        fallback_70 = [{
            'final_assessment': {
                'technology_score': 40,
                'geography_score': 30,
                'time_score': 0,
                'total_score': 70,
                'recommendation_level': 'Medium (60-79)',
                'reasoning_summary': 'Process-only proxy with exact CN geography.',
            },
            'process_name': 'market for sand',
            'geography': 'CN',
        }]
        round2_ok = finalize_recommendation(
            self.conn, query=query, direct_scores=[], fallback_scores=fallback_70,
            fallback_material='sand', fallback_material_cn='砂',
            fallback_reason='Process equivalence.',
        )
        self.assertEqual(round2_ok['recommendations'][0]['score'], 70)
        self.assertEqual(round2_ok['web_search']['status'], 'not_needed')
        self.assertFalse(round2_ok['web_search']['should_prompt'])

    def test_finalize_rejects_injected_factors_unknown_year_time_and_fake_process(self):
        query = {'product_name_en': 'caustic soda', 'geography': 'China'}
        bad_time = [{
            'final_assessment': {
                'technology_score': 60, 'geography_score': 30, 'time_score': 8,
                'total_score': 98, 'recommendation_level': 'High (>=80)',
                'reasoning_summary': 'Should fail because year is unknown.',
            },
            'process_name': 'market for sodium hydroxide, without water, in 50% solution state',
            'geography': 'CN',
        }]
        with self.assertRaisesRegex(ValueError, 'time_score'):
            finalize_recommendation(self.conn, query=query, direct_scores=bad_time)

        injected = [{
            'final_assessment': {
                'technology_score': 60, 'geography_score': 30, 'time_score': 0,
                'total_score': 90, 'recommendation_level': 'High (>=80)',
                'reasoning_summary': 'Injected factor test.',
                'gwp100': 999.0,
            },
            'process_name': 'market for sodium hydroxide, without water, in 50% solution state',
            'geography': 'CN',
        }]
        with self.assertRaisesRegex(ValueError, '因子'):
            finalize_recommendation(self.conn, query=query, direct_scores=injected)

    def test_recall_products_fuses_vector_and_keyword_and_falls_back_gracefully(self):
        with patch('background_pipeline.rank_products', side_effect=VectorUnavailable('quota')):
            res = recall_products(self.conn, product_en='sand', product_cn='砂',
                                  embedding_mode='jina', vector_path=Path('v.npz'))
        self.assertEqual(res['retrieval']['actual'], 'keyword')
        self.assertEqual(res['retrieval']['reason'], 'quota')
        self.assertIn('sand', res['reference_products'])


if __name__ == '__main__':
    unittest.main()
