"""New configured US listings enter the existing validated refresh exactly once."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import fetch_data as f


class USListingAdditions(unittest.TestCase):
    def test_anthropic_is_added_once_before_normal_validation(self):
        payload = {'regions': {'us': [
            dict(ticker=s[0], name=s[1], sector=s[2])
            for s in f.US_STOCKS if s[0] != 'ANT'], 'india': []}}
        with patch.object(f, 'read_json', return_value=payload), \
             patch.object(f, 'atomic_write'), \
             patch.object(f, 'refresh_markets', side_effect=lambda p: (p, [])) as refresh:
            f.fetch_all_stocks()
            f.fetch_all_stocks()
        ants = [r for r in payload['regions']['us'] if r['ticker'] == 'ANT']
        self.assertEqual(len(ants), 1)
        ant = ants[0]
        self.assertEqual((ant['name'], ant['exchange'], ant['currency']),
                         ('Anthropic', 'NMS', 'USD'))
        self.assertEqual(ant['market_timezone'], 'America/New_York')
        self.assertEqual(ant['validation_status'], 'DATA_UNAVAILABLE')
        self.assertIsNone(ant['marketCap'])
        self.assertIsNone(ant['changePercent'])
        self.assertEqual(refresh.call_count, 2)


if __name__ == '__main__':
    unittest.main()
