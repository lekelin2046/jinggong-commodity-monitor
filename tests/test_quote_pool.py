import os
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from jinggong_monitor import quote_pool as pool, quote_status

TODAY = date.today().isoformat()


class QuoteTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, QUOTE_POOL='1')
        root = patch.object(pool, 'ROOT', Path(tmp.name) / 'runs')
        for p in (env, root):
            p.start()
            self.addCleanup(p.stop)
        pool.begin(os.environ)

    def test_isolation(self):
        pool.save('ccmn', {'CU': 100}, TODAY)
        self.assertEqual(pool.read('ccmn'), {'CU': 100})
        self.assertFalse(pool.read('smm'))
        pool.begin(os.environ)
        self.assertFalse(pool.read('ccmn'))

    def test_bad_cache(self):
        pool.save('ccmn', {'CU': 100}, TODAY)
        pool.path('ccmn').write_text('invalid')
        self.assertFalse(pool.read('ccmn'))
        factory = Mock()
        factory.return_value.verified_day = TODAY
        factory.return_value.fetch.return_value = {'CU': 110}
        self.assertEqual(pool.ccmn(factory, ['CU']), {'CU': 110})

    def test_no_extra_connection(self):
        pool.save('ccmn', {'CU': 100}, TODAY)
        self.assertEqual(pool.ccmn(None, ['CU'])['CU'], 100)

    def test_fallback_switch(self):
        (pool.ROOT.parent / 'disable_quote_pool').touch()
        pool.begin(os.environ)
        self.assertNotIn('QUOTE_RUN', os.environ)
        pool.save('smm', {'a': 100})
        self.assertFalse(pool.read('smm'))

    def test_no_stale_read(self):
        os.environ['QUOTE_RUN'] = str(date.today()-timedelta(days=1)) + '_abc'
        self.assertIsNone(pool.path('smm'))

    def test_sci99_identity(self):
        a = ('PA6', 123, '品种', 1)
        b = ('PA6', 456, '品种', 1)
        c = ('PA6', 123, '品种', 1000)
        fetch = Mock(return_value={'PA6': {'value': 9000, 'date': TODAY}})
        for t in [a, a, b, c]:
            pool.sci99(fetch, [t])
        self.assertEqual(fetch.call_count, 3)

    def test_invalid_quotes(self):
        pool.save('smm', {'a': None, 'b': -1, 'c': float('nan'), 'd': 0, 'e': 100}, TODAY)
        self.assertEqual(pool.read('smm'), {'e': 100})

    def test_status(self):
        d = {'data': {TODAY: {'CU': 100}}, 'varieties': ['CU','PA6','TB','PRND']}
        quote_status.annotate(d, 'mand_update.py', 'GAP CU\nGAP PA6\n[卓创] PA6（编号 123）: 源方无报价', TODAY)
        self.assertEqual(d['gap_status'][TODAY], {'PA6':'unquoted'})
        d['data'][TODAY]['PA6'] = 9999
        quote_status.annotate(d, 'finest_update.py','登录失败，稀土三品种', TODAY)
        self.assertEqual(d['gap_status'][TODAY], {'TB':'login','PRND':'login'})
        self.assertEqual(d['data'][TODAY], {'CU':100,'PA6':9999})

    def test_price_day_and_unit(self):
        from jinggong_monitor.fetcher_smm import _parse_prices
        text = 'SMM铝合金ADC12\t21300~21500\t21400\n\t-100\t元/吨\t12-17\t\n'
        with self.assertLogs('jinggong.fetcher.smm', level='WARNING'):
            self.assertEqual(_parse_prices({'aluminum':text}, '2026-12-17')['ADC12'], 21400)
            self.assertFalse(_parse_prices({'aluminum':text}, '2026-12-18'))
            self.assertFalse(_parse_prices({'aluminum':text.replace('元/吨','美元/吨')}, '2026-12-17'))
            self.assertFalse(_parse_prices({'aluminum':text.replace('12-17','')}, '2026-12-17'))

    def test_partial_browser_failure(self):
        import asyncio
        from jinggong_monitor import fetcher_smm as smm
        pool.save('smm', {'ADC12': 21400}, TODAY)
        with patch.object(smm, '_read_channels', side_effect=RuntimeError):
            self.assertEqual(asyncio.run(smm._fetch_smm_raw(keys=['ADC12','CU_CATH1'])),
                             {'ADC12':21400})

    def test_exchange_and_activation(self):
        doc = {'varieties':['LME_AL','AL_ADC12_AH','BASF_PA66'], 'data':{},
               'status':{'BASF_PA66':'paused'}}
        self.assertEqual(quote_status.gaps(doc,date(2026,12,25)), ['AL_ADC12_AH（待核实）'])
        with patch.object(quote_status,'date') as clock:
            clock.today.return_value = date(2026,12,28)
            self.assertEqual(quote_status.gaps(doc,date(2026,12,17)), ['LME_AL（待核实）'])
        js = (quote_status.ROOT/'docs/quote-status.js').read_text()
        for key in quote_status.LME_CLOSED:
            self.assertIn(key, js)
