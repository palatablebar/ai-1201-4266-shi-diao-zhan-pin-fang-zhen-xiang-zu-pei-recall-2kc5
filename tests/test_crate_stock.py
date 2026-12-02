import json
from pathlib import Path
from unittest import TestCase

from cratefit.schema import CrateRequest, PackingOption, LoadReview
from cratefit.crate_stock import service
from cratefit.crate_stock import retrieval as engine


DATA = json.loads((Path(__file__).resolve().parents[1] / 'sample_data' / 'vibration_crates.json').read_text(encoding='utf-8'))
ROWS = DATA['seed']['operations']['crate_stock']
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


    def test_visibility_clock(self):
        # TRAP-42: a future record cannot influence the current decision.
        frame = incoming()
        frame.packing_terms = tuple(ROWS[0]['keywords'])
        frame.internal['grants'] = {entry.get('access_class') for entry in ROWS}
        frame.loading_trace['rewritten'] = frame.demand.query
        service.evaluate(frame, ROWS)
        self.assertIn(ROWS[0]['ref'], frame.rentable_bins)
        self.assertNotIn(ROWS[-1]['ref'], frame.rentable_bins)
        frame.withdrawn.add(ROWS[0]['ref'])
        frame.rentable_bins.clear()
        service.evaluate(frame, ROWS)
        self.assertNotIn(ROWS[0]['ref'], frame.rentable_bins)

    def test_reciprocal_ranking(self):
        # TRAP-50: a higher raw-score scale does not alter rank fusion; ignore repeated keys.
        merged = engine.reciprocal(((2, ('b','a','a')), (1, ('a','b','c'))))
        bias = engine.RRF_OFFSET if hasattr(engine, 'RRF_OFFSET') else engine.rank_offset()
        self.assertAlmostEqual(merged['b'], 2 / (bias + 1) + 1 / (bias + 2))
        self.assertAlmostEqual(merged['a'], 2 / (bias + 2) + 1 / (bias + 1))
        self.assertLess(merged['c'], merged['a'])

    def test_index_emits_only_distinct_token_keys(self):
        pairs = list(service.index_rows(ROWS))
        self.assertEqual(len(set(pairs)), len(pairs))
        self.assertGreater(len(pairs), len(ROWS))

    def test_lexical_channel_marks_literal_vs_expansion_hits(self):
        frame = incoming()
        frame.packing_terms = tuple(dict.fromkeys(
            ('石雕', '防震箱', '竖放', '展品箱', 'stonecrate')))
        frame.internal['grants'] = {entry.get('access_class') for entry in ROWS}
        frame.loading_trace['rewritten'] = frame.demand.query
        frame.loading_trace['literal_terms'] = ('石雕', '防震箱', '竖放')
        service.evaluate(frame, ROWS)
        literal_bins = {ref for ref, option in frame.rentable_bins.items()
                        if option.packing_details.get('matched_literal')}
        expansion_only = {ref for ref, option in frame.rentable_bins.items()
                          if option.packing_details.get('matched')
                          and not option.packing_details.get('matched_literal')}
        # replacement-a's field repeats the query phrase, so it carries literal evidence.
        self.assertIn('replacement-a', literal_bins)
        # Every surviving bin keeps the full matched-token list regardless of tier.
        for option in frame.rentable_bins.values():
            self.assertTrue(option.packing_details['matched'])
            self.assertEqual(option.packing_details['matched_literal'],
                             sorted(set(option.packing_details['matched_literal'])))
        # A bin hit only through an expanded keyword must not claim literal evidence.
        for ref in expansion_only:
            self.assertEqual(frame.rentable_bins[ref].packing_details['matched_literal'], [])
