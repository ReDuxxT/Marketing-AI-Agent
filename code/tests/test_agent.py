import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from main import latest, placement_cap, passes_limit, resolve_limit, secondary_status

class DataPolicyTests(unittest.TestCase):
    def test_as_of_snapshot_selection(self):
        rows=[{'id':'old','on':'2026-01-01'},{'id':'future','on':'2026-01-03'}]
        self.assertEqual(latest(rows,'2026-01-02',lambda x:x['id'],date='on')['old']['id'],'old')

    def test_latest_effective_and_reported_limit(self):
        rows=[
            {'limit_id':'old','effective_on':'2026-01-01','reported_on':'2026-01-01','max_spend_usd':20},
            {'limit_id':'future-effective','effective_on':'2026-02-01','reported_on':'2026-01-02','max_spend_usd':5},
            {'limit_id':'late-report','effective_on':'2026-01-02','reported_on':'2026-02-01','max_spend_usd':3},
            {'limit_id':'known-new','effective_on':'2026-01-02','reported_on':'2026-01-02','max_spend_usd':12},
        ]
        self.assertEqual(resolve_limit(rows,'2026-01-15')['limit_id'],'known-new')
        self.assertIsNone(resolve_limit(rows,'2025-12-31'))

    def test_pending_is_not_zero_or_confirmed(self):
        self.assertEqual(secondary_status([],7),'pending')
        self.assertEqual(secondary_status([{'numerator':None,'denominator':10,'window_days':7}],7),'pending')

    def test_partial_window_uses_case_standard(self):
        self.assertEqual(secondary_status([{'numerator':1,'denominator':10,'window_days':3}],7),'partial_window')
        self.assertEqual(secondary_status([{'numerator':1,'denominator':10,'window_days':7}],7),'confirmed')

    def test_limit_equality_passes_for_both_operators(self):
        self.assertTrue(passes_limit(10,'<=',10))
        self.assertTrue(passes_limit(10,'>=',10))
        self.assertFalse(passes_limit(10.01,'<=',10))
        self.assertFalse(passes_limit(9.99,'>=',10))

    def test_null_caps_mean_no_explicit_cap_bounded_by_request_budget(self):
        self.assertEqual(placement_cap({'max_spend_usd':None},None,75,100,20),75)

    def test_zero_scope_and_ad_caps_are_binding(self):
        self.assertEqual(placement_cap({'max_spend_usd':0},None,75,100,20),0)
        self.assertEqual(placement_cap({'max_spend_usd':50},{'max_spend_usd':0},75,100,20),0)

    def test_remaining_unit_capacity_converts_using_observed_yield(self):
        limit={'max_spend_usd':None,'remaining_capacity':10}
        self.assertEqual(placement_cap({'max_spend_usd':None},limit,75,100,20),50)
        self.assertEqual(placement_cap({'max_spend_usd':None},limit,75,0,0),0)

if __name__=='__main__': unittest.main()
