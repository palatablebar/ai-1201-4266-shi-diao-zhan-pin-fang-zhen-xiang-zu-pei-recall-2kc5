import json
from pathlib import Path
from unittest import TestCase

from cratefit.schema import CrateRequest, PackingOption, LoadReview
from cratefit.crate_quote import service
from cratefit.crate_quote import publication as engine


DATA = json.loads((Path(__file__).resolve().parents[1] / 'sample_data' / 'vibration_crates.json').read_text(encoding='utf-8'))
ROWS = DATA['seed']['operations']['crate_quote']
BASE_FACTS = ('pickup_depot', 'sculpture_cm', 'handling_mode')
CLOCK = DATA['demand']['at']


def incoming(at=CLOCK, **packing_details):
    request = DATA['demand'] | {'at': at, 'facts': {name: value for name, value in DATA['demand']['facts'].items()
                                                    if name in BASE_FACTS} | packing_details}
    return LoadReview(CrateRequest.parse(request))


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


    def test_empty_decision(self):
        # TRAP-43: a result with no entries has an explicit empty business action.
        result = incoming()
        service.evaluate(result, ROWS)
        self.assertEqual(result.crate_quotes, [])
        self.assertTrue(result.loading_trace['decision'].endswith('_no_action'))

    def test_output_rejects_below_minimum(self):
        result = incoming()
        result.rentable_bins['weak'] = PackingOption('weak', 'evidence', 'one', {}).vote('match', -1.)
        service.evaluate(result, ROWS)
        self.assertEqual(result.load_rejections['below_evidence_floor'], 1)
        self.assertEqual(result.crate_quotes, [])

    def test_publication_respects_group_cap(self):
        result = incoming()
        result.rentable_bins = {ref: PackingOption(ref, 'available', 'north', {}).vote('match', float(score))
                          for score, ref in enumerate(('key-a', 'key-b', 'key-c'), 1)}
        service.evaluate(result, [dict(ROWS[0], group_cap=1)])
        self.assertEqual([row['ref'] for row in result.crate_quotes], ['key-c'])
        self.assertEqual(result.load_rejections['publication_group_limit'], 2)

    def test_literal_match_keeps_slot_against_expansion_candidates(self):
        # The original-word qualified crate already holds a recommendation
        # slot; higher-scored expansion-only hits must not push it out.
        result = incoming()
        result.rentable_bins = {
            'literal-bin': PackingOption('literal-bin', '原词箱', 'north',
                                         {'matched_literal': ['石雕']}).vote('match', 0.4),
            'expansion-bin': PackingOption('expansion-bin', '扩词箱', 'south',
                                           {'matched_literal': []}).vote('match', 9.0),
        }
        service.evaluate(result, [dict(ROWS[0], group_cap=20)])
        self.assertEqual([row['ref'] for row in result.crate_quotes], ['literal-bin', 'expansion-bin'])

    def test_literal_tier_falls_back_to_score_order_within_tier(self):
        result = incoming()
        result.rentable_bins = {
            ref: PackingOption(ref, f'箱{ref}', 'north', {'matched_literal': ['石雕']}).vote(
                'match', float(score))
            for score, ref in enumerate(('lit-a', 'lit-b'), 1)
        }
        result.rentable_bins['expansion-bin'] = PackingOption(
            'expansion-bin', '扩词箱', 'south', {'matched_literal': []}).vote('match', 99.0)
        service.evaluate(result, [dict(ROWS[0], group_cap=20)])
        self.assertEqual([row['ref'] for row in result.crate_quotes],
                         ['lit-b', 'lit-a', 'expansion-bin'])

    def test_truncated_alias_search_without_delivery_flags_incomplete(self):
        result = incoming()
        result.loading_trace['alias_budget'] = {
            'expansion_limit': 18, 'expansions_used': 18, 'term_limit': 40,
            'terms_kept': 18, 'expansion_truncated': True, 'term_truncated': False}
        service.evaluate(result, ROWS)
        self.assertEqual(result.crate_quotes, [])
        self.assertTrue(result.loading_trace['alias_search_incomplete'])
        self.assertGreaterEqual(result.load_rejections['alias_search_incomplete'], 1)

    def test_truncation_flag_not_raised_when_delivery_succeeds(self):
        result = incoming()
        result.rentable_bins['qualified'] = PackingOption(
            'qualified', '合格箱', 'north', {'matched_literal': ['石雕']}).vote('match', 2.0)
        result.loading_trace['alias_budget'] = {
            'expansion_limit': 18, 'expansions_used': 18, 'term_limit': 40,
            'terms_kept': 18, 'expansion_truncated': True, 'term_truncated': False}
        service.evaluate(result, ROWS)
        self.assertTrue(result.crate_quotes)
        self.assertTrue(result.loading_trace['alias_search_incomplete'])
        self.assertNotIn('alias_search_incomplete', result.load_rejections)

    def test_term_cap_truncation_without_delivery_also_flags_incomplete(self):
        result = incoming()
        result.loading_trace['alias_budget'] = {
            'expansion_limit': 18, 'expansions_used': 15, 'term_limit': 40,
            'terms_kept': 40, 'expansion_truncated': False, 'term_truncated': True}
        service.evaluate(result, ROWS)
        self.assertEqual(result.crate_quotes, [])
        self.assertTrue(result.loading_trace['alias_search_incomplete'])
        self.assertGreaterEqual(result.load_rejections['alias_search_incomplete'], 1)
