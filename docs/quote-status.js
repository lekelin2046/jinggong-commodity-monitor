// 仅为明细表空格提供说明，不改动价格、均价和趋势图。
// https://www.lme.com/Trading/Trading-venues/Trading-times
window.QuoteStatus = (() => {
  const closed = new Set(['2026-01-01','2026-04-03','2026-04-06','2026-05-04',
    '2026-05-25','2026-08-31','2026-12-25','2026-12-28','2027-01-01']);
  const labels = new Map([
    ['closed', ['休市','伦敦金属交易所休市，无当日官方报价','#475569']],
    ['unquoted', ['无报价','已找到源站对应品种，报价栏为空','#946100']],
    ['failed', ['抓取失败','本次采集未取得有效价格','#b42318']],
    ['login', ['待登录','亚洲金属网登录失败，需重新验证','#b42318']],
    ['later', ['待发布','LME 现货卖价通常次日按报价日回填','#2563a0']],
    ['unknown', ['待核实','暂无价格，缺失原因尚未确认','#64748b']],
    ['paused', ['暂停','该品种已暂停采集','#64748b']],
    ['before', ['未启用','该品种自 2026 年 12 月 23 日起采集','#64748b']]
  ]);
  let doc = {};
  function cell(ds, key, today) {
    if (ds > today) return '-';
    let state = doc.gap_status?.[ds]?.[key];
    if (key === 'LME_AL' && closed.has(ds)) state = 'closed';
    else if (key === 'LME_AL' && ds === today && !state) state = 'later';
    else if (doc.status?.[key] === 'paused') state = 'paused';
    else if (['AL_ALSI10MNMG','AL_ADC12_AH'].includes(key) && ds < '2026-12-23') state = 'before';
    else if (!state && ds >= '2026-12-01' && ds <= doc.last_updated) state = 'unknown';
    if (!labels.has(state)) return '-';
    const [label, detail, color] = labels.get(state);
    return '<span data-gap="'+state+'" title="'+detail+'" style="font-size:11px;font-weight:500;white-space:nowrap;color:'+color+'">'+label+'</span>';
  }
  return {load(json) { doc = json; }, cell};
})();
