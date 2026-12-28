"""串行子进程之间共享本轮已解析报价。独立执行、旧批次和缓存故障均直接走原抓取。"""
import json
import logging
import math
import os
import uuid
from datetime import date, datetime
from pathlib import Path

from jinggong_monitor.safe_io import atomic_write_json

ROOT = Path(__file__).resolve().parents[1] / 'data' / 'quote_runs'
log = logging.getLogger(__name__)


def begin(env):
    env.pop('QUOTE_RUN', None)
    if env.get('QUOTE_POOL') != '0' and not (ROOT.parent / 'disable_quote_pool').exists():
        env['QUOTE_RUN'] = f'{date.today()}_{uuid.uuid4().hex}'


def path(source):
    run = os.environ.get('QUOTE_RUN', '')
    if not run.startswith(f'{date.today()}_') or not run.replace('-', '').replace('_', '').isalnum():
        return None
    return ROOT / run / (source + '.json')


def valid(value):
    if isinstance(value, dict):
        if not value.get('date') or date.fromisoformat(value['date']) > date.today():
            return False
        value = value.get('value')
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def read(source):
    file = path(source)
    if not file:
        return {}
    try:
        rows = json.loads(file.read_text())
        return {k: r['quote'] for k, r in rows.items()
                if r['collected'][:10] == str(date.today()) and valid(r['quote'])
                and ((source == 'sci99' and isinstance(r['quote'], dict))
                     or (source != 'sci99' and not isinstance(r['quote'], dict)
                         and r.get('source_day') == str(date.today())))}
    except FileNotFoundError:
        return {}
    except Exception as exc:
        log.warning('共享报价不可读，直接抓取 %s: %s', source, type(exc).__name__)
        return {}


def save(source, quotes, source_day=None):
    file = path(source)
    if not file or not quotes:
        return
    try:
        file.parent.mkdir(parents=True, exist_ok=True)
        try:
            rows = json.loads(file.read_text()) if file.exists() else {}
        except ValueError:
            rows = {}
        if not isinstance(rows, dict):
            rows = {}
        for key, price in quotes.items():
            if valid(price):
                rows.setdefault(key, dict(quote=price, collected=datetime.now().isoformat(),
                                          source_day=price['date'] if isinstance(price, dict) else source_day))
        atomic_write_json(file, rows, indent=2)
    except Exception as exc:
        log.warning('共享报价保存失败，不影响当前取价 %s: %s', source, type(exc).__name__)


def ccmn(factory, keys):
    cached = read('ccmn')
    if set(keys) <= cached.keys():
        print(f'[同轮复用 长江 {len(keys)}]', end=' ')
        return cached
    try:
        fetcher = factory()
        fresh = fetcher.fetch()
    except Exception:
        if not cached:
            raise
        log.warning('长江补抓异常，保留已取得的报价')
        return cached
    if getattr(fetcher, 'verified_day', None) == str(date.today()):
        save('ccmn', fresh, str(date.today()))
    return {**fresh, **cached}


def sci99(fetch, targets):
    def identity(t):
        return f'{t[0]}:{t[1]}:{t[3]}'
    cached = read('sci99')
    out = {t[0]: cached[identity(t)] for t in targets if identity(t) in cached}
    pending = [t for t in targets if t[0] not in out]
    if out:
        print(f'[同轮复用 卓创 {len(out)}]')
    if pending:
        try:
            fresh = fetch(targets=pending)
        except Exception:
            if not out:
                raise
            log.warning('卓创补抓异常，保留已取得的报价')
            return out
        save('sci99', {identity(t): fresh[t[0]] for t in pending if t[0] in fresh})
        out.update(fresh)
    return out
