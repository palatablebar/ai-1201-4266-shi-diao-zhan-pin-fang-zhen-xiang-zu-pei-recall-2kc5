import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from cratefit.cli import SAMPLES
from cratefit.desk import CrateDesk
from cratefit.packing_dictionary import rewrite as engine


class TestAliasSearchReceipt(TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.engine = CrateDesk(Path(root.name) / 'alias.sqlite3')
        self.sample = json.loads(SAMPLES.read_text(encoding='utf-8'))
        self.engine.publish(self.sample['seed'])

    def _lookup(self, query, **overrides):
        request = self.sample['demand'] | {'query': query, 'thread': None} | overrides
        return self.engine.lookup(request)

    def test_receipt_carries_alias_budget_and_literal_terms(self):
        receipt = self._lookup('石雕 防震箱 竖放')
        budget = receipt['context']['alias_budget']
        self.assertEqual(budget['expansion_limit'], engine.EXPANSION_LIMIT)
        self.assertEqual(budget['term_limit'], engine.TERM_LIMIT)
        self.assertFalse(budget['expansion_truncated'])
        self.assertFalse(budget['term_truncated'])
        self.assertEqual(receipt['context']['literal_terms'], ('石雕', '防震箱', '竖放'))
        self.assertNotIn('alias_search_incomplete', receipt['reasons'])
        self.assertTrue(receipt['result'])

    def test_budget_exhausted_without_qualified_crate_flags_unsearched_aliases(self):
        # Republish a glossary whose single desk rule fans out beyond the
        # expansion budget, paired with a query whose terms match no crate.
        broad = {
            'ref': 'desk-phrase', 'form': '生僻俗称',
            'expansions': [f'冷门展开{index:02d}' for index in range(engine.EXPANSION_LIMIT + 4)],
            'scope': 'desk', 'priority': 4, 'starts': 19700,
        }
        revision = self.engine.status()['revision']
        self.engine.publish({'command': 'broaden-glossary', 'expected': revision,
                             'reason': '制造别名预算截断',
                             'operations': {'packing_dictionary': [broad]}})
        receipt = self._lookup('生僻俗称 查无此箱型')
        self.assertEqual(receipt['result'], [])
        self.assertTrue(receipt['context']['alias_budget']['expansion_truncated'])
        self.assertTrue(receipt['context']['alias_search_incomplete'])
        self.assertIn('alias_search_incomplete', receipt['reasons'])
        self.assertEqual(receipt['context']['decision'], 'fit-crate_no_action')

    def test_next_lookup_uses_republished_effective_alias_chain(self):
        # TRAP-54 at the receipt level: after the glossary changes, the next
        # lookup binds to the newly published profile and its effective terms.
        first = self._lookup('石雕 防震箱 竖放')
        self.assertEqual(first['context']['rewritten'], '石雕 防震箱 竖放')
        self.assertIn('desk-phrase', first['context']['glossary_rules'])
        first_profile = first['profiles']['packing_dictionary']['version']

        revision = self.engine.status()['revision']
        replacement = dict(self.sample['seed']['operations']['packing_dictionary'][0],
                           expansions=['防震衬垫', 'stonecrate'])
        self.engine.publish({'command': 'reroute-alias', 'expected': revision,
                             'reason': '旧别名链失效',
                             'operations': {'packing_dictionary': [replacement]}})
        second = self._lookup('石雕 防震箱 竖放')
        self.assertNotEqual(second['profiles']['packing_dictionary']['version'], first_profile)
        # 防震衬垫 + stonecrate (the regional rule's stonecrate dedupes), no 展品箱.
        self.assertEqual(second['context']['expansion_count'], 2)
        self.assertEqual(second['context']['alias_budget']['expansions_used'], 2)
        self.assertFalse(second['context']['alias_budget']['expansion_truncated'])

    def test_literal_qualified_crate_outranks_expansion_only_crate(self):
        # Build two crates: one matching the query phrase literally, one only
        # reachable through an expanded alias. Both qualify, limit is one.
        literal_crate = self._crate_row('literal-crate', 'north',
                                        field='防震箱 石雕 竖放原词箱',
                                        keywords=['原词通道'])
        expansion_crate = self._crate_row('expansion-crate', 'south',
                                          field='展品箱扩词专用箱',
                                          keywords=['展品箱'])
        seeded = [row['ref'] for row in self.sample['seed']['operations']['crate_stock']]
        revision = self.engine.status()['revision']
        self.engine.publish({
            'command': 'add-crate-pair', 'expected': revision,
            'reason': '原词与扩词候选竞争',
            'operations': {'crate_stock': [
                *({'ref': ref, 'delete': True} for ref in seeded),
                literal_crate, expansion_crate,
            ]}})
        receipt = self._lookup('石雕 防震箱 竖放', limit=1)
        self.assertEqual([row['ref'] for row in receipt['result']], ['literal-crate'])

    @staticmethod
    def _crate_row(ref, group, field, keywords):
        return {
            'ref': ref, 'label': ref, 'group': group, 'field': field, 'keywords': keywords,
            'starts': 19700, 'ends': None, 'quality': 0.8, 'depot': 'depot-b',
            'inside_cm': [90.0, 90.0, 90.0], 'handling': ['upright'],
            'available_crates': 5.0, 'rack_width': 70.0, 'depot_fee': 20.0,
            'depot_distance': 12.0, 'payload_kg': 100.0,
        }
