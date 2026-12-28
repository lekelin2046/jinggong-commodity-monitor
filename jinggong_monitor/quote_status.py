"""按本次实际执行的采集任务记录缺价原因。状态与数值分开存放。"""
import json
import re
from datetime import date
from pathlib import Path

from jinggong_monitor.safe_io import atomic_write_json

ROOT = Path(__file__).resolve().parents[1]
FILES = {
    'daily_update_all.py': 'data.json',
    'daily_check_missed.py': 'data.json',
    'mand_update.py': 'mand/data.json',
    'finest_update.py': 'finest/data.json',
    'daily_plastic.py': 'plastic/data.json',
    'daily_plastic_ext.py': 'plastic/data.json',
}


def annotate(doc, script, output, day):
    row = doc['data'].get(day, {})
    active = {k for k in doc['varieties'] if doc.get('status', {}).get(k) != 'paused'}
    absent = {k for k in active if row.get(k) in (None, '')}
    flags = doc.get('gap_status', {}).get(day, {}).copy()
    for key in set(flags) - absent:
        del flags[key]
    for key in re.findall(r'^GAP ([\w-]+)$', output, re.M):
        if key in absent:
            flags[key] = 'failed'
    if script in ('daily_update_all.py', 'daily_check_missed.py'):
        for codes in re.findall(r'^  缺: (.+)$', output, re.M):
            for key in absent.intersection(codes.split(', ')) - {'LME_AL'}:
                flags[key] = 'failed'
    if script in ('mand_update.py', 'finest_update.py'):
        for key in re.findall(r'\[卓创\] (\w+)（编号 \d+）: 源方无报价', output):
            if key in absent:
                flags[key] = 'unquoted'
        if script == 'finest_update.py' and '登录失败，稀土三品种' in output:
            for key in absent & {'PRND', 'DYFE', 'TB'}:
                flags[key] = 'login'
    if flags:
        doc.setdefault('gap_status', {})[day] = flags
    else:
        doc.get('gap_status', {}).pop(day, None)


def record(script, output, day=None):
    script = Path(script).name
    if script not in FILES:
        return
    file = ROOT / 'docs' / FILES[script]
    doc = json.loads(file.read_text())
    before = json.dumps(doc.get('gap_status'))
    annotate(doc, script, output, day or date.today().isoformat())
    if before != json.dumps(doc.get('gap_status')):
        atomic_write_json(file, doc, indent=2 if file.parent.name == 'docs' else 1,
                          sort_keys=file.parent.name in ('mand', 'finest'))


def keep_history(file, doc):
    try:
        flags = json.loads(Path(file).read_text()).get('gap_status', {})
        if flags:
            doc['gap_status'] = flags
    except (OSError, ValueError, AttributeError):
        pass


# https://www.lme.com/Trading/Trading-venues/Trading-times
LME_CLOSED = {'2026-01-01','2026-04-03','2026-04-06','2026-05-04','2026-05-25',
              '2026-08-31','2026-12-25','2026-12-28','2027-01-01'}


def gaps(doc, day):
    ds = day.isoformat()
    row = doc['data'].get(ds, {})
    flags = doc.get('gap_status', {}).get(ds, {})
    reasons = {'failed':'抓取失败', 'unquoted':'无报价', 'login':'待登录'}
    for_code = doc.get('display_names', {})
    missing = []
    for key in doc['varieties']:
        if row.get(key) not in (None, '') or doc.get('status', {}).get(key) == 'paused':
            continue
        if key == 'LME_AL' and (ds in LME_CLOSED or day == date.today()):
            continue
        if key in ('AL_ALSI10MNMG', 'AL_ADC12_AH') and ds < '2026-12-23':
            continue
        reason = reasons.get(flags.get(key), '待核实')
        missing.append(f"{for_code.get(key, key)}（{reason}）")
    return missing
