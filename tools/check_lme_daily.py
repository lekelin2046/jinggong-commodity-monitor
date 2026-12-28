"""按报价日核对世铝网日报。示例 python3 tools/check_lme_daily.py 2026-12-17"""
import datetime
import html
import re
import sys

from backfill_lme_month import IDX_URL, _get


def quote(day):
    title = f"{day.month}月{day.day}日LME基本金属官方报价"
    index = _get(IDX_URL).decode()
    links = set()
    for url, label in re.findall(
            r'<a[^>]+href="(https://market\.cnal\.com/lme/[^"]+\.shtml)"[^>]*>(.*?)</a>',
            index, re.S):
        if re.sub(r'<[^>]+>', '', label).strip() == title:
            links.add(url)
    if len(links) != 1:
        raise ValueError("日报缺失或不唯一")
    url = links.pop()
    doc = _get(url).decode()
    if not re.search(r'<title>\s*' + title + r'(_|<)', doc):
        raise ValueError("报价日不符")
    published = datetime.date.fromisoformat(re.search(
        r'\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}', doc)[0][:10])
    if not 0 <= (published - day).days <= 10:
        raise ValueError("发布日期异常")
    for table in re.findall(r'<table[^>]*>(.*?)</table>', doc, re.S | re.I):
        rows = [[html.unescape(re.sub(r'<[^>]+>', '', c)).strip()
                 for c in re.findall(r'<t[hd][^>]*>(.*?)</t[hd]>', row, re.S | re.I)]
                for row in re.findall(r'<tr[^>]*>(.*?)</tr>', table, re.S | re.I)]
        if len(rows) < 2 or rows[0] != ['单位：美元/吨'] or rows[1][:3] != ['金属', '现货买价', '现货卖价']:
            continue
        [al] = [row for row in rows if row[:1] == ['铝']]
        bid, ask = [float(x.replace(',', '')) for x in al[1:3]]
        if 0 < bid <= ask < 100000 and rows[1][-1] == '结算价' and ask == float(al[-1].replace(',', '')):
            return ask, url
    raise ValueError("铝现货卖价未通过核对")


if __name__ == '__main__':
    for arg in sys.argv[1:]:
        print(arg, *quote(datetime.date.fromisoformat(arg)))
