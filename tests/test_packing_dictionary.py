import json
from pathlib import Path
from unittest import TestCase

from cratefit.schema import CrateRequest, PackingOption, LoadReview
from cratefit.packing_dictionary.contracts import CrateAlias
from cratefit.packing_dictionary import service
from cratefit.packing_dictionary import rewrite as engine

DATA = json.loads((Path(__file__).resolve().parents[1] / 'sample_data' / 'vibration_crates.json').read_text(encoding='utf-8'))
ROWS = DATA['seed']['operations']['packing_dictionary']
BASE_FACTS = ('pickup_depot', 'sculpture_cm', 'handling_mode')
CLOCK = DATA['demand']['at']


def incoming(at=CLOCK, query=None, **packing_details):
    request = DATA['demand'] | {'at': at,
                                'query': query if query is not None else DATA['demand']['query'],
                                'facts': {name: value for name, value in DATA['demand']['facts'].items()
                                          if name in BASE_FACTS} | packing_details}
    return LoadReview(CrateRequest.parse(request))


def glossary_of(*rows, at=CLOCK, scope='desk'):
    return engine.resolve_glossary([CrateAlias.parse(row) for row in rows], scope, at)


class TestBusinessRules(TestCase):
    def test_reject_duplicate_references(self):
        # TRAP-14: same sheet has two competing updates for a single business key.
        updates = [ROWS[0], ROWS[0]]
        stored, denied = service.apply_patch([], updates, 1)
        self.assertEqual(stored, [])
        self.assertEqual([row['code'] for row in denied], ['duplicate_patch_key'] * 2)

    def test_all_supplied_rows_round_trip(self):
        stored, denied = service.apply_patch([], ROWS, 1)
        self.assertEqual(denied, [])
        self.assertEqual(len(stored), len(ROWS))
        actual = [type(row['ref']) for row in stored]
        self.assertEqual(actual, [str] * len(ROWS))

    def test_tombstone_writes_one_record(self):
        stored, _ = service.apply_patch([], ROWS, 1)
        after, denied = service.apply_patch(stored, [{'ref': ROWS[0]['ref'], 'delete': True}], 2)
        self.assertEqual(denied, [])
        self.assertEqual(len(after), len(stored) - 1)
        self.assertNotIn(ROWS[0]['ref'], {row['ref'] for row in after})


    def test_scoped_dictionary_beats_global(self):
        preferred = ROWS[0]
        lower = dict(preferred, ref='common-rule', scope='global', expansions=['irrelevant'])
        draft = incoming()
        service.evaluate(draft, [lower, *ROWS])
        self.assertIn(preferred['ref'], draft.loading_trace['glossary_rules'])
        self.assertNotIn('irrelevant', draft.packing_terms)

    def test_replacement_drops_previous_expansion(self):
        # TRAP-54: a replaced glossary must not leak its old terms into the next index scan.
        first = incoming()
        service.evaluate(first, ROWS)
        patch = dict(ROWS[0], expansions=['fresh-profile-term'])
        after, rejected = service.apply_patch(ROWS, [patch], 2)
        current = incoming()
        service.evaluate(current, after)
        self.assertEqual(rejected, [])
        self.assertIn('fresh', current.packing_terms)
        self.assertNotIn('fresh', first.packing_terms)

    def test_alias_cycle_does_not_duplicate_tokens(self):
        one = ROWS[0]
        two = dict(one, ref='ring-closing', form=one['expansions'][0], expansions=[one['form']])
        result = incoming()
        service.evaluate(result, [one, two])
        self.assertEqual(result.load_rejections['alias_cycle_stopped'], 1)
        self.assertEqual(len(result.packing_terms), len(set(result.packing_terms)))

    def test_round_robin_keeps_cold_chain_inside_budget(self):
        # A common colloquial form with many equivalents must not exhaust the
        # retrieval budget before a cold form reaches its second alias hop.
        common = dict(ROWS[0], ref='common-root', form='俗称甲',
                      expansions=[f'常见词{index:02d}' for index in range(30)])
        bridge = dict(ROWS[0], ref='cold-bridge', form='冷门中转', expansions=['深层箱型'])
        cold = dict(ROWS[0], ref='cold-root', form='俗称乙', expansions=['冷门中转'])
        glossary = glossary_of(common, bridge, cold)
        output, rules, cycles, truncated = engine.resolve_terms(
            '俗称甲 俗称乙', glossary, engine.matcher)
        self.assertEqual(len(output), engine.EXPANSION_LIMIT)
        self.assertIn('深层箱型', output)
        self.assertLess(output.index('冷门中转'), output.index('深层箱型'))
        self.assertTrue(truncated)
        self.assertEqual(set(rules), {'common-root', 'cold-root', 'cold-bridge'})

    def test_round_robin_interleaves_lanes_one_equivalent_per_turn(self):
        first = dict(ROWS[0], ref='lane-one', form='词一',
                     expansions=[f'一{index}' for index in range(10)])
        second = dict(ROWS[0], ref='lane-two', form='词二',
                      expansions=[f'二{index}' for index in range(10)])
        glossary = glossary_of(first, second)
        output, _, _, truncated = engine.resolve_terms('词一 词二', glossary, engine.matcher,
                                                       expansion_limit=6)
        self.assertEqual(output, ['一0', '二0', '一1', '二1', '一2', '二2'])
        self.assertTrue(truncated)

    def test_complete_expansion_is_not_marked_truncated(self):
        small = dict(ROWS[0], ref='small-root', form='俗称甲', expansions=['a', 'b'])
        glossary = glossary_of(small)
        output, _, _, truncated = engine.resolve_terms('俗称甲', glossary, engine.matcher)
        self.assertEqual(output, ['a', 'b'])
        self.assertFalse(truncated)
        frame = incoming(query='俗称甲')
        service.evaluate(frame, [small])
        self.assertFalse(frame.loading_trace['alias_budget']['expansion_truncated'])
        self.assertNotIn('alias_search_incomplete', frame.load_rejections)

    def test_truncated_expansion_is_annotated_on_frame(self):
        broad = dict(ROWS[0], ref='broad-root', form='石雕',
                     expansions=[f'词{index:02d}' for index in range(engine.EXPANSION_LIMIT + 5)])
        frame = incoming()
        service.evaluate(frame, [broad, *ROWS[1:]])
        budget = frame.loading_trace['alias_budget']
        self.assertTrue(budget['expansion_truncated'])
        self.assertEqual(budget['expansions_used'], engine.EXPANSION_LIMIT)
        self.assertEqual(frame.loading_trace['glossary_rules'], ['broad-root', 'regional-phrase'])

    def test_term_cap_truncation_is_reported_separately_from_expansion_cap(self):
        # 15 equivalent forms stay inside the 18-form budget but yield more
        # than the 40-term retrieval cap once split into tokens.
        broad = dict(ROWS[0], ref='wordy-root', form='石雕',
                     expansions=[f'alpha{index} beta{index} gamma{index}' for index in range(15)])
        frame = incoming()
        service.evaluate(frame, [broad])
        budget = frame.loading_trace['alias_budget']
        self.assertFalse(budget['expansion_truncated'])
        self.assertTrue(budget['term_truncated'])
        self.assertEqual(budget['terms_kept'], engine.TERM_LIMIT)
        self.assertEqual(len(frame.packing_terms), engine.TERM_LIMIT)

    def test_replaced_alias_chain_uses_effective_terms_on_next_lookup(self):
        # When the in-house glossary is republished, the next lookup must
        # resolve through the effective entries; stale alias paths are gone.
        stale_bridge = dict(ROWS[0], ref='stale-bridge', form='展品箱',
                            expansions=['失效旧别名'])
        first = incoming()
        service.evaluate(first, [*ROWS, stale_bridge])
        self.assertIn('失效旧别名', first.packing_terms)

        replacement = dict(ROWS[0], expansions=['新鲜中转'])
        republished, rejected = service.apply_patch(ROWS, [replacement], 2)
        self.assertEqual(rejected, [])
        next_frame = incoming()
        service.evaluate(next_frame, [*republished, stale_bridge])
        self.assertIn('新鲜中转', next_frame.packing_terms)
        self.assertNotIn('失效旧别名', next_frame.packing_terms)
        self.assertEqual(next_frame.loading_trace['literal_terms'],
                         engine.terms(next_frame.loading_trace['rewritten']))
