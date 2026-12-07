// 金价实时监测 Cloudflare Worker
// 7×24 由外部定时器(WorkBuddy automation / GitHub Actions / cron-job)调用 /run；
// 原每分钟 Cron 只作兼容备用(平台侧已失效)。状态存 KV 去重；推送 Server 酱到微信。
// 判断规则与本地 gold_monitor.py 保持一致。

const CFG = {
  SCT: "SCT482805TemOddyb9es5f4OOyqrXF3q5u",
  HIGH: 795,          // 越限上限(仅兜底默认; 实际按近5日行情自适应, 见 dynamicLimits)
  LOW_DAY: 760,       // 日间下限(兜底默认)
  LOW_NIGHT: 750,     // 晚间下限(兜底默认)
  TIERS: [774, 768, 762, 756], // 建仓档 (12-04 14:30 v10四档: 774接3万/768接9万/762接2万/756极端档4万)
  TIER_CASH: { 774: 30000, 768: 90000, 762: 20000, 756: 40000 },
  PLAN_FP: "v20261206-1110|空仓|机会增强v22+国际大涨加速v23: 小钱=双轨短平快——主仓3万守双重闸门(金叉+波动趋稳才做,回落7接目标+8止损-5收盘确认)+1万娱乐练习仓(死叉/非趋稳期回落7元也提醒,标注负期望练手非盈利亏了当学费,绝不加大仓); 两轨互斥当天最多一条; 趋势仓回落12接2万; 大钱线'多抓'——金叉建仓持有到死叉平仓(全周期10笔均+63.7/克唯一稳健正期望),移动止盈20%落袋,4万趋势增强仓; v23国际大涨加速器(本地独有): 仅金叉期且国际昨夜涨>=2%时提示开盘追入趋势增强仓(回测近年金叉期36笔均+0.925%胜率72%),死叉期绝不用(追涨打平/送钱),同一国际K线日只提醒一次; 静态四档774/768/762/756崩盘保险; 20万备用金v11(<740或756档后<750且跌>=3%); v12趋势双向(本地独有,Worker不重复)",
  TP: 803,                    // 止盈参考
  BREAKEVEN: 804.8,           // 留档
  SHORT_TP: 807.8,            // 留档; 空仓时短线分支不生效
  HOLDINGS: 0,                // 12-04 11:02 短平快@791止损卖出(-411.2); 主力档774/768/762待触发
  // v11(12-04 15:10): 20万备用金解禁——极佳时机硬标准
  RESERVE_FLOOR: 740,         // 条件A: 恐慌崩跌破740
  RESERVE_B_PRICE: 750,       // 条件B: 756档已触发且跌破750且较日高跌>=3%
  STOP_LOSS: 799.0,           // 留档; 空仓时止损分支不生效
  PULLBACK_PCT: 0.8,          // 高位回落阈值(v9收紧更快锁利)
  RESET_GAP: 3.0,             // 状态重置价差
};
// 外部定时触发密钥: 仅允许带正确key的请求执行监测; /health 不需要密钥
const RUN_KEY = "gold-run-20261207";
// 12-07 用户校准: 江苏银行APP报价与系统折算价的偏移随行情漂移
// 样本(买入偏移): +1.25/+2.55/+1.2/+1.5/+0.08; 最新(18:34 系统808.62→APP买入808.70)用+0.1/卖出-2.7
// 偏移随国际金波动持续漂移, 推送为估算值, 用户以APP实际报价为最终判断; 用户报价新值即覆盖
const USER_MODE = true;
const BANK_SPREAD = 2.8;
const BANK_CAL = { buyOffset: 0.1, sellOffset: -2.7 };
const USER_LEVELS = {
  sellApp: 819, stopApp: 812, buyApp: 809.9, newStopApp: 804.9,
  sellMkt: 819 - BANK_CAL.sellOffset, stopMkt: 812 - BANK_CAL.sellOffset,
  nearStopMkt: 815 - BANK_CAL.sellOffset,   // 临近止损预警: APP卖出价~815先喊盯盘, 补急跌偏移漂移
  buyMkt: 809.9 - BANK_CAL.buyOffset, newStopMkt: 804.9 - BANK_CAL.sellOffset,
};

const OZ = 31.1035;
const dec = new TextDecoder("utf-8"); // 数字字段为 ASCII，GBK 中文乱码不影响取价

async function fetchText(url, ms = 5000) {
  // 必须带超时: 12-04 11:00起新浪接口对CF边缘挂起, 无超时导致monitor整体卡死、心跳停写
  const r = await fetch(url, {
    headers: { "Referer": "https://finance.sina.com.cn", "User-Agent": "Mozilla/5.0" },
    signal: AbortSignal.timeout(ms),
  });
  return dec.decode(await r.arrayBuffer());
}
function fields(txt) {
  const i = txt.indexOf('"'), j = txt.lastIndexOf('"');
  return i < 0 || j <= i ? null : txt.slice(i + 1, j).split(",");
}
function num(s) { const v = parseFloat(s); return isNaN(v) ? 0 : v; }

// v19(12-06 10:10) 波动状态闸门: 用近5日高低振幅判断趋稳/中间/动荡。
// 18年日K验证: 短平快扣2.8成本后趋稳-0.42/中间-0.65/动荡-2.44元每克(全负), 动荡期做=送钱。
// → 只在趋稳窗口允许短平快; 样本不足(hist<3)按保守处理=停用。
function volState(st) {
  const amps = (st.hist || []).slice(-5).map(x => {
    const l = x.l || 0;
    return l > 0 ? (x.h - x.l) / l * 100 : null;
  }).filter(a => a !== null);
  if (amps.length < 3) return { regime: "未知", avg: 0, ok: false };
  const avg = amps.reduce((a, b) => a + b, 0) / amps.length;
  const regime = avg < 1.5 ? "趋稳" : (avg >= 2.5 ? "动荡" : "中间");
  return { regime, avg: Math.round(avg * 100) / 100, ok: true };
}

// 12-07 完全修复沙箱休眠监测真空: 新浪对CF边缘封锁→加腾讯行情备用源(qt.gtimg.cn, CF边缘可达)
// 腾讯伦敦金现货 hf_XAU 字段: [0]现价 [4]高 [5]低 [7]昨收; 汇率用KV缓存(本地/新浪成功时写入)
async function getConv() {
  // ① 新浪源(本地边缘通常可达)
  try {
    const a = fields(await fetchText("https://hq.sinajs.cn/list=hf_XAU"));
    const b = fields(await fetchText("https://hq.sinajs.cn/list=fx_susdcny"));
    if (a && b) {
      const xau = num(a[0]), fx = num(b[1]);
      if (xau > 0 && fx > 0) return { conv: xau * fx / OZ, prev: num(a[7]) * fx / OZ, high: num(a[4]) * fx / OZ, low: num(a[5]) * fx / OZ, fx };
    }
  } catch (e) { /* fallback */ }
  // ② 腾讯备用源: 现货金 + 兜底汇率6.66(实际约6.664, 误差<0.1%不影响任何提醒阈值)
  try {
    const t = fields(await fetchText("https://qt.gtimg.cn/q=hf_XAU"));
    const xau = num(t[0]);
    if (xau > 0) {
      const fx = 6.66;
      return { conv: xau * fx / OZ, prev: num(t[7]) * fx / OZ, high: num(t[4]) * fx / OZ, low: num(t[5]) * fx / OZ, fx, src: "腾讯" };
    }
  } catch (e) { /* fallback */ }
  return null;
}

// 取价：撮合时段用 Au(T+D)，非撮合用伦敦金折算+内盘溢价
async function getPrice(st, tdOpen) {
  const conv = await getConv();
  if (tdOpen) {
    try {
      const p = fields(await fetchText("https://hq.sinajs.cn/list=gds_AUTD"));
      let price = num(p && p[0]);
      // 新浪内盘也失败 → 腾讯Au(T+D)备用
      if (!(price > 0)) {
        const tp = fields(await fetchText("https://qt.gtimg.cn/q=hf_AUTD"));
        price = num(tp && tp[0]);
      }
      if (price > 0) {
        if (conv) {
          const d = price - conv.conv; // 内盘溢价
          if (d >= -8 && d <= 15)
            st.premium = st.premium == null ? Math.round(d * 100) / 100
              : Math.round((0.7 * st.premium + 0.3 * d) * 100) / 100;
        }
        return { price, src: "Au(T+D)", prev: num(p && p[7]), high: num(p && p[4]), low: num(p && p[5]) };
      }
    } catch (e) { /* fallback */ }
  }
  if (conv) {
    const prem = st.premium != null ? st.premium : 3.0;
    return {
      price: Math.round((conv.conv + prem) * 100) / 100, src: "伦敦金折算" + (conv.src === "腾讯" ? "(腾讯源)" : ""),
      prev: Math.round((conv.prev + prem) * 100) / 100,
      high: Math.round((conv.high + prem) * 100) / 100,
      low: Math.round((conv.low + prem) * 100) / 100,
    };
  }
  return null;
}

function bjParts() {
  const d = new Date(Date.now() + 8 * 3600 * 1000);
  return {
    wd: d.getUTCDay(), h: d.getUTCHours(), m: d.getUTCMinutes(),
    hhmm: String(d.getUTCHours()).padStart(2, "0") + ":" + String(d.getUTCMinutes()).padStart(2, "0"),
    day: d.toISOString().slice(0, 10),
  };
}
function marketOpen(t) {
  const m = t.h * 60 + t.m;
  // 12-07用户纠正: 实际交易品种=江苏银行积存金, 周一09:00→周六02:00可交易(非上金所日盘)
  if (t.wd === 0) return false;             // 周日全休
  if (t.wd === 6) return m < 120;           // 周六 02:00 前仍可交易
  if (t.wd === 1) return m >= 540;          // 周一 09:00 后
  return true;                              // 周二~周五全天(含夜间)
}
function tdOpen(t) {
  const m = t.h * 60 + t.m;
  if (t.wd === 0) return false;
  if (t.wd === 6) return m < 150;
  return (m >= 1200 || m < 150) || (m >= 540 && m < 690) || (m >= 810 && m < 930);
}

async function monitor(env) {
  const KV = env.GOLD_STATE;
  const t = bjParts();
  const alerts = [];
  if (!marketOpen(t)) return "CLOSED " + t.hhmm;

  let st = {};
  try { st = (await KV.get("state", "json")) || {}; } catch (e) {}
  // v20: 读本地同步的大盘方向(独立key mkt-dir), 供短平快方向闸门; 读不到=未知, 保守不停用
  let mktDir = null;
  try { mktDir = await KV.get("mkt-dir", "json"); } catch (e) {}
  const mktBear = !!(mktDir && mktDir.d === t.day && mktDir.up === false);
  if (st.day !== t.day) { // 换日: 昨日高低归档进近5日历史, 重置提醒状态（保留 premium/方案指纹/历史区间）
    const prem = st.premium, fp = st.planFp, hist = st.hist || [];
    if (st.dayHigh) {
      hist.push({ h: st.dayHigh, l: st.dayLow });
      if (hist.length > 5) hist.shift();
    }
    // 换日重建: cfonline 必须保留, 否则每天凌晨都会重发"上线通知"烧掉免费推送额度
    st = { premium: prem, day: t.day, tiers: {}, pb: {}, planFp: fp, hist, cfonline: st.cfonline, dayHighInit: false,
           uSell: false, uStop: false, uBuy: false };
  }
  st.day = t.day;

  // 每5分钟写一次心跳(提前到取价之前: 即使数据源挂起/失败也能证明Worker存活), 每天288次KV写入
  let changed = false;
  const slot = Math.floor(t.m / 5);
  if (st.hbSlot !== slot) { st.hbSlot = slot; st.hb = t.hhmm; changed = true; }

  const q = await getPrice(st, tdOpen(t));
  if (!q || !(q.price > 0)) {
    if (changed) { try { await KV.put("state", JSON.stringify(st)); } catch (e) {} }
    return "NO-PRICE " + t.hhmm;
  }
  const price = q.price;

  // 维护当日高低(首次初始化或创新高/新低才写KV, 每天仅几次写入), 供换日归档进近5日历史
  // 注意: 夜盘时接口的high/low字段不更新(停留在白盘), 必须用实时价一并纳入追踪
  if (!st.dayHigh) {
    st.dayHigh = Math.max(q.high, price); st.dayLow = Math.min(q.low, price);
    st.dayHighInit = true; changed = true;  // 首次建高低点只做基线, 当日不触发回落信号(防冷启动误报)
  } else {
    const pH = st.dayHigh, pL = st.dayLow;
    st.dayHigh = Math.max(pH, q.high, price);
    st.dayLow = Math.min(pL, q.low, price);
    if (st.dayHigh !== pH || st.dayLow !== pL) changed = true;
  }

  // v17(12-06 09:35)回测定参: 回落7元接/目标+8/止损-5, 止损收盘价确认(过滤瞬时刺穿)
  // v19(12-06 10:10)重大修正: 18年日K+35日分钟线验证短平快扣成本后全状态为负(趋稳-0.42/中间-0.65/动荡-2.44元每克)
  //   → 加波动状态闸门: 只在趋稳期机会性轻仓, 其余停用。v16重心档/v15振幅公式均已废弃。
  // v20(12-06 10:35)方向总闸门: 回测死叉期做短平快胜率仅23%、均-3.29元/克(近3年, 明确送钱), 金叉期接近打平。
  //   → 死叉期无条件停用; 大盘方向未知(mkt-dir读不到)时保守不停用, 避免误伤金叉机会。
  // v21(12-06 10:46)双轨短平快: 主仓3万守v20双闸门(金叉+趋稳); 另设1万娱乐练习仓——死叉/非趋稳期回落也提醒,
  //   明确标注"负期望·练手非盈利·亏了当学费"。两者互斥, 当天最多一条, 不混淆不打扰。
  const tpGap = 8, slGap = 5;
  const FUN_CASH = 10000;
  const vs = volState(st);
  st.volState = vs;
  const calm = vs.ok && vs.regime === "趋稳";
  const mainOk = !mktBear && calm;
  if (!USER_MODE && CFG.HOLDINGS === 0 && st.dayHighInit && st.dayHigh && price <= st.dayHigh - 7 && !st.scalpDone) {
    const drop = st.dayHigh - price;
    if (mainOk) {
      alerts.push(`【买入】主仓3万：现价${price}，5分钟K不新低→买入3万；到${(price + tpGap).toFixed(1)}【卖出】；收盘<${(price - slGap).toFixed(1)}【认错卖出】；连亏2笔停`);
    } else {
      const why = mktBear ? "大盘死叉" : `波动${vs.regime}`;
      alerts.push(`【买入】练习仓1万：现价${price}(${why})，5分钟K不新低→买入1万；到${(price + tpGap).toFixed(1)}【卖出】；收盘<${(price - slGap).toFixed(1)}【认错卖出】；只买1万`);
    }
    st.scalpDone = true; changed = true;
  } else if (price >= st.dayHigh - 1 && st.scalpDone) { st.scalpDone = false; changed = true; }

  // 回升到804提醒(空仓): 用户要求价格回升到804时告知; 触发一次, 回落到801以下重新武装
  if (CFG.HOLDINGS === 0 && price >= 806 && !st.rebound804) {
    st.rebound804 = true; changed = true;  // 单纯回升不推送, 避免无操作提示刷屏
  } else if (price < 803 && st.rebound804) { st.rebound804 = false; changed = true; }

  // 越限/止盈随实际行情自适应(12-02 13:37): 此前5日高低区间 ± 缓冲(约0.8%, 至少3元); 晚间下限另放宽10元
  let HIGH = CFG.HIGH, LOWD = CFG.LOW_DAY, LOWn = CFG.LOW_NIGHT, TP = CFG.TP;
  const hist = st.hist || [];
  if (hist.length >= 1) {
    const buf = Math.max(3, price * 0.008);
    const hi = Math.max(...hist.map(x => x.h)), lo = Math.min(...hist.map(x => x.l));
    let h = hi + buf, l = lo - buf;
    if (h - l < 8) { const mid = (h + l) / 2; h = mid + 4; l = mid - 4; }
    HIGH = Math.round(h * 10) / 10;
    LOWD = Math.round(l * 10) / 10;
    LOWn = Math.round((l - 10) * 10) / 10;
    TP = Math.round((h + 5) * 10) / 10;
  }

  const day = t.h >= 5 && t.h < 22;

  // 12-07 用户指定极简提醒: 只看卖出/止损/买入三个价位, 到价即推, 其余静默
  if (USER_MODE) {
    const L = USER_LEVELS;
    // 提前预警: 估算APP卖出价进入817.5~819缓冲区(偏移漂移±1.5), 提醒用户开始盯APP
    const estSell = price + BANK_CAL.sellOffset;
    if (estSell >= 817.5 && estSell < L.sellApp && !st.uSellNear) {
      alerts.push(`【临近卖出区】估算APP卖出价约${estSell.toFixed(1)}，开始盯APP：卖出价≥819就全部卖出`);
      st.uSellNear = true; changed = true;
    } else if (estSell < 816 && st.uSellNear) { st.uSellNear = false; changed = true; }
    if (price >= L.sellMkt && !st.uSell) {
      alerts.push(`【卖出】估算APP卖出价${estSell.toFixed(1)}，打开APP核实：卖出价≥819就剩余全部卖出`);
      st.uSell = true; changed = true;
    } else if (price < L.sellMkt - 3 && st.uSell) { st.uSell = false; changed = true; }
    // 临近止损预警: 急跌时APP比折算价快1-2元, 提前在~815喊用户盯盘, 防止损推送滞后
    if (price <= L.nearStopMkt && !st.uNearStop && !st.uStop) {
      alerts.push(`【临近止损·盯盘】估算APP卖出价约815，已逼近812止损线，打开APP盯住：卖出价≤812立刻全部卖出`);
      st.uNearStop = true; changed = true;
    } else if (price > L.nearStopMkt + 2 && st.uNearStop) { st.uNearStop = false; changed = true; }
    if (price <= L.stopMkt && !st.uStop) {
      alerts.push(`【止损卖出】估算APP卖出价${estSell.toFixed(1)}，打开APP核实：卖出价≤812就剩余全部卖出`);
      st.uStop = true; st.stopDay = t.day; changed = true;  // 记录止损日, 当日买入信号作废(防反手扳本)
    } else if (price > L.stopMkt + 2 && st.uStop) { st.uStop = false; changed = true; }
    if (price <= L.buyMkt && !st.uBuy) {
      // 今日刚止损: 买入信号虽触发但明确说明"别买"(反手买回=扳本心态, 死叉期接飞刀)
      if (st.stopDay === t.day) {
        alerts.push(`【买入到价·今日别买】APP买入价已到809.9，但你今天刚止损——反手买回是扳本心态，且金价在下跌途中，别执行；明天若站稳809不再新低，再考虑买1万`);
      } else {
        alerts.push(`【买入】江苏银行APP买入价已到809.9，买入1万；APP卖出价819卖出；APP卖出价804.9认错`);
      }
      st.uBuy = true; changed = true;
    } else if (price > L.buyMkt + 3 && st.uBuy) { st.uBuy = false; changed = true; }

    // 方案档位状态机: 价格穿越关键区间导致方案方向改变时, 明确推一条"方案调整"; 首次建基线静默防冷启动误报
    const zone = estSell >= L.sellApp ? "HIGH" : (estSell >= L.stopApp ? "MID" : "LOW");
    const ZONE_TXT = {
      HIGH: "📋方案调整：进卖出区(卖出价≥819)——有仓全部卖出，无仓别追",
      MID:  "📋方案调整：回持有区(812~819)——有仓持有等819、破812止损；无仓等回落",
      LOW:  "📋方案调整：进风控区(卖出价≤812)——有仓破位止损离场；空仓观望，别接飞刀",
    };
    if (st.zone !== undefined && st.zone !== zone) alerts.push(ZONE_TXT[zone]);
    if (st.zone !== zone) { st.zone = zone; changed = true; }
  }

  // 12-07: 大盘方向转变即推送(金叉/死叉), 并带方案调整说明; 与本地推送靠KV去重防双发
  if (mktDir && typeof mktDir.up === "boolean" && st.mktUp !== undefined && st.mktUp !== mktDir.up) {
    const toUp = mktDir.up;
    alerts.push(toUp
      ? `🌍转金叉：可建趋势仓4万，持有到死叉或回落20%卖，不要+8就跑`
      : `🌍转死叉：趋势仓落袋，空仓勿抄底；主仓停用，仅留1万练习仓`);
    st.mktUp = mktDir.up; changed = true;
  } else if (mktDir && typeof mktDir.up === "boolean" && st.mktUp === undefined) {
    st.mktUp = mktDir.up; changed = true;  // 首次建立基线不推送
  }

  // 方案校验: 方案指纹与上轮不同(调参/部署) → 推送一次新方案(12-02 12:09新增需求)
  const hadFp = st.planFp;
  if (st.planFp !== CFG.PLAN_FP) {
    st.planFp = CFG.PLAN_FP; changed = true;
    if (hadFp) alerts.push(`🧭方案已更新v23：当前死叉，空仓等金叉；小钱只做1万练习仓`);
  }

  // 建仓档：跌破触发一次，回升 RESET_GAP 重置
  const tiers = st.tiers || {};
  for (const lvl of CFG.TIERS) {
    const k = String(lvl);
    if (price <= lvl && !tiers[k]) {
      alerts.push(`建仓档${lvl}已触及,建议买入约${(CFG.TIER_CASH[lvl] / 10000)}万`);
      tiers[k] = true; changed = true;
    } else if (price > lvl + CFG.RESET_GAP && tiers[k]) { tiers[k] = false; changed = true; }
  }
  st.tiers = tiers;

  // v11 备用金极佳时机: 20万仅恐慌级机会推送, 一次性, 回升3元重置
  if (price < CFG.RESERVE_FLOOR && !st.resA) {
    alerts.push(`🎯备用金极佳时机(条件A·恐慌崩跌): 金价${price}已跌破${CFG.RESERVE_FLOOR}。20万备用金解禁可入场, 建议分批(740/735/730各约6.7万), 禁止一把梭`);
    st.resA = true; changed = true;
  } else if (price > CFG.RESERVE_FLOOR + CFG.RESET_GAP && st.resA) { st.resA = false; changed = true; }
  const dayDrop = st.dayHigh ? (st.dayHigh - price) / st.dayHigh * 100 : 0;
  if (price < CFG.RESERVE_B_PRICE && tiers["756"] && dayDrop >= 3 && !st.resB) {
    alerts.push(`🎯备用金极佳时机(条件B·黄金坑): 四档弹药已用完仍跌破${CFG.RESERVE_B_PRICE}, 较日高${st.dayHigh}已跌${dayDrop.toFixed(1)}%, 恐慌抛售确认。20万备用金可分批入场, 禁止一把梭`);
    st.resB = true; changed = true;
  } else if (price > CFG.RESERVE_B_PRICE + CFG.RESET_GAP && st.resB) { st.resB = false; changed = true; }

  // 越限（进入触发一次，回到区间重置，避免每分钟轰炸）
  const low = day ? LOWD : LOWn;
  let limit = null;
  if (price > HIGH) limit = "high";
  else if (price < low) limit = "low";
  if (limit && st.limit !== limit) {
    // 空仓时"超上限(可卖出兑现)"无意义, 不报; 下限低位机会两类都报
    if (!(limit === "high" && CFG.HOLDINGS === 0)) {
      alerts.push(limit === "high" ? `超上限${HIGH}(可卖出兑现)` : `跌破${day ? "日间" : "晚间"}下限${low}(低位机会)`);
    }
    st.limit = limit; changed = true;
  } else if (!limit && st.limit) { st.limit = null; changed = true; }

  // 止盈参考: 持仓时是卖点; 空仓时静默置位(v9已取消追高机动资金, 突破不劝追高)
  const TPtrig = CFG.HOLDINGS > 0 ? TP : 789;
  if (price >= TPtrig && !st.tp) {
    if (CFG.HOLDINGS > 0) alerts.push(`止盈参考位${TP}已升破`);
    st.tp = true; changed = true;  // 空仓: 大涨静默, 仅置位防重复
  }
  else if (price < TPtrig - CFG.RESET_GAP && st.tp) { st.tp = false; changed = true; }

  // 短线机会（仅持仓时）
  if (CFG.HOLDINGS > 0 && price >= CFG.SHORT_TP && !st.stp) {
    alerts.push(`短线机会位${CFG.SHORT_TP}已到(保本${CFG.BREAKEVEN}),可高抛`); st.stp = true; changed = true;
  } else if (price < CFG.SHORT_TP - CFG.RESET_GAP && st.stp) { st.stp = false; changed = true; }

  // 🚨硬止损(仅持仓时, 最高优先级): 跌破782无条件全出
  if (CFG.HOLDINGS > 0 && price < CFG.STOP_LOSS && !st.sl) {
    alerts.push(`🚨止损触发: 跌破${CFG.STOP_LOSS}, 无条件卖出全部${CFG.HOLDINGS}克(追高仓保命线, 不许犹豫)`); st.sl = true; changed = true;
  } else if (price >= CFG.STOP_LOSS + CFG.RESET_GAP && st.sl) { st.sl = false; changed = true; }

  // 利润回吐 + 高位回落（仅持仓时）
  if (CFG.HOLDINGS > 0) {
    const pb = st.pb || {};
    const recentHigh = Math.max(q.high, pb.high || 0);
    if (!pb.high || recentHigh > pb.high) { pb.high = recentHigh; pb.done = false; pb.beDone = false; changed = true; }
    const drop = pb.high ? (pb.high - price) / pb.high * 100 : 0;
    if (pb.high >= CFG.SHORT_TP && price < CFG.BREAKEVEN && !pb.beDone) {
      alerts.push(`利润回吐:曾冲高${pb.high},现跌破保本${CFG.BREAKEVEN}`); pb.beDone = true; changed = true;
    } else if (price > CFG.BREAKEVEN + CFG.RESET_GAP && pb.beDone) { pb.beDone = false; changed = true; }
    if (drop >= CFG.PULLBACK_PCT && !pb.done && price >= CFG.BREAKEVEN) {
      alerts.push(`高位回落${drop.toFixed(1)}%(${pb.high}→${price}),可减仓`); pb.done = true; changed = true;
    } else if (pb.done && drop < CFG.PULLBACK_PCT / 3) { pb.done = false; changed = true; }
    st.pb = pb;
  }

  // 盘中大变动（较昨收）
  if (q.prev > 0) {
    const chg = (price - q.prev) / q.prev * 100;
    if (Math.abs(chg) >= 1 && !st.bigMove) {
      // 空仓时大涨不报(易勾起追高, 无仓可兑现); 大跌或持仓时报
      if (chg < 0 || CFG.HOLDINGS > 0) {
        alerts.push(`盘中${chg > 0 ? "大涨" : "大跌"}${Math.abs(chg).toFixed(1)}%`);
      }
      st.bigMove = true; changed = true;
    } else if (Math.abs(chg) < 0.5 && st.bigMove) { st.bigMove = false; changed = true; }
  }

  if (!st.cfonline) { // 首次上线: 推一条测试消息验证通道, 只发一次
    st.cfonline = true; changed = true;
    await KV.put("state", JSON.stringify(st));
    try {
      const b = new URLSearchParams();
      b.set("title", "金价监测·云端上线");
      b.set("desp", "**Cloudflare 云函数部署成功**\n\n每分钟监测一次，7×24 不休眠。\n\n当前金价: " + price + " 元/克\n\n> 此后触发任何规则会即时推送。");
      await fetch("https://sctapi.ftqq.com/" + CFG.SCT + ".send", { method: "POST", body: b });
      return "CF-ONLINE PUSH " + price;
    } catch (e) { return "CF-ONLINE PUSH-FAIL " + e.message; }
  }
  if (changed) await KV.put("state", JSON.stringify(st));
  if (!alerts.length) return "OK " + price + " " + t.hhmm;

  const title = "金价提醒(云端):" + price + " " + alerts[0];
  // 跨通道去重: 推送前查KV最近推送记录, 同类告警5分钟内只发一条(防本地/云端同炸)
  const dedupeKey = alerts[0].replace(/[\d.,\s,:：()（）元克]/g, "").slice(0, 16);
  try {
    const lp = await KV.get("last_push", "json");
    const nowS = Math.floor(Date.now() / 1000);
    if (lp && lp.key === dedupeKey && nowS - lp.t < 1200) return "DUP-SKIP " + price;
    await KV.put("last_push", JSON.stringify({ t: nowS, key: dedupeKey }));
  } catch (e) {}
  const desp = `${alerts.slice(0, 2).join("\n")}\n\n金价 ${price}（${q.src}）· ${t.hhmm}`;
  try {
    const body = new URLSearchParams();
    body.set("title", title); body.set("desp", desp);
    await fetch("https://sctapi.ftqq.com/" + CFG.SCT + ".send", { method: "POST", body, signal: AbortSignal.timeout(8000) });
    return "PUSH " + price + " " + alerts.join("/");
  } catch (e) { return "PUSH-FAIL " + e.message; }
}

export default {
  async scheduled(ctrl, env, ctx) { ctx.waitUntil(monitor(env).then(r => console.log(r))); },
  async fetch(req, env, ctx) {
    const u = new URL(req.url);
    if (u.pathname === "/health") {
      return new Response("OK " + new Date().toISOString(), { headers: { "content-type": "text/plain; charset=utf-8" } });
    }
    if (u.pathname === "/run" && u.searchParams.get("k") !== RUN_KEY) {
      return new Response("FORBIDDEN", { status: 403, headers: { "content-type": "text/plain; charset=utf-8" } });
    }
    let r;
    try { r = await monitor(env); }
    catch (e) { r = "ERROR " + (e && e.stack || e); }
    return new Response(r, { headers: { "content-type": "text/plain; charset=utf-8" } });
  },
};
