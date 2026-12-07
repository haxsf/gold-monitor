#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
金价监测脚本（每3分钟，触发才提醒，其余静默）
- 数据源: 新浪财经 上海黄金交易所 Au(T+D)（元/克），备源伦敦金折算
- 越限提醒: 上下限不再写死, 按"此前5个交易日收盘区间±缓冲(约0.8%,至少3元)"随行情自适应;
  上限≈近期高点上方, 日间下限≈近期低点下方, 晚间下限另放宽10元(夜盘波动大), 区间漂移>=3元时推送新区间
- 建仓档位: 跌破 774 / 768 / 762 / 756 → 推"建仓提醒"含各档金额(774接3万/768接9万/762接2万/756接4万)（每档只推一次，回升3元以上自动重置）
- 右侧追高: v9已取消(机动4万已于12-03用完清仓); 空仓时升破止盈参考仅静默置位, 不再劝追高
- 止盈参考: 升破行情自适应止盈位(近期高点+缓冲+5元) → 推"止盈提醒"（只推一次，回落3元以上自动重置）
- 未触发/获取失败: 静默退出, 不发任何消息
用法: python3 gold_monitor.py [--test]   # --test 强制发送一条测试推送验证通道
环境变量 GOLD_SENDKEY 可覆盖默认SendKey(GitHub Actions使用)
"""
import sys, os, json, datetime, traceback, base64, re
import time as _time

# 统一时区为北京时间: GitHub Actions 等服务器是UTC时钟, 不修正会导致推送时间差8小时、
# 日盘/夜盘判断错乱、换日错位
os.environ.setdefault("TZ", "Asia/Shanghai")
try:
    _time.tzset()
except Exception:
    pass
import requests

# ===== 配置 =====
SENDKEY = os.environ.get("GOLD_SENDKEY", "SCT482805TemOddyb9es5f4OOyqrXF3q5u")
CF_ACCOUNT = "47c4efd48f328ebfde1ebea623afe299"   # Cloudflare Account ID
CF_KV_NS = "ee802a26371c43dc9c9114eebbb17e7b"     # KV命名空间(gold-monitor-state), 存last_push去重
HIGH_LIMIT = 795.0  # 统一上限
LOW_DAY = 760.0     # 日间下限
LOW_NIGHT = 750.0   # 晚间下限
BUY_TIERS = [774.0, 768.0, 762.0, 756.0]  # 12-04 14:30 v10四档(下方 SPECIAL_CASH/TIER_CASH 为正式定义, 此处供早期引用)
TP_LEVEL = 803.0    # 止盈参考位
SHORT_TP = 807.8    # 留档; 空仓时不用
SWING_SPREAD = 4.5  # 波段往返最小价差(元/克): 银行报价已含费用, 往返成本≈2.8元/克, 回落>=4.5元接回即有净利
PULLBACK_PCT = 0.8  # 自近期高点回落幅度(%) → 出仓提醒(收紧: 1.5→1.0)
# ---- 月度目标配置(围绕"月赚8000") ----
MONTH_TARGET = 8000.0  # 月度盈利目标(元)
HOLDINGS = 0.0        # 12-04 11:02 短平快37.38g@791止损全部卖出(-411.2, 10:06破799未执行拖到791); 主力档774/768/762待触发
COST_BASIS = 802.00   # 12-04短平快买入净价802.00(报价已含费用)
FEE_ONE_WAY = 1.4      # 单边成本(元/克): 银行报价已含手续费与价差(页脚明示), 全部成本=双边价差≈2.8, 单边≈1.4
BREAKEVEN = 804.80     # 留档(12-04短平快)
SPECIAL_CASH = 180000  # 左侧四档合计18万(12-04 14:30定稿v10): 774接3万/768接9万/762接2万/756接4万(极端档)
BUY_TIERS = [774.0, 768.0, 762.0, 756.0]  # v10: 新增756极端档4万——仅应对非农爆冷/议息超预期激进等极端崩跌
TIER_CASH = {774.0: 30000.0, 768.0: 90000.0, 762.0: 20000.0, 756.0: 40000.0}
# v11(12-04 15:10): 20万备用金解禁——用户明确"极佳的时间投入"。极佳=硬标准, 不凭情绪:
#   条件A 恐慌崩跌: 价格 < RESERVE_FLOOR(740)
#   条件B 黄金坑:   756档已触发 且 价格 < RESERVE_B_PRICE(750) 且 较日内高点跌幅>=3%
# 触发一次性推送(回升3元重置), 建议分批入场(如740/735/730各~1/3), 禁止一把梭
RESERVE_CASH = 200000.0
RESERVE_FLOOR = 740.0
RESERVE_B_PRICE = 750.0
# ---- v12(12-05 08:40): 趋势双向 + 盘中动态调整 ----
# 核心: 国际先行、国内跟随, 用时间差; 涨吃进、跌抛出; 早盘定调、盘中随形势调整
V12_TREND_UP_PCT = 2.0     # 国际日涨幅≥2%且站上5日高 → 趋势启动确认
V12_TREND_DN_PCT = 2.0     # 国际日跌幅≥2%且跌破5日低 → 趋势转跌确认
V12_DIP_NARROW = 2.0       # 折价收窄到±2元内 → 国内跟涨确认(吃进前置条件)
V12_DIP_PULLBACK = 3.0     # 趋势吃进: 自日内高点回调3-5元企稳再接
V12_TRIAL_CASH = 40000.0   # 趋势吃进首笔试探4万(3-5万区间)
V12_DAY_LIMIT = 3          # 盘中调整提醒每日上限(防轰炸)
V12_SWING_PCT = 1.5        # 伦敦金盘中较开盘急变≥1.5% → 盘中调整提醒
# ---- v16(12-06 09:20) 动态重心档: 已被v17回测证伪(整周0次机会), 参数废弃仅兼容旧state ----
CENTER_MA_DAYS = 5          # (废弃)滚动重心=近5日收盘均
CENTER_DIP1_PCT = 1.5       # (废弃)
CENTER_DIP2_PCT = 3.0       # (废弃)
CENTER_CASH_PER_DIP = 20000.0  # (废弃)
CENTER_REARM = 3.0          # (废弃)
# ---- v17(12-06 09:35): 回测定参(11-30~12-05逐根5分K, AU0-2元现货口径) ----
# 机会锚定"日内高点回落"(回测5/6天有效, 远胜MA5的0/6); 参数网格最优: 回落7元接/目标+8/止损5元
# 关键: 止损用"收盘价确认"而非瞬时刺穿——回测收盘确认下7/5/8组合打平, 瞬时止损则-2元/克
V17_DIP = 7.0               # 短平快回落触发: 较日内高点回落≥7元
V17_TARGET = 8.0            # 目标价差+8元
V17_STOP = 5.0              # 止损价差-5元(收盘价确认, 过滤瞬时刺穿)
V17_TREND_DIP = 12.0        # 趋势仓机会: 较日内高点回落≥12元接2万
# ---- v18(12-06 09:50) 双轨并行: 小钱=短平快(v17照旧) + 大钱=大盘方向(伦敦金双均线金叉死叉) ----
# 10年回测: 双均线金叉(MA50>MA200)年化9.4%/最大回撤26%, 远胜单均线择时; 金叉持仓死叉空仓
# 方向每天更新一次(缓存state), 仅金叉/死叉转变时低频提醒, 平时静默
MKT_FAST = 50               # 快线MA50
MKT_SLOW = 200              # 慢线MA200
MKT_DIR_DAILY = True        # 每天更新一次大盘方向(避免每分钟拉日K)
# ---- v19(12-06 10:10) 按18年日K+35日分钟线验证结果修正: 小钱线降级, 大钱线强化 ----
# 验证铁律: 无未来函数/扣2.8元每克/市场状态分层/随机对照。报告见 /workspace/v18历史验证报告.html
# ①小钱线被证伪: 短平快扣2.8成本后在18年日K全部状态均为负(趋稳-0.42/中间-0.65/动荡-2.44元每克),
#   15分钟线7/8/5参数27笔37%胜率累计-2.40元每克(3万仓约-2462元), 全参数网格无一为正。
#   → 修正: 短平快降级为"仅在趋稳期、机会性轻仓", 动荡/中间期停用(动荡期是送钱), 降频不增笔数。
# ②大钱线部分成立: 择时18年跑输买入持有(272% vs 389%)但回撤45%→32.7%, 超额集中在动荡下跌年
#   (2013 +25%/2026 +10.7%); 恐慌抄底(跌破MA200约8%持60日)11笔64%胜率均+3.46%总+38%(有正期望, 样本少)。
#   → 修正: 大钱线定位="避险+极端机会出手", 不频繁择时; 死叉期明确空仓避跌, 金叉期深度回调才大胆接。
V19_AMP_CALM = 1.5          # 近5日平均振幅<1.5% = 趋稳(短平快唯一允许窗口)
V19_AMP_TURB = 2.5          # 近5日平均振幅>=2.5% = 动荡(短平快停用, 该窗口做短平快是送钱)
V19_SCALP_CASH = 30000.0    # 短平快维持3万(机会性轻仓, 不加大)
V19_PANIC_MA_PCT = 8.0      # 恐慌抄底参考: 较MA200深跌约8%(回测持60日均+3.46%, 样本少仅作参考不下硬指令)
# ---- v22(12-06 11:00) 机会增强: 盈利路径搜索(报告"盈利路径搜索"章节)结论 ----
# 三轮验证(无未来函数/扣2.8/去极值/随机对照): 日内短线与波段放大价差全部为负(稳定亏);
# 突破追多近3年+16但去极值3笔转负+随机对照第26百分位=过拟合, 不采用;
# 唯一稳健正期望=金叉建仓持有到死叉平仓(全周期10笔均+63.7/克,近5年2笔均+234/克), 移动止盈20%全周期均+182/克(样本少)。
# → 小钱线维持v21双轨(参与感,不指望赚钱); 大钱线升级"多抓": 金叉建仓→持有→死叉或回落20%落袋, 一次机会拿到底。
V22_TRAIL = 20.0            # 趋势增强仓移动止盈: 从持仓最高价回落≥20%提示落袋(回测全周期均+182/克, 样本4笔)
V22_TREND_CASH = 40000.0    # 金叉趋势增强仓建议仓位4万(原趋势仓2万放大, 国际强可再加; 仍是低频大机会)
# ---- v23(12-06 11:10) 国际大涨加速器: 解决"金叉多抓窗口里上涨踏空" ----
# 验证(报告"国际领先性验证"章节): 国际昨夜涨->国内次日兑现, lag=1相关0.474(无未来函数)。
# 国际昨夜涨>=2% -> 国内次日开盘买收盘卖: 71笔胜率59%均+0.49%(扣2.8成本); 金叉期55笔均+0.587%、
#   近年2023+金叉期36笔均+0.925%/胜率72%; 而死叉期仅15笔均+0.162%(打平)。去极值剔5笔仍+0.167%, 随机对照第100百分位。
# → 只在"金叉期 + 国际昨夜涨>=2%"时提示加速追入趋势增强仓; 死叉期一律不用(追涨送钱)。同一国际K线日只提醒一次。
V23_INTL_BOOST = 2.0        # 国际昨夜涨幅>=2% 才触发加速器(低于此无正期望)
DAY_START, DAY_END = 5, 22  # 日间: [5:00, 22:00)
QUIET_START, QUIET_END = 23, 5  # 深夜窗口 [23:00, 次日5:00): 监测照常, 仅静默"不紧急"的策略类消息; 大事(越限/补仓/止盈/高位回落/盘中大变动)照发
BASE = os.path.dirname(os.path.abspath(__file__))
LOG_FILE = os.path.join(BASE, "gold_monitor.log")
STATE_FILE = os.path.join(BASE, "gold_state.json")
CA = "/etc/ssl/certs/ca-certificates.crt" if os.path.exists("/etc/ssl/certs/ca-certificates.crt") else True
TIMEOUT = 15
RESET_GAP = 3.0  # 档位提醒重置的幅度

def log(msg):
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}\n"
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass
    print(line, end="", flush=True)  # 同步到stdout(GitHub Actions日志可查)

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

def save_state(st):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False)
    except Exception:
        pass

GH_REPO = "haxsf/gold-monitor"

def _gh_token():
    """token 只从环境变量或本地凭据文件读取, 绝不写进代码(避免被 GitHub secret 扫描拦截)"""
    t = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if t:
        return t
    try:
        with open(os.path.join(BASE, ".gh_token"), encoding="utf-8") as f:
            return f.read().strip() or None
    except Exception:
        return None

def sync_state_to_github(st):
    """本地有推送后, 把状态推到仓库, 供云端读取复用以避免"两边各报一次"。
    失败静默(不影响监测); 云端自身不执行。"""
    if os.environ.get("GITHUB_ACTIONS"):
        return
    token = _gh_token()
    if not token:
        return
    now = datetime.datetime.now()
    try:
        last = datetime.datetime.fromisoformat(st.get("_sync", "2000-01-01T00:00:00"))
    except Exception:
        last = datetime.datetime(2000, 1, 1)
    if (now - last).total_seconds() < 300:
        return
    try:
        u = f"https://api.github.com/repos/{GH_REPO}/contents/gold_state.json"
        h = {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"}
        r = requests.get(u, headers=h, timeout=10, verify=CA)
        payload = {k: v for k, v in st.items() if k != "_sync"}
        body = {"message": "state: sync from sandbox",
                "content": base64.b64encode(json.dumps(payload, ensure_ascii=False).encode()).decode()}
        if r.status_code == 200:
            body["sha"] = r.json().get("sha")
        p = requests.put(u, headers=h, json=body, timeout=15, verify=CA)
        if p.status_code in (200, 201):
            st["_sync"] = now.isoformat(timespec="seconds")
            save_state(st)
    except Exception:
        pass

def get_spot_conv():
    """伦敦金(现货XAU)折算为元/克。返回 (折算价, meta)。国际盘时段用于接替T+D。"""
    headers = {"Referer": "https://finance.sina.com.cn"}
    try:
        r1 = requests.get("https://hq.sinajs.cn/list=hf_XAU", headers=headers, timeout=TIMEOUT, verify=CA)
        r1.encoding = "gbk"
        p1 = r1.text.split('"')[1].split(",")
        xau, prev_xau, hi, lo = float(p1[0]), float(p1[7]), float(p1[4]), float(p1[5])
        r2 = requests.get("https://hq.sinajs.cn/list=fx_susdcny", headers=headers, timeout=TIMEOUT, verify=CA)
        r2.encoding = "gbk"
        fx = float(r2.text.split('"')[1].split(",")[1])  # 买价; 旧版误取[9](文字字段)导致备源从未生效
        if xau <= 0 or fx <= 0:
            return None, None
        OZ = 31.1035
        meta = {"prev": round(prev_xau * fx / OZ, 2), "high": round(hi * fx / OZ, 2),
                "low": round(lo * fx / OZ, 2), "date": p1[12],
                # v12趋势判断用: 美元计价原始值 + 汇率 + 折算价
                "xau": xau, "xau_prev": prev_xau, "xau_high": hi, "xau_low": lo,
                "fx": fx, "conv": round(xau * fx / OZ, 2)}
        return round(xau * fx / OZ, 2), meta
    except Exception:
        return None, None

def get_gold_price(td_open=True, st=None):
    """获取金价。返回 (最新价, 来源, meta)。
    T+D撮合中→用Au(T+D); 非撮合(午休/收盘后/夜盘前/周一早)→用伦敦金折算+内盘溢价修正。"""
    headers = {"Referer": "https://finance.sina.com.cn"}
    if td_open:
        try:
            r = requests.get("https://hq.sinajs.cn/list=gds_AUTD", headers=headers, timeout=TIMEOUT, verify=CA)
            r.encoding = "gbk"
            p = r.text.split('"')[1].split(",")
            price = float(p[0])
            if price > 0:
                meta = {"prev": float(p[7]), "high": float(p[4]), "low": float(p[5]), "date": p[12]}
                if st is not None:  # 顺势更新内盘溢价(T+D - 伦敦金折算), 供非撮合时段校正
                    try:
                        conv, _ = get_spot_conv()
                        if conv:
                            prem = price - conv
                            if -8 <= prem <= 15:
                                old = st.get("premium")
                                st["premium"] = round(prem if old is None else 0.7 * old + 0.3 * prem, 2)
                    except Exception:
                        pass
                return price, "Au(T+D)", meta
        except Exception:
            pass
    conv, meta = get_spot_conv()
    if conv:
        prem = (st or {}).get("premium")
        if prem is None and st is not None:
            # 首次无溢价记录: 用 T+D 最后价反推(非撮合时段该价仍是最近成交价)
            try:
                r = requests.get("https://hq.sinajs.cn/list=gds_AUTD", headers=headers, timeout=TIMEOUT, verify=CA)
                r.encoding = "gbk"
                last = float(r.text.split('"')[1].split(",")[0])
                if last > 0 and -8 <= last - conv <= 15:
                    prem = last - conv
                    st["premium"] = round(prem, 2)
            except Exception:
                pass
        if prem is None:          # 兜底: 内盘对伦敦金长期溢价约3元/克, 避免价格明显失真
            prem = 3.0
            if st is not None:
                st["premium"] = prem
        prem = float(prem)
        return round(conv + prem, 2), f"伦敦金折算(含内盘溢价{prem:+.1f})", meta
    return None, None, None

def worker_alive(max_age=600):
    """检查Cloudflare Worker是否在线。
    优先打公开探针端点(无需凭据, GitHub Actions等无token环境也能用);
    失败再查KV心跳。True=在线→本地/Actions静默防重复推送; None=检查失败fail-open。"""
    try:
        r = requests.get("https://gold-monitor.haxsfgold.workers.dev/",
                         timeout=8, verify=CA)
        txt = (r.text or "").strip()
        if r.status_code == 200 and txt.split()[0] in ("OK", "CLOSED", "NO-PRICE", "SKIP"):
            return True
    except Exception:
        pass
    try:
        tok = open("/workspace/.cf_token").read().strip()
        r = requests.get(
            f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT}/storage/kv/namespaces/{CF_KV_NS}/values/state",
            headers={"Authorization": "Bearer " + tok}, timeout=8, verify=CA)
        if r.status_code != 200:
            return None
        hb = r.json().get("hb")  # "HH:MM" 北京时间
        if not hb:
            return None
        h, m = map(int, hb.split(":"))
        now = datetime.datetime.now()
        last = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if last > now:
            last -= datetime.timedelta(days=1)  # 跨零点
        return (now - last).total_seconds() <= max_age
    except Exception:
        return None

DEDUP_WIN = 1200  # 12-07: 5分钟太短(两通道15分钟间隔仍重复推), 放宽到20分钟覆盖兜底通道15分钟节拍

def _dedup_key(text):
    """与worker.js同口径的归一化key: 去掉数字/标点/空白后取前16字, 使两通道标题可对上"""
    base = text
    for p in ("金价提醒(云端):", "金价提醒(云端)", "金价提醒:", "金价提醒",
              "金价方案调整提醒", "金价区间调整提醒", "金价策略提醒:"):
        if base.startswith(p):
            base = base[len(p):]
            break
    return re.sub(r"[\d.,\s,:：()（）元克]", "", base)[:16]

def push_wechat(title, desp):
    """推送Server酱, 双层去重:
    ①本地即时去重(gold_state.json记录最近推送, 同key 15分钟内只发一次, 立即生效);
    ②跨通道去重(Cloudflare KV last_push, 防本地/云端重复, 与worker.js共用同一key口径)。
    检查失败时fail-open(照常推送), 保证提醒不因去重故障而丢。"""
    short = title[:32]
    now_ts = int(datetime.datetime.now().timestamp())
    key = _dedup_key(title)
    try:
        ls = json.load(open("/workspace/gold_state.json"))
        lp = ls.get("_last_push")
        if lp and now_ts - int(lp.get("t", 0)) < DEDUP_WIN and (
                lp.get("key") == key or lp.get("title") == short):
            return "dup"  # 本地窗口内已推过同一条 → 静默
    except Exception:
        pass
    try:
        tok = open("/workspace/.cf_token").read().strip()
        r = requests.get(
            f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT}/storage/kv/namespaces/{CF_KV_NS}/values/last_push",
            headers={"Authorization": "Bearer " + tok}, timeout=8, verify=CA)
        if r.status_code == 200:
            last = r.json()
            if now_ts - int(last.get("t", 0)) < DEDUP_WIN and (
                    last.get("key") == key or last.get("title") == short):
                return "dup"  # 其他通道窗口内已推过同一条 → 静默
    except Exception:
        pass
    r = requests.post(
        f"https://sctapi.ftqq.com/{SENDKEY}.send",
        data={"title": short, "desp": desp}, timeout=TIMEOUT, verify=CA)
    ok = r.json().get("code") == 0
    if ok:
        try:  # 写本地去重标记
            ls = json.load(open("/workspace/gold_state.json"))
            ls["_last_push"] = {"t": now_ts, "key": key, "title": short}
            json.dump(ls, open("/workspace/gold_state.json", "w"), ensure_ascii=False)
        except Exception:
            pass
        try:  # 写KV去重标记(供其他通道读取, key口径与worker.js一致)
            requests.put(
                f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT}/storage/kv/namespaces/{CF_KV_NS}/values/last_push",
                headers={"Authorization": "Bearer " + open("/workspace/.cf_token").read().strip()},
                data=json.dumps({"t": now_ts, "key": key, "title": short}), timeout=8, verify=CA)
        except Exception:
            pass
    return ok

def market_vol_state(st):
    """v19(12-06 10:10) 市场波动状态: 用近5日平均振幅判断趋稳/中间/动荡。
    依据18年日K验证: 短平快在动荡期扣成本后-2.44元/克(送钱), 趋稳期-0.42(最接近打平)。
    → 短平快只在'趋稳'窗口允许; 动荡/中间期停用。振幅数据来自st['closes'][].amp(系统已维护近10日),
    样本不足(<3日)时返回None=按保守处理(停用短平快)。无未来函数(只用已收盘日)。"""
    closes = st.get("closes", [])
    amps = [c.get("amp") for c in closes[-5:] if isinstance(c.get("amp"), (int, float))]
    if len(amps) < 3:
        return {"regime": "未知", "avg": 0.0, "ok": False}
    avg = sum(amps) / len(amps)
    regime = "趋稳" if avg < V19_AMP_CALM else ("动荡" if avg >= V19_AMP_TURB else "中间")
    return {"regime": regime, "avg": round(avg, 2), "ok": True}

def push_mkt_to_kv(mkt):
    """v20: 把当天大盘方向写进CF KV独立key(mkt-dir), 供Worker短平快方向闸门读取。
    独立key避免与Worker自己的state互相覆盖。失败静默, 不影响本地监测。"""
    try:
        tok = open("/workspace/.cf_token").read().strip()
        requests.put(
            f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT}/storage/kv/namespaces/{CF_KV_NS}/values/mkt-dir",
            headers={"Authorization": "Bearer " + tok},
            data=json.dumps({"d": mkt.get("d"), "up": mkt.get("up"),
                             "ichg": mkt.get("ichg", 0), "kdate": mkt.get("kdate", "")}), timeout=8, verify=CA)
    except Exception:
        pass


def market_direction(st, now):
    """v18大钱线: 伦敦金日K双均线(MA50/MA200)判断大盘方向。10年回测金叉年化9.4%/回撤26%。
    每天更新一次(缓存state['mkt']), 仅金叉/死叉转变时返回提醒, 平时返回None。无未来函数。"""
    today = now.strftime("%Y-%m-%d")
    mkt = st.get("mkt") or {}
    if mkt.get("d") == today:
        return None, False  # 今天已更新过
    try:
        r = requests.get(
            "https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20t=/"
            "GlobalFuturesService.getGlobalFuturesDailyKLine?symbol=GC",
            timeout=12, verify=CA)
        m = re.search(r"\((.*)\)", r.text, re.S)
        data = json.loads(m.group(1)) if m else []
        cl = [float(x["close"]) for x in data if float(x.get("close", 0)) > 0]
        if len(cl) < MKT_SLOW + 2:
            return None, False
        ma_f = sum(cl[-MKT_FAST:]) / MKT_FAST
        ma_s = sum(cl[-MKT_SLOW:]) / MKT_SLOW
        # 前一日均线(判断金叉/死叉转变)
        pma_f = sum(cl[-MKT_FAST - 1:-1]) / MKT_FAST
        pma_s = sum(cl[-MKT_SLOW - 1:-1]) / MKT_SLOW
        up = ma_f > ma_s
        was_up = mkt.get("up")
        # 12-07: 均线距离(金叉临近预警用), gap=-8.9表示MA50低于MA200 8.9%
        gap = round((ma_f - ma_s) / ma_s * 100, 1)
        # v23: 国际昨夜涨幅(最新一根相对前一根收盘), 供加速器判断; 复用cl零额外请求
        intl_chg = (cl[-1] / cl[-2] - 1) * 100 if len(cl) >= 2 else 0.0
        new = {"d": today, "up": up, "maf": round(ma_f, 1), "mas": round(ma_s, 1),
               "last": round(cl[-1], 1), "kdate": data[-1].get("date", ""),
               "ichg": round(intl_chg, 2), "gap": gap}  # v23: 国际昨夜涨幅%; gap=均线距离
        st["mkt"] = new
        push_mkt_to_kv(new)  # v20: 同步到KV供Worker方向闸门读取
        if was_up is None:  # 首次建立基线, 不推送
            return None, True
        if up != was_up:  # 方向转变
            if up:
                # v22: 金叉=全年最宝贵的"多抓"窗口, 建立趋势持仓跟踪(基准价由主循环用国内价补记)
                st["goldpos"] = {"d": today, "up": True, "base": None, "peak": None, "note": "金叉建仓"}
                return (f"🌍大盘方向转多(金叉)·🎯多抓窗口开启: 伦敦金MA{MKT_FAST}({ma_f:.0f})上穿MA{MKT_SLOW}({ma_s:.0f})。"
                        f"**这是全年最宝贵的大机会——历史回测金叉建仓持有到死叉, 全周期10笔均+63.7元/克、近5年2笔均+234元/克, "
                        f"是所有策略里唯一稳健的正期望。**操作: 现在建趋势增强仓(可用趋势仓额度放大到4万, 国际趋势强可再加), "
                        f"建仓后耐心持有, **不要+8就跑**, 让利润奔跑; 落袋看两个信号: 大盘转死叉 或 从持仓最高价回落{V22_TRAIL:g}%(移动止盈)。"
                        f"注意: 18年仅约10次机会(平均1.8年一次), 样本有限, 要能扛住中途回撤, 别重仓赌。恐慌抄底(较MA200深跌{V19_PANIC_MA_PCT:g}%)另算极端档", True)
            else:
                # v22: 死叉=趋势持仓落袋信号
                gp = st.get("goldpos") or {}
                had = gp.get("up") and gp.get("base")
                st["goldpos"] = {"d": today, "up": False, "base": None, "peak": None, "note": "死叉空仓"}
                msg = (f"🌍大盘方向转空(死叉): 伦敦金MA{MKT_FAST}({ma_f:.0f})下穿MA{MKT_SLOW}({ma_s:.0f})。"
                       f"**大钱线(2026年此信号躲过10.7%跌幅)**: 上升趋势结束, 空仓观望, 勿抄底第一跳。"
                       f"等大盘重新转多(下次多抓窗口)。短平快主仓继续停用, 四档/备用金极端档保留")
                if had:
                    msg += (f"。🎯**趋势增强仓落袋**: 金叉持仓已随死叉结束, 按回测规则此刻平仓兑现(金叉→死叉持有是全周期唯一稳健正期望路径, "
                            f"均+63.7元/克), 别把利润又吐回去")
                return (msg, True)
        # 12-07新增: 金叉临近预警(死叉期且MA50距MA200不足2%), 每天最多一次, 提前把方案切到"待命"
        if not up and gap > -2.0 and mkt.get("near_d") != today:
            new["near_d"] = today
            st["mkt"] = new
            push_mkt_to_kv(new)
            return (f"🌍大盘接近金叉·多抓窗口临近: MA{MKT_FAST}({ma_f:.0f})距MA{MKT_SLOW}({ma_s:.0f})仅{abs(gap):.1f}%。"
                    f"方案预调整(待命, 不动作): ①金叉确认即建趋势增强仓4万 ②国际大涨加速器(金叉+夜涨≥2%)进入戒备 "
                    f"③短线额度留足。金叉正式确认时另发专项推送", True)
        return None, True  # 方向未变, 仅更新缓存
    except Exception:
        import traceback; log("MKT-ERR "+traceback.format_exc().replace(chr(10)," | ")[:300])
        return None, False


def gold_position(st, price, now):
    """v22大钱线持仓跟踪: 金叉建仓后记录基准/最高价, 从最高价回落≥V22_TRAIL%提示移动止盈落袋。
    死叉平仓由market_direction处理。平时静默, 仅"移动止盈触发"低频推送一次, 落袋后清状态防重复。"""
    gp = st.get("goldpos") or {}
    if not (gp.get("up") and gp.get("d")):
        return None, False  # 空仓(死叉)或无持仓, 无事可做
    # 建仓基准价: 金叉当日由主循环首次补记(国内现货价)
    if gp.get("base") is None:
        gp["base"] = round(price, 2); gp["peak"] = round(price, 2)
        st["goldpos"] = gp
        return None, True  # 记录基准, 不推送
    # 更新持仓期最高价
    if price > gp.get("peak", 0):
        gp["peak"] = round(price, 2)
        st["goldpos"] = gp
        return None, True
    # 移动止盈: 从最高价回落≥20%
    peak = gp.get("peak", 0)
    if peak > 0 and price <= peak * (1 - V22_TRAIL / 100) and not gp.get("trailed"):
        gp["trailed"] = True
        gp["up"] = False  # 视为已落袋, 避免重复推送
        st["goldpos"] = gp
        return (f"🎯趋势增强仓·移动止盈落袋: 金叉建仓后最高{peak:g}(基准{gp['base']:g}), 现价{price:g}较最高回落"
                f"≥{V22_TRAIL:g}%。按回测规则(移动止盈20%全周期均+182元/克, 样本少)此刻平仓兑现, "
                f"剩余仓位等死叉信号或直接落袋, 别把利润吐回去", True)
    return None, False


def intl_boost(st, price, now):
    """v23国际大涨加速器: 解决"金叉多抓窗口里上涨踏空"。
    条件(全部满足才出手): ①大盘金叉(mkt.up=True) ②国际昨夜涨>=2% ③同一国际K线日(kdate)未提醒过。
    死叉期一律静默——回测死叉期追涨均+0.162%打平, 且上周五(死叉+高开低走)追入亏3.1%。
    触发后建/加趋势增强仓(goldpos), 同一kdate去重防重复推送。"""
    mkt = st.get("mkt") or {}
    if not mkt.get("up"):  # 死叉期绝不出手(追涨送钱)
        return None, False
    ichg = mkt.get("ichg") or 0.0
    if ichg < V23_INTL_BOOST:  # 国际昨夜涨幅不够
        return None, False
    kdate = mkt.get("kdate", "")
    boost = st.get("boost") or {}
    if boost.get("kdate") == kdate:  # 同一国际K线日已提醒过, 防重复
        return None, False
    st["boost"] = {"kdate": kdate, "ichg": ichg, "d": now.strftime("%Y-%m-%d")}
    # 建立趋势增强仓跟踪(若金叉转变时已建则复用; 这里确保有基准)
    gp = st.get("goldpos") or {}
    if not (gp.get("up") and gp.get("base")):
        st["goldpos"] = {"d": now.strftime("%Y-%m-%d"), "up": True,
                         "base": round(price, 2), "peak": round(price, 2), "note": "国际大涨加速追入"}
    return (f"🚀国际大涨加速·追入趋势增强仓: 国际昨夜涨{ichg:.2f}%(=国际日K{kdate}收盘), "
            f"无未来函数回测(国际昨夜涨→国内次日兑现, lag=1相关0.474): 国际涨≥2%时国内次日开盘买收盘卖71笔胜率59%均+0.49%(扣2.8成本), "
            f"**金叉期更强(55笔均+0.587%, 近年2023+达+0.925%/胜率72%)**——正好是当前多抓窗口。"
            f"操作: 今日开盘顺势追入趋势增强仓(约{V22_TREND_CASH/10000:g}万, 国际趋势强可再加), "
            f"建仓后耐心持有, 不要+8就跑; 落袋看死叉或从最高价回落{V22_TRAIL:g}%。"
            f"注: 同一国际K线日只提醒一次; 死叉期不用此信号(追涨打平/送钱)", True)


def v12_signals(price, meta, st, now):
    """v12(12-05)趋势双向+盘中调整: 国际先行国内跟随, 涨吃进/跌抛出/盘中随形势调整。
    返回 (extras列表, changed)。所有信号带去重状态与每日上限, 防轰炸。"""
    if not meta or not meta.get("xau_prev") or not meta.get("conv"):
        return [], False
    v = st.get("v12") or {}
    today = now.strftime("%Y-%m-%d")
    if v.get("d") != today:
        v = {"d": today, "day_cnt": 0}  # 换日仅重置计数, 趋势确认状态按日期字段保留
    # 12-07修正: 行情日期不是今天/昨天(如周一开盘前拿到的是周五收盘数据)→休市旧数据,
    # 盘中信号全部静默, 防止把上周五行情当"盘中形势变化"重复推送(06:00/06:15两连推教训)
    qd = str(meta.get("date", "") or "")
    yday = (now - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    if qd and qd not in (today, yday):
        return [], False
    xau, xp, xh = meta["xau"], meta["xau_prev"], meta.get("xau_high", meta["xau"])
    conv = meta["conv"]
    chg_pct = (xau - xp) / xp * 100.0          # 国际日涨跌%
    prem = price - conv                         # 内盘溢价(负=折价)
    extras, changed = [], False

    # ① 趋势启动确认: 国际涨≥2%且站日内高位附近 → 提示关注吃进机会(一次性/日)
    if chg_pct >= V12_TREND_UP_PCT and xau >= xh * 0.998 and v.get("trend_up_d") != today:
        v["trend_up_d"] = today
        extras.append(f"📈国际趋势启动: 伦敦金日涨{chg_pct:.1f}%({xp:.0f}→{xau:.0f})站稳日内高位。"
                      f"国内跟涨在即(现{price:g}/折价{prem:+.1f}元), 关注回调企稳吃进机会, 勿追第一跳")
        changed = True

    # ②v17(12-06 09:35) 机会识别重构: 回测(11-30~12-05逐根5分K)证明 v16的MA5重心档整周0次机会=失败,
    #   真正有效的是"日内高点回落"(5/6天有机会)。故废除MA5静态线, 机会统一锚定日内高点回落:
    #   大回落(≥12元)→ 趋势仓2万; 国际趋势启动叠加→ 再加2万(合计4万)。小回落(7元)→ 短平快3万(见下方主循环)。
    #   止损用"收盘价确认"(非瞬时刺穿), 宽度5元——回测7/5/8组合在收盘确认下最优(打平, 瞬时止损则-2/克)。
    dh2 = (st.get("dhigh") or {}).get("h") or price
    deep_drop = dh2 - price
    if deep_drop >= V17_TREND_DIP and HOLDINGS == 0 and v.get("deep_d") != today:
        v["deep_d"] = today
        extras.append(f"🎯趋势仓2万·接货指令(大回落): 较今日高{dh2:g}已回落{deep_drop:.1f}元(≥{V17_TREND_DIP:g}), "
                      f"国际{'趋势向上' if v.get('trend_up_d')==today else '方向待定'}。\n"
                      f"①接: {price-V17_STOP:g}~{price:g}区间分批买入2万(约{20000/price:.0f}克), 现价{price:g}\n"
                      f"②拿: 不设固定卖价——收盘价不破止损位就拿着; 若国际趋势启动(📈推送)可继续持有看反弹\n"
                      f"③认错: 今日收盘<{price-V17_STOP:g} → 次日开盘全部卖出(盘中刺穿不算)\n"
                      f"④限: 接完这2万今天不再加仓; 国际日内跌≥2%当日先减半")
        changed = True
    if price >= dh2 - 1 and v.get("deep_d"):
        v.pop("deep_d", None); changed = True  # 反弹回日高→重新武装

    # ③ 趋势转跌: 国际跌≥2% → 持仓当日减仓/清仓; 空仓则提示勿抄底(一次性/日)
    if chg_pct <= -V12_TREND_DN_PCT and v.get("trend_dn_d") != today:
        v["trend_dn_d"] = today
        if HOLDINGS > 0:
            extras.append(f"⚠️国际趋势转跌: 伦敦金日跌{abs(chg_pct):.1f}%({xp:.0f}→{xau:.0f})。"
                          f"当日减仓/清仓, 不许犹豫(12-04犹豫税教训)")
        else:
            extras.append(f"⚠️国际急跌: 伦敦金日跌{abs(chg_pct):.1f}%, 空仓勿抄底第一跳, 等企稳按四档接")
        changed = True

    # ③b 持仓回撤≥5元 → 减仓保利润(与持仓状态联动, 一次性/日)
    if HOLDINGS > 0:
        pbh = (st.get("pullback") or {}).get("high") or 0
        if pbh and (pbh - price) >= 5 and v.get("drawdown_d") != today:
            v["drawdown_d"] = today
            extras.append(f"⚠️趋势回撤: 自高点{pbh:g}回落{pbh-price:.1f}元, 减仓保住利润")
            changed = True

    # ④ 盘中调整: 国际急变≥1.5% / 振幅异常≥4% / 内外价差>5元 → 建议随形势调整方案(每日≤3条)
    suggest = []
    if abs(chg_pct) >= V12_SWING_PCT:
        suggest.append(f"国际盘中{'涨' if chg_pct>0 else '跌'}{abs(chg_pct):.1f}%")
    if meta.get("xau_low"):
        amp = (xh - meta["xau_low"]) / xp * 100.0
        if amp >= 4.0:
            suggest.append(f"日内振幅{amp:.1f}%超常")
    if abs(prem) > 5:
        suggest.append(f"内外价差{prem:+.1f}元(国内{'折价' if prem<0 else '溢价'}异常)")
    if suggest and v.get("day_cnt", 0) < V12_DAY_LIMIT and v.get("last_suggest") != "|".join(suggest):
        v["day_cnt"] = v.get("day_cnt", 0) + 1
        v["last_suggest"] = "|".join(suggest)
        extras.append(f"📊盘中形势变化: {'、'.join(suggest)}。建议按国际方向动态调整今日接位/仓位, "
                      f"不守死方案(今日第{v['day_cnt']}次调整提示)")
        changed = True

    st["v12"] = v
    return extras, changed

def build_advisory(price, meta, st, quiet=False):
    """根据当日振幅、盘中变动与近几日走势，生成策略调整提示。
    提醒次数不设上限：同一交易日内出现"新的重大变动"会再次提醒——
    ①振幅再扩大 >= 1 个百分点；②趋势累计涨跌再扩大 >= 1 个百分点或方向反转；
    ③自上次提醒后价格再变动 >= 1%。小波动则静默。
    quiet=True(深夜窗口): 仅保留"盘中大变动"(可能需要尽快处理), 波动/趋势等不紧急提示不发。"""
    if not meta or not meta.get("prev"):
        return None
    qdate = str(meta.get("date", ""))
    notes = st.get("notes", {})
    if notes.get("date") != qdate:
        # 换日重置振幅与盘中基准价, 但保留趋势记忆(避免持续趋势每天重复提醒)
        notes = {"date": qdate, "vol_amp": 0.0, "last_price": price,
                 "trend_dir": notes.get("trend_dir", ""), "trend_cum": notes.get("trend_cum", 0.0)}
        st["notes"] = notes

    closes = st.get("closes", [])
    amp = (meta["high"] - meta["low"]) / meta["prev"] * 100
    if not closes or closes[-1]["d"] != qdate:
        closes.append({"d": qdate, "c": price, "amp": round(amp, 2)})
        st["closes"] = closes[-10:]
    else:
        closes[-1]["c"] = price          # 当日最新价(近似收盘价, 供趋势/区间计算)
        closes[-1]["amp"] = round(amp, 2)

    # 1) 波动加剧: 当日振幅 >= 3%; 振幅较上次已提醒水平再扩大 >= 1 个百分点 → 再次提醒
    vol_msg = None
    if amp >= 3.0 and amp - notes.get("vol_amp", 0.0) >= 1.0:
        notes["vol_amp"] = amp
        vol_msg = f"今日振幅{amp:.1f}%，波动大。操作：暂停补仓，持仓观望，守住上下限再动。"

    # 2) 趋势转变: 近3个交易日同方向且累计 >= 1.5%; 方向反转或累计再扩大 >= 1 个百分点 → 再次提醒
    trend_msg = None
    if len(closes) >= 4:
        chg = [(closes[i]["c"] / closes[i-1]["c"] - 1) * 100
               for i in range(len(closes) - 3, len(closes))]
        s = sum(chg)
        if all(c > 0.2 for c in chg) and s >= 1.5:
            if notes.get("trend_dir") != "up" or s - notes.get("trend_cum", 0.0) >= 1.0:
                notes["trend_dir"], notes["trend_cum"] = "up", s
                trend_msg = (f"近3日连涨{s:.1f}%，趋势向上。操作：不追高；"
                             "突破795站稳后回踩795~798买2万；到803减1/3。")
        elif all(c < -0.2 for c in chg) and s <= -1.5:
            if notes.get("trend_dir") != "down" or notes.get("trend_cum", 0.0) - s >= 1.0:
                notes["trend_dir"], notes["trend_cum"] = "down", s
                trend_msg = (f"近3日连跌{s:.1f}%，趋势向下。操作："
                             "暂无补仓弹药(11-30已774补5万)；跌破750考虑减仓1/3；反弹过782.6减仓保本。")
        elif notes.get("trend_dir"):
            # 趋势信号消失 → 重置, 下次新趋势形成时立即提醒
            notes["trend_dir"], notes["trend_cum"] = "", 0.0

    # 3) 盘中大变动: 自上次策略提醒后价格再变动 >= 1% → 再次提醒（不限次数）
    #    空仓时大涨类不报(无仓可兑现, 且易勾起追高); 大跌类照报(接近买入区)
    big_msg = None
    lp = notes.get("last_price")
    if lp and lp > 0 and abs(price - lp) / lp * 100 >= 1.0:
        pct = (price - lp) / lp * 100
        notes["last_price"] = price
        if pct < 0 or HOLDINGS > 0:
            big_msg = (f"金价快速{'涨' if pct > 0 else '跌'}{abs(pct):.1f}%（{lp:g}→{price:g}）。"
                       "操作：先观察30分钟再动；跌看补仓档，涨看上限/止盈。")

    if quiet:
        vol_msg = trend_msg = None  # 深夜: 波动/趋势属非紧急信息, 静默
    msgs = [m for m in (vol_msg, trend_msg, big_msg) if m]
    if msgs:
        return "；".join(msgs)
    return None

def dynamic_limits(st, price):
    """12-02 13:37 改造: 越限上下限不再写死, 按实际行情自适应计算。
    取此前5个交易日的收盘区间(不含今日实时价, 避免阈值随价格漂移), 外扩缓冲:
    上限 = 近期高点 + max(3元, 0.8%); 下限 = 近期低点 - max(3元, 0.8%)。
    区间窄于6元时人为放宽到±3元, 保证有基本宽度。历史不足2天回退静态默认。"""
    closes = [c["c"] for c in st.get("closes", []) if c.get("c")]
    prev_days = closes[:-1] if len(closes) > 1 else closes
    if len(prev_days) >= 2:
        buf = max(3.0, price * 0.008)
        hi, lo = max(prev_days[-5:]), min(prev_days[-5:])
        if hi - lo < 8:  # 参考日较少/区间窄时放宽, 避免越限线贴脸
            mid = (hi + lo) / 2
            hi, lo = mid + 4, mid - 4
        return round(hi + buf, 1), round(lo - buf, 1)
    return HIGH_LIMIT, LOW_DAY

def compute_ranges(st, price):
    """根据近3日趋势与平均振幅, 在行情自适应基线上微调监测区间。
    规则: 趋势上行→上限/止盈上移5元, 补仓档上移6元; 趋势下行→下限下移5元, 补仓档下移6元;
    近3日平均振幅>=2.5%(高波动)→上下限外扩5元, 补仓档再下移3元(等更好价格)。
    返回 (有效区间dict, 区间调整通知或None)。区间变化时通知会推送一次。"""
    closes = st.get("closes", [])
    trend, s = "", 0.0
    if len(closes) >= 4:
        chg = [(closes[i]["c"] / closes[i-1]["c"] - 1) * 100
               for i in range(len(closes) - 3, len(closes))]
        s = sum(chg)
        if all(c > 0.2 for c in chg) and s >= 1.5:
            trend = "up"
        elif all(c < -0.2 for c in chg) and s <= -1.5:
            trend = "down"
    amps = [c.get("amp") for c in closes[-3:] if c.get("amp") is not None]
    avg_amp = sum(amps) / len(amps) if amps else 0.0
    high_vol = len(amps) >= 2 and avg_amp >= 2.5

    d_up = 5.0 if trend == "up" else 0.0
    d_down = 5.0 if trend == "down" else 0.0
    d_vol = 5.0 if high_vol else 0.0
    tier_shift = (-6.0 if trend == "down" else 6.0 if trend == "up" else 0.0) \
                 + (-3.0 if high_vol else 0.0)

    base_high, base_low = dynamic_limits(st, price)
    eff = {
        "high": round(base_high + d_up + d_vol, 1),
        "low_day": round(base_low - d_down - d_vol, 1),
        "low_night": round(base_low - 10.0 - d_down - d_vol, 1),
        "tiers": [round(t + tier_shift, 1) for t in BUY_TIERS],
        "tp": round(base_high + 5.0 + d_up, 1),  # 止盈参考同步随行情走
    }
    regime = (trend or "flat") + ("+highvol" if high_vol else "")

    notice = None
    if st.get("regime") and regime != st["regime"] and (trend or high_vol):
        # 仅在形成明确的新状态(趋势/高波动)时通知; 回归平静(基准区间)则静默重置
        reasons = []
        if trend == "up":
            reasons.append(f"近3个交易日累计上涨{s:+.1f}%，趋势转强")
        elif trend == "down":
            reasons.append(f"近3个交易日累计下跌{s:+.1f}%，趋势转弱")
        if high_vol:
            reasons.append(f"近3日平均振幅{avg_amp:.1f}%，波动放大")
        tiers_txt = "/".join(f"{t:g}" for t in eff["tiers"])
        notice = (f"监测区间已自适应调整（{'；'.join(reasons)}）。新区间: "
                  f"上限 {eff['high']:g}、日间下限 {eff['low_day']:g}、晚间下限 {eff['low_night']:g}、"
                  f"补仓档 {tiers_txt}、止盈参考 {eff['tp']:g}。")
    # 行情自适应导致的区间漂移(>=3元)也要告知, 让用户知道"线"在哪里
    lim_old = st.get("limits_last") or {}
    if not notice and lim_old and (abs(eff["high"] - lim_old.get("high", eff["high"])) >= 3
                                   or abs(eff["low_day"] - lim_old.get("low_day", eff["low_day"])) >= 3):
        notice = (f"越限区间已随行情自动更新: 上限 {eff['high']:g}、日间下限 {eff['low_day']:g}、"
                  f"晚间下限 {eff['low_night']:g}、止盈参考 {eff['tp']:g}。")
    st["limits_last"] = {"high": eff["high"], "low_day": eff["low_day"]}
    st["regime"] = regime
    return eff, notice

def calc_est(price, action):
    """返回本次机会的理论毛利数字(元)。卖出类以保本价测算。"""
    fee_rt = 2 * FEE_ONE_WAY  # 往返总成本≈2.8元/克(报价已含费用, 双边价差)
    if action.startswith("buy") and action[3:].isdigit():
        lvl = float(action[3:])
        amt = TIER_CASH.get(lvl) or (min(TIER_CASH.values()) if TIER_CASH else 20000.0)
        target = 795.0
        return max(0.0, (target - price - fee_rt) * amt / price)
    if action == "buyback":
        return max(0.0, (790.0 - price - fee_rt) * 30000.0 / price)
    if action in ("sell", "tp", "pullback", "highlimit"):
        return max(0.0, (price - FEE_ONE_WAY - COST_BASIS) * HOLDINGS)
    return 0.0

def gain_estimate(price, action):
    """估算本次机会的期望收益，服务'月赚8000'目标。均为理论值, 未确认成交。"""
    est = calc_est(price, action)
    fee_rt = 2 * FEE_ONE_WAY
    pct = est / MONTH_TARGET * 100
    if action.startswith("buy") and action[3:].isdigit():
        lvl = float(action[3:])
        amt = TIER_CASH.get(lvl) or (min(TIER_CASH.values()) if TIER_CASH else 20000.0)
        target = 795.0
        grams = amt / price
        per_g = target - price - fee_rt
        if per_g > 0:
            return (f"💰 收益测算：此处买入约{grams:.0f}克，若反弹到{target:g}兑现，"
                    f"每克净赚约{per_g:.1f}元，该笔毛利约{est:.0f}元（占月目标{pct:.0f}%）。")
        return "💰 收益测算：距目标位空间已被手续费吃掉，暂不构成建仓机会。"
    if action == "buyback":
        if est > 0:
            return (f"💰 收益测算：接回约{30000.0/price:.0f}克，若反弹到790兑现，"
                    f"毛利约{est:.0f}元（占月目标{pct:.0f}%）。")
        return "💰 收益测算：接回空间不足，谨慎。"
    if action in ("sell", "tp", "pullback", "highlimit"):
        per_g = price - FEE_ONE_WAY - COST_BASIS
        if per_g > 0 and HOLDINGS > 0:
            return (f"💰 收益测算：现价卖出{HOLDINGS:.1f}克(成本{COST_BASIS:g})，每克净赚约{per_g:.1f}元，"
                    f"兑现毛利约{est:.0f}元（占月目标{pct:.0f}%）。")
        return ""  # 低于保本或空仓, 不作收益测算展示(提醒本身仍保留)
    return ""

def month_progress(st, price, action, est):
    """记录当月各机会的'机会价值'(同日同类取最大, 避免重复累加), 返回进度串。
       注意: 这是系统捕捉到的理论机会价值, 非用户实际成交收益。"""
    ym = datetime.datetime.now().strftime("%Y-%m")
    m = st.get("month", {})
    if m.get("ym") != ym:
        m = {"ym": ym, "ops": {}}  # 月初清零
    day = datetime.datetime.now().strftime("%m-%d")
    key = f"{day}_{action}"
    m["ops"][key] = max(m["ops"].get(key, 0.0), round(est, 1))
    st["month"] = m
    total = sum(m["ops"].values())
    n = len(m["ops"])
    pct = min(100.0, total / MONTH_TARGET * 100)
    return (f"📅 本月机会账：{n}笔，机会价值约 {total:.0f} 元 / 目标 {MONTH_TARGET:.0f}"
            f"（{pct:.0f}%）。此为理论机会，非实际成交收益。")

def month_status(st):
    """只读：返回当前月度账本进度串(不新增记录)。"""
    m = st.get("month", {})
    total = sum(m.get("ops", {}).values())
    n = len(m.get("ops", {}))
    pct = min(100.0, total / MONTH_TARGET * 100)
    txt = (f"📅 本月机会账：{n}笔，机会价值约 {total:.0f} 元 / 目标 {MONTH_TARGET:.0f}"
           f"（{pct:.0f}%）。此为理论机会，非实际成交收益。")
    if "realized" in m:
        r = m["realized"]
        txt += f"\n\n💼 本月实际盈亏：{r:+.0f} 元（真实成交）。"
    return txt

def current_plan():
    """当前作战方案快照(12-02 12:09 定稿; 越限/止盈随行情自适应, 不进方案指纹)。"""
    return {
        "holdings": HOLDINGS, "cost": COST_BASIS, "breakeven": BREAKEVEN,
        "tiers": {f"{k:g}": v for k, v in sorted(TIER_CASH.items(), reverse=True)},
        "cash": SPECIAL_CASH, "short_tp": SHORT_TP,
    }

def verify_plan(st):
    """每轮监测生成并校验作战方案(12-02 12:09 新增需求)。
    ① 一致性校验: 补仓档位与资金映射一一对应; 弹药合计=专用资金; 档位应低于短线止盈位;
    ② 变更检测: 方案指纹与上轮不同(手动调参/档位改动) → 记录新方案并返回变更通知(推送一次)。
    返回 (通知文案或None, 是否发现不一致)。"""
    plan = current_plan()
    problems = []
    if set(BUY_TIERS) != set(TIER_CASH.keys()):
        problems.append(f"档位与资金映射不一致: BUY_TIERS={BUY_TIERS}, TIER_CASH={list(TIER_CASH.keys())}")
    total = sum(TIER_CASH.values())
    if abs(total - SPECIAL_CASH) > 1:
        problems.append(f"弹药合计{total:.0f} ≠ 专用资金{SPECIAL_CASH:.0f}")
    if SHORT_TP <= BREAKEVEN:
        problems.append(f"短线止盈位{SHORT_TP:g}未高于保本价{BREAKEVEN:g}")
    for lvl in BUY_TIERS:
        if lvl >= SHORT_TP:
            problems.append(f"补仓档{lvl:g}不低于短线位{SHORT_TP:g}, 逻辑异常")

    prev = st.get("plan")
    txt = None
    if prev != plan:
        tiers_txt = "、".join(f"{k}接{round(v/10000, 2):g}万" for k, v in plan["tiers"].items())
        head = "方案已更新" if prev else "方案校验通过(首次登记)"
        if problems:
            head = "⚠️方案校验发现问题"
        txt = (f"{head}：持仓{plan['holdings']:.2f}克@{plan['cost']:g}（保本{plan['breakeven']:g}）；"
               f"剩余弹药{plan['cash']/10000:.2f}万：{tiers_txt}；"
               f"短线止盈{plan['short_tp']:g}；越限/止盈参考随行情自适应。")
        if problems:
            txt += "问题: " + "；".join(problems)
        st["plan"] = plan
    return txt, bool(problems)

def fetch_klines(mode="td", premium=0.0):
    """回放用分钟线。mode=td→沪金主力5分钟线; mode=spot→伦敦金1分钟线(折算元/克)。
    统一返回 [(dt, high, low, close)]，单位元/克。"""
    try:
        if mode == "td":
            url = ("https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20t=/"
                   "InnerFuturesNewService.getFewMinLine?symbol=AU0&type=5")
            r = requests.get(url, headers={"Referer": "https://finance.sina.com.cn",
                                           "User-Agent": "Mozilla/5.0"}, timeout=TIMEOUT, verify=CA)
            txt = r.text
            i, j = txt.find("["), txt.rfind("]")
            if i < 0 or j < 0:
                return []
            out = []
            for k in json.loads(txt[i:j + 1]):
                try:
                    out.append((datetime.datetime.strptime(k["d"], "%Y-%m-%d %H:%M:%S"),
                                float(k["h"]), float(k["l"]), float(k["c"])))
                except Exception:
                    continue
            return out
        # ---- 伦敦金 ----
        url = ("https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20t=/"
               "GlobalFuturesService.getGlobalFuturesMinLine?symbol=XAU")
        r = requests.get(url, headers={"Referer": "https://finance.sina.com.cn",
                                       "User-Agent": "Mozilla/5.0"}, timeout=TIMEOUT, verify=CA)
        txt = r.text
        i, j = txt.find("["), txt.rfind("]")
        if i < 0 or j < 0:
            return []
        conv, _ = get_spot_conv()
        fx = None
        try:
            rr = requests.get("https://hq.sinajs.cn/list=fx_susdcny",
                              headers={"Referer": "https://finance.sina.com.cn"}, timeout=TIMEOUT, verify=CA)
            rr.encoding = "gbk"
            fx = float(rr.text.split('"')[1].split(",")[1])
        except Exception:
            return []
        out = []
        for row in json.loads(txt[i:j + 1]):
            try:
                dt = datetime.datetime.strptime(row[5], "%Y-%m-%d %H:%M:%S")
                p = round(float(row[1]) * fx / 31.1035 + premium, 2)
                out.append((dt, p, p, p))
            except Exception:
                continue
        return out
    except Exception:
        return []

def blind_spot_report(st, eff, low, is_day, in_quiet, price, now, td_open=True):
    """补报: 上次运行至今的盲区里是否出现过"该报未报"的触发点。返回(标题,正文)或None。"""
    last = st.get("last_run")
    if not last:
        return None  # 首次运行不补报(避免把一整天翻出来)
    try:
        last_dt = datetime.datetime.fromisoformat(last)
    except Exception:
        return None
    gap_min = (now - last_dt).total_seconds() / 60
    max_gap = 60 if in_quiet else 10 * 60  # 深夜只补最近断线(不翻半天前的旧机会); 白天最多回看10小时
    if gap_min < 8 or gap_min > max_gap:
        return None  # 正常间隔不补报; 过旧状态不翻旧账
    prem = float(st.get("premium") or 0.0)
    ks = fetch_klines("td" if td_open else "spot", prem)
    if not ks:
        return None
    events = []
    for dt, hi, lo, cl in ks:
        if dt <= last_dt or dt > now:
            continue
        hm = dt.strftime("%H:%M")
        if hi > eff["high"]:
            if hi >= eff["high"] and HOLDINGS > 0:
                events.append(("上限", f"{hm} 冲高{hi:g}, 破上限{eff['high']:g}(可卖出兑现)"))
        if lo < low:
            events.append(("下限", f"{hm} 探低{lo:g}, 破{('日间' if is_day else '晚间')}下限{low:g}(低位建仓机会)"))
        for lvl in eff["tiers"]:
            if lo <= lvl:
                events.append((f"补仓{lvl:g}", f"{hm} 触及补仓档{lvl:g}(最低{lo:g})"))
        if hi >= eff["tp"] and HOLDINGS > 0:
            events.append(("止盈", f"{hm} 触及止盈位{eff['tp']:g}(最高{hi:g})"))
        if hi >= SHORT_TP and HOLDINGS > 0:
            events.append(("短线", f"{hm} 触及短线位{SHORT_TP:g}(最高{hi:g}, 可高抛)"))
    if not events:
        return None
    seen, uniq = set(), []
    for kind, desc in events:
        if kind in seen:
            continue
        seen.add(kind)
        uniq.append(desc)
    hi_all = max((k[1] for k in ks if last_dt < k[0] <= now), default=price)
    lo_all = min((k[2] for k in ks if last_dt < k[0] <= now), default=price)
    mins = int(round(gap_min))
    title = f"补报:监测中断{mins}分钟,{len(uniq)}个触发点"
    desp = (f"**⚠️ 监测中断补报**\n\n上次监测 `{last_dt.strftime('%m-%d %H:%M')}` → "
            f"现在 `{now.strftime('%H:%M')}`，共 **{mins} 分钟**未检查（沙箱休眠/云端限流）。\n\n"
            "**期间该报未报的触发点（已过时，仅告知，不必追）：**\n\n" + "\n\n".join(f"- {d}" for d in uniq) +
            f"\n\n---\n\n期间区间 {lo_all:g} ~ {hi_all:g}，当前 {price:g} 元/克。\n\n"
            + ("> 补报数据取沪金主力5分钟线，与 Au(T+D) 价差约 0.1~0.3 元/克，仅用于判断触没触及档位。"
               if td_open else
               f"> 补报取伦敦金折算（含内盘溢价{prem:+.1f}元/克），与 Au(T+D) 可能有零星价差，仅用于判断触没触及档位。"))
    return title, desp

# 监测窗口按国际盘(伦敦金/COMEX): 周一 06:00 开盘 → 周六 06:00 收盘(北京时间, 冬令时口径, 含覆盖)
# 国内 T+D 撮合时段见 td_trading(); 窗口内非撮合时段自动切伦敦金折算, 保证国际异动也能抓到
def market_open(dt):
    wd, t = dt.weekday(), dt.hour * 60 + dt.minute
    if wd == 6:            # 周日: 国际盘全休
        return False
    if wd == 5:            # 周六: 06:00 前仍在(周五夜盘延续), 之后休
        return t < 360
    if wd == 0:            # 周一: 06:00 前休(国际盘周一早6点开)
        return t >= 360
    return True            # 周二~周五全天

def td_trading(dt):
    """国内 Au(T+D) 撮合时段: 9:00-11:30 / 13:30-15:30 / 20:00-次日2:30(周六2:30止)"""
    wd, t = dt.weekday(), dt.hour * 60 + dt.minute
    if wd == 6:
        return False
    if wd == 5:
        return t < 150
    if wd == 0:
        return t >= 540 and ((540 <= t < 690) or (810 <= t < 930) or t >= 1200)
    if t < 150:
        return True        # 前一日夜盘延续
    return (540 <= t < 690) or (810 <= t < 930) or t >= 1200

def main():
    test = "--test" in sys.argv
    now = datetime.datetime.now()
    is_day = DAY_START <= now.hour < DAY_END
    period = "日间" if is_day else "晚间"

    if test:
        ok = push_wechat("金价监测·通道测试", "✅ 推送通道正常")
        log(f"TEST push {'OK' if ok else 'FAILED'}")
        print("test push:", "OK" if ok else "FAILED")
        return

    # ---- 休市/日内小休: 不取价、不判断、不补报(没有成交, 判断无意义且会污染补报) ----
    st0 = load_state()
    if not market_open(now):
        if now.minute < 3:  # 每小时只记一条, 避免刷屏
            wk = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"][now.weekday()]
            log(f"CLOSED (休市) {wk} {now.strftime('%H:%M')}")
        st0["last_run"] = now.isoformat(timespec="seconds")
        save_state(st0)
        return


    td_open = td_trading(now)   # T+D撮合中→内盘价; 否则(午休/收盘后/夜盘前/周一早)→伦敦金折算
    price, source, meta = get_gold_price(td_open, st0)
    if price is None:
        log("SILENT (price unavailable)")
        return

    st = st0

    # ---- 深夜窗口判定: 监测照常, 仅影响消息类型 ----
    in_quiet = (now.hour >= QUIET_START or now.hour < QUIET_END)

    # ---- 波动/趋势自适应策略提示（大变动再提醒, 小波动静默; 深夜仅保留盘中大变动） ----
    advisory = build_advisory(price, meta, st, quiet=in_quiet)

    # ---- 自愈哨兵(每轮3分钟): Worker心跳停滞时本地接管+自动重部署, 每小时最多一次 ----
    # 放在所有提前return之前, 确保静默轮也能巡检(12-04 Worker卡死3小时教训)
    # 背景: 12-04 Worker因外部请求无超时+CF平台故障卡死3小时, 云端巡检任务写不到本地日志不可靠
    if worker_alive() is not True:
        sh = st.get("selfheal") or {"t": 0}
        if _time.time() - sh.get("t", 0) > 3600 and os.path.exists("/workspace/.cf_token"):
            sh["t"] = _time.time()
            st["selfheal"] = sh
            save_state(st)
            try:
                import subprocess as _sp
                tok = open("/workspace/.cf_token").read().strip()
                r = _sp.run([sys.executable, "/workspace/deploy_cf.py", tok, CF_ACCOUNT],
                            capture_output=True, text=True, timeout=180)
                ok = "部署完成" in (r.stdout or "")
                msg = f"已自动重部署({'成功' if ok else '失败(CF平台异常)'}), 本地通道接管中"
            except Exception as e:
                msg = f"自动重部署异常: {str(e)[:60]}, 本地通道接管中"
            # 12-04 16:46 用户指示: 自愈/Worker故障属技术运维信息, 静默(只写日志), 不推微信打扰
            log(f"SELF-HEAL worker异常, {msg} (静默:仅日志,本地接管中)")

    # ---- 区间自适应: 根据近3日趋势/振幅动态调整监测区间 ----
    eff, notice = compute_ranges(st, price)
    if in_quiet:
        notice = None  # 区间调整属配置类信息, 深夜不推送
    low = eff["low_day"] if is_day else eff["low_night"]

    # ---- 方案校验: 每轮生成并核对作战方案, 方案变更/不一致时推送 ----
    try:
        plan_msg, plan_bad = verify_plan(st)
    except Exception:
        plan_msg, plan_bad = None, False
        log("PLAN-CHECK-ERR " + traceback.format_exc().replace("\n", " | "))
    if plan_msg:
        log(f"PLAN-CHECK {'BAD' if plan_bad else 'CHANGED'} :: {plan_msg[:80]}")

    # ---- 盲区补报: 上次监测至今, 期间若有该报未报的触发点, 补发一条(解决休眠/限流漏报) ----
    try:
        rep = blind_spot_report(st, eff, low, is_day, in_quiet, price, now, td_open)
        if rep and worker_alive() is not True:  # Worker在线说明盲区期间云端已覆盖, 本地不重复补报
            ok2 = push_wechat(*rep)
            log(f"GAP-BACKFILL gap_price={price} push={ok2} :: {rep[0]}")
        elif rep:
            log(f"GAP-BACKFILL-SKIP (worker在线已覆盖) :: {rep[0]}")
    except Exception:
        log("GAP-BACKFILL-ERR " + traceback.format_exc().replace("\n", " | "))

    # 区间档位变化时, 重置档位/止盈的"已提醒"状态(在新档位重新生效)
    if st.get("tiers_cfg") != eff["tiers"]:
        st["tiers"] = {}
        st["tiers_cfg"] = eff["tiers"]
    if st.get("tp_cfg") != eff["tp"]:
        st["tp"] = False
        st["tp_cfg"] = eff["tp"]

    tiers = st.get("tiers", {})
    tp_done = st.get("tp", False)
    changed = False
    gains = []  # 本次触发的各机会收益测算(附到正文)

    # ---- 补仓档位: 跌破即提醒一次, 回升3元以上重置 ----
    extras = []
    tier_acts = ["buy774", "buy768", "buy762", "buy756"]  # 与 BUY_TIERS 顺序一一对应
    for i, lvl in enumerate(eff["tiers"]):
        key = str(int(lvl))
        if price <= lvl and not tiers.get(key):
            amt = TIER_CASH[min(TIER_CASH, key=lambda b: abs(b - lvl))]
            extras.append(f"🛡️崩盘保险档{lvl:g}已触及(极端深跌才到, 非常态机会), 建议买入约{amt/10000:g}万元")
            act = tier_acts[i] if i < len(tier_acts) else "buy768"
            gains.append(gain_estimate(price, act))
            month_progress(st, price, act, calc_est(price, act))
            tiers[key] = True
            changed = True
        elif price > lvl + RESET_GAP and tiers.get(key):
            tiers[key] = False
            changed = True

    # ---- 利润保护(仅持仓时生效; 空仓时这些"卖出提醒"无意义, 自动跳过) ----
    if HOLDINGS > 0:
        pb = st.get("pullback", {})
        # 只认"建仓后实际采样到的成交价新高", 不用行情接口的日高字段(meta.high含隔夜高点,
        # 会把昨夜809.33当今天802新仓的高点, 误报"利润回吐")
        if not pb.get("high"):
            pb = {"high": max(price, COST_BASIS), "done": False, "be_done": False}
        elif price > pb.get("high", 0):
            pb = {"high": price, "done": False, "be_done": False}  # 真·创新高 → 全部重新武装
        drop_pct = (pb["high"] - price) / pb["high"] * 100 if pb.get("high") else 0.0

        # ① 利润回吐: 曾冲上短线机会位, 现跌破保本价 → 提醒一次, 重新站上保本+3元才重置
        if pb.get("high", 0) >= SHORT_TP and price < BREAKEVEN and not pb.get("be_done"):
            extras.append(f"⚠️利润回吐: 曾冲高{pb['high']:g}, 现跌破保本价{BREAKEVEN:g}(现价{price:g}), "
                          "浮盈归零转亏, 考虑减仓保本/等更低接回")
            pb["be_done"] = True
            changed = True
        elif price > BREAKEVEN + RESET_GAP and pb.get("be_done"):
            pb["be_done"] = False
            changed = True

        # ② 高位回落: 回落>=1%且仍在保本之上 → 出仓提醒(与①互斥, 避免没利润时还说止盈)
        # ⓪ 硬止损(最高优先级): 跌破782无条件全出(12-03追高仓保命线)
        STOP_LOSS = 799.00  # 留档; 空仓时止损分支不生效
        if price < STOP_LOSS and not st.get("sl_done"):
            extras.append(f"🚨止损触发: 跌破{STOP_LOSS:g}(现价{price:g}), 无条件卖出全部{HOLDINGS:.2f}克"
                          "(追高仓保命线, 不许犹豫不执行)")
            st["sl_done"] = True
            changed = True
        elif price >= STOP_LOSS + RESET_GAP and st.get("sl_done"):
            st["sl_done"] = False
            changed = True
        if drop_pct >= PULLBACK_PCT and not pb.get("done") and price >= BREAKEVEN:
            extras.append(f"高位回落{drop_pct:.1f}%({pb['high']:g}→{price:g}), 可减仓/止盈")
            gains.append(gain_estimate(price, "pullback"))
            month_progress(st, price, "pullback", calc_est(price, "pullback"))
            pb["done"] = True
            changed = True
        elif pb.get("done") and drop_pct < PULLBACK_PCT / 3:
            pb["done"] = False
            changed = True
        st["pullback"] = pb
    else:
        st["pullback"] = {"high": 0, "done": False, "be_done": False}

    # ---- 止盈参考位: 持仓时是卖点; 空仓时静默置位(v9无追高机动资金, 突破不劝追高) ----
    if price >= eff["tp"] and not tp_done:
        if HOLDINGS > 0:
            extras.append(f"止盈参考位{eff['tp']:g}已升破")
            gains.append(gain_estimate(price, "tp"))
            month_progress(st, price, "tp", calc_est(price, "tp"))
        # 空仓: 大涨静默(无仓可兑现且无追高资金), 仅置位防重复
        tp_done = True
        changed = True
    elif price < eff["tp"] - RESET_GAP and tp_done:
        tp_done = False
        changed = True

    # ---- 短线机会位: 站上保本价之上的盈利区即提醒(升破一次, 回落3元重置) ----
    stp_done = st.get("stp", False) and HOLDINGS > 0
    if price >= SHORT_TP and HOLDINGS > 0 and not stp_done:
        extras.append(f"短线机会位{SHORT_TP:g}已到(保本{BREAKEVEN:g})。操作: 可部分卖出高抛, 等回落{SWING_SPREAD:g}元以上再接回")
        gains.append(gain_estimate(price, "sell"))
        month_progress(st, price, "sell", calc_est(price, "sell"))
        stp_done = True
        changed = True
        sw = st.get("swing", {})
        if price > sw.get("sell", 0):
            sw["sell"], sw["bought"] = price, False  # 记录卖出参考价, 供波段接回跟踪
            st["swing"] = sw
    elif price < SHORT_TP - RESET_GAP and stp_done:
        stp_done = False
        changed = True

    # ---- 波段低吸: 12-02 21:30 v4方案起停用——接回功能由建仓档774(接回档3万)取代, 避免双报 ----
    swing = st.get("swing", {})
    sell_ref = swing.get("sell")
    if False and sell_ref:  # 原逻辑保留备查
        if price > sell_ref + 0.5:
            swing["sell"], swing["bought"] = price, False
            changed = True
        elif sell_ref - price >= SWING_SPREAD and not swing.get("bought"):
            extras.append(f"波段接回提醒: 较卖出参考价{sell_ref:g}已低{sell_ref-price:g}元/克"
                          f"(现价{price:g}), 价差可覆盖往返成本约2.8元/克, 可考虑接回")
            gains.append(gain_estimate(price, "buyback"))
            month_progress(st, price, "buyback", calc_est(price, "buyback"))
            swing["bought"] = True
            changed = True
    st["swing"] = swing

    # ---- 短平快回落提醒(空仓): v15起止损止盈随当日波动动态定, 不再固定7元/3元 ----
    # 不是预测最低点: 只提示"回落深度已够", 企稳判断由用户按剧本执行
    dhinfo = st.get("dhigh") or {}
    today = now.strftime("%Y-%m-%d")
    if dhinfo.get("d") != today:
        dhinfo = {"d": today, "h": price, "l": price}
    try:  # 借用云端Worker(每分钟采样)的日内高低, 补本地3分钟采样漏掉的极值
        tok = open("/workspace/.cf_token").read().strip()
        rr = requests.get(
            f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT}/storage/kv/namespaces/{CF_KV_NS}/values/state",
            headers={"Authorization": "Bearer " + tok}, timeout=8, verify=CA)
        if rr.status_code == 200:
            wh = float(rr.json().get("dayHigh") or 0)
            wl = float(rr.json().get("dayLow") or 0)
            if wh > dhinfo["h"]:
                dhinfo["h"] = wh
            if wl and (dhinfo.get("l") is None or wl < dhinfo["l"]):
                dhinfo["l"] = wl
    except Exception:
        pass
    if price > dhinfo["h"]:
        dhinfo["h"] = price
    if price < dhinfo.get("l", price):
        dhinfo["l"] = price
    # v20(12-06 10:35): 大盘方向提前更新——短平快方向闸门需要当天最新方向(原在1155行才算,闸门会读到昨天)
    try:
        _mkt_msg, _mkt_changed = market_direction(st, now)
    except Exception as _e:
        _mkt_msg, _mkt_changed = None, False
        log(f"MKT-SKIP {str(_e)[:60]}")
    # v22: 大钱线持仓跟踪——金叉建仓后更新最高价, 从最高回落20%提示移动止盈落袋(平时静默)
    try:
        _gp_msg, _gp_changed = gold_position(st, price, now)
    except Exception as _e:
        _gp_msg, _gp_changed = None, False
        log(f"GP-SKIP {str(_e)[:60]}")
    # v23: 国际大涨加速器——金叉+国际昨夜涨>=2%时提示加速追入趋势增强仓(死叉静默, 同一K线日去重)
    try:
        _ib_msg, _ib_changed = intl_boost(st, price, now)
    except Exception as _e:
        _ib_msg, _ib_changed = None, False
        log(f"IB-SKIP {str(_e)[:60]}")
    # v17(12-06 09:35): 回测定参——放弃v15的振幅动态公式(回测胜率低+止损2.5过窄被扫),
    # 改用固定 回落7元接/目标+8/止损-5, 且止损用"收盘价确认"(过滤5分钟瞬时刺穿, 回测最优)
    # v19(12-06 10:10) 重大修正: 18年日K验证短平快扣2.8成本后全部状态为负(趋稳-0.42/中间-0.65/动荡-2.44元/克),
    #   15分钟线7/8/5累计-2.40元/克(3万仓-2462元)。→ 加波动状态闸门: 只在'趋稳'期机会性轻仓, 其余停用。
    vol = dhinfo["h"] - dhinfo.get("l", price)  # 仅用于展示当日波动, 不再决定参数
    tp_gap, sl_gap = V17_TARGET, V17_STOP
    volst = market_vol_state(st)
    # 12-07新增: 波动状态切换推送——趋稳/中间/动荡转变即通知, 并同步说明方案自动调整结果
    _prev_volst = st.get("volst") or {}
    if _prev_volst.get("regime") and volst.get("regime") != _prev_volst.get("regime"):
        _adj = {"趋稳": "主仓短平快闸门开启(还差大盘金叉), 回落7接3万激活; 练习仓轨收回",
                "中间": "主仓短平快停用, 仅1万练习仓轨活跃",
                "动荡": "短平快全面停用(含练习仓), 大振幅期只认四档/备用金/止损, 警惕扫损"}.get(volst.get("regime"), "")
        extras.append(f"🌍波动状态转变: {_prev_volst.get('regime')}→{volst.get('regime')}"
                      f"(近5日均振幅{volst.get('avg')}%), 方案已自动调整: {_adj}")
    st["volst"] = volst
    calm = volst.get("ok") and volst.get("regime") == "趋稳"
    # v20(12-06 10:35) 方向总闸门: 三窗口验证死叉期做短平快胜率暴跌(近3年23%)、均-3.29/克(明确送钱),
    #   金叉期接近打平(-0.46/克)。→ 死叉(大盘空头)期无条件停用短平快, 与波动闸门取"与"。
    #   大盘方向未知(mkt缺数据)时保守不停用, 避免因取数失败误伤金叉期机会。
    _mkt = st.get("mkt") or {}
    mkt_bear = (_mkt.get("d") == today and _mkt.get("up") is False)  # 仅当天明确死叉才停
    sp = st.get("scalp", {"done": False, "day": today, "cnt": 0})
    if sp.get("day") != today:
        sp = {"done": False, "day": today, "cnt": 0}  # 换日重置笔数
    # v21(12-06 10:46) 双轨短平快: 主仓3万守v20双闸门; 用户要"没大机会时用小钱做点短平快赚零花",
    #   另设1万娱乐练习仓——死叉/非趋稳期也提醒, 但明确标注"负期望·练手非盈利·亏了当学费"。
    #   两者互斥: 主仓闸门通过走主仓(3万), 否则回落到位走练习仓(1万)。当天最多一条, 不混淆不打扰。
    FUN_CASH = 10000  # 娱乐练习仓单笔上限(与主仓3万/趋势仓2万/四档/备用金互不占用)
    main_ok = (not mkt_bear) and calm
    if HOLDINGS == 0 and price <= dhinfo["h"] - V17_DIP and not sp.get("done"):
        drop = dhinfo["h"] - price
        n = sp.get("cnt", 0) + 1
        if main_ok:
            extras.append(
                f"📍主仓3万·接货指令(当日第{n}笔, 较日高{dhinfo['h']:g}回落{drop:.1f}元)\n"
                f"①接: 现价{price:g}已到位, 5分钟K不再创新低→买入≤3万(约{30000/price:.0f}克); "
                f"推送后15分钟不企稳→本笔作废等下一次\n"
                f"②卖: 涨到{price+tp_gap:g} → 立刻全部卖出(+{tp_gap:g}元)\n"
                f"③认错: 今日收盘<{price-sl_gap:g} → 次日开盘卖出(盘中刺穿不算, 收盘确认)\n"
                f"④限: 当天最多再做2笔, 连亏2笔立即停手"
                + (f"\n🚨今日已第{n}笔, 只做有把握的" if n >= 4 else ""))
        else:
            why = "大盘死叉" if mkt_bear else f"波动{volst.get('regime','未知')}"
            extras.append(
                f"🎯练习仓1万·接货指令(当日第{n}笔, 约{FUN_CASH/price:.0f}克, 当前{why})\n"
                f"①接: 现价{price:g}已到位(较日高{dhinfo['h']:g}回落{drop:.1f}元), "
                f"5分钟K不再创新低→买入1万; 推送后15分钟不企稳→本笔作废\n"
                f"②卖: 涨到{price+tp_gap:g} → 立刻全部卖出(+{tp_gap:g}元≈+{FUN_CASH/price*tp_gap:.0f}元)\n"
                f"③认错: 今日收盘<{price-sl_gap:g} → 次日开盘卖出, 亏约{FUN_CASH/price*sl_gap:.0f}元封顶\n"
                f"④限: 只用这1万绝不加大仓, 连亏2笔今天停手"
                f"(死叉期=负期望, 练手不图赚钱, 亏了当学费)"
                + (f"\n🚨今日已第{n}笔, 见好就收别恋战" if n >= 3 else ""))
        sp["done"] = True
        sp["cnt"] = n
        changed = True
    elif price >= dhinfo["h"] - 1 and sp.get("done"):
        sp["done"] = False  # 反弹回高点附近=目标已到/重新武装, 准备下一笔
        changed = True
    st["dhigh"], st["scalp"] = dhinfo, sp

    # ---- v11 备用金极佳时机: 20万仅在恐慌级机会推送, 一次性, 回升3元重置 ----
    res = st.get("reserve", {"a": False, "b": False})
    daydrop = (dhinfo["h"] - price) / dhinfo["h"] * 100 if dhinfo.get("h") else 0.0
    if price < RESERVE_FLOOR and not res.get("a"):
        extras.append(f"🎯备用金极佳时机(条件A·恐慌崩跌): 金价{price:g}已跌破{RESERVE_FLOOR:g}。"
                      f"20万备用金解禁可入场, 建议分批(如{RESERVE_FLOOR:g}/{RESERVE_FLOOR-5:g}/{RESERVE_FLOOR-10:g}各约6.7万), 禁止一把梭")
        res["a"] = True
        changed = True
    elif price > RESERVE_FLOOR + RESET_GAP and res.get("a"):
        res["a"] = False
        changed = True
    if price < RESERVE_B_PRICE and tiers.get("756") and daydrop >= 3.0 and not res.get("b"):
        extras.append(f"🎯备用金极佳时机(条件B·黄金坑): 四档弹药已用完仍跌破{RESERVE_B_PRICE:g}, 较日高{dhinfo['h']:g}已跌{daydrop:.1f}%, "
                      f"恐慌抛售确认。20万备用金可分批入场, 禁止一把梭")
        res["b"] = True
        changed = True
    elif price > RESERVE_B_PRICE + RESET_GAP and res.get("b"):
        res["b"] = False
        changed = True
    st["reserve"] = res

    # ---- 回升到804提醒(空仓): 用户要求, 触发一次; 回落到801以下重新武装 ----
    rb = st.get("rebound804", False)
    if HOLDINGS == 0 and price >= 804 and not rb:
        extras.append(f"📈回升提醒: 金价已回升到{price:g}(≥804), 从791止损位反弹{price-791:g}元")
        rb = True
        changed = True
    elif price < 801 and rb:
        rb = False
        changed = True
    st["rebound804"] = rb

    # ---- v12 趋势双向 + 盘中动态调整(国际先行国内跟随) ----
    # 单独取国际数据: T+D撮合时 get_gold_price 的 meta 无xau字段, 趋势判断必须用伦敦金原始值
    try:
        _conv, _spot_meta = get_spot_conv()
        if _spot_meta and _spot_meta.get("xau_prev"):
            _v12_extras, _v12_changed = v12_signals(price, _spot_meta, st, now)
            if _v12_extras:
                extras.extend(_v12_extras)
                changed = changed or _v12_changed
    except Exception as _e:
        log(f"V12-SKIP {str(_e)[:60]}")

    # ---- v18 大钱线: 大盘方向(伦敦金双均线), 仅金叉/死叉转变时低频提醒 ----
    # v20: market_direction 已提前到短平快之前调用(供方向闸门用当天最新值), 这里只消费其结果, 不重复调用
    if _mkt_msg:
        extras.append(_mkt_msg)
        changed = changed or _mkt_changed
    # v22: 趋势增强仓移动止盈落袋(低频)
    if _gp_msg:
        extras.append(_gp_msg)
        changed = changed or _gp_changed
    # v23: 国际大涨加速追入(仅金叉+国际昨夜涨>=2%, 同一K线日去重)
    if _ib_msg:
        extras.append(_ib_msg)
        changed = changed or _ib_changed

    st["tiers"], st["tp"], st["stp"] = tiers, tp_done, stp_done
    st["last_run"] = now.isoformat(timespec="seconds")  # 供下次判断盲区时长
    save_state(st)

    # ---- 阈值判断(使用自适应后的区间) ----
    # 超上限仅在"现价>=保本价"(卖了有肉)时才有意义; 且越限推送一次性(回区间重置), 防每轮重推
    lim_now = "high" if price > eff["high"] else ("low" if price < low else None)
    if lim_now and lim_now == st.get("limit"):
        trig = None  # 该越限状态已报过 → 静默
    else:
        if price > eff["high"]:
            trig = (f"已超过上限 {eff['high']:g} 元/克" if HOLDINGS > 0 and price >= BREAKEVEN else None)
        else:
            trig = f"已跌破{period}下限 {low:g} 元/克" if price < low else None
            if trig and HOLDINGS == 0:
                if main_ok:
                    trig += "；短平快主仓[金叉+趋稳]: 可接≤3万(目标+8/止损-5收盘确认), 非必做, 连亏2笔停手"
                else:
                    trig += "；主短平快仓停用, 若回落7元到位可用1万娱乐练习仓练手(负期望·非盈利, 亏了当学费, 详见回落提醒)"
        st["limit"] = lim_now if (lim_now and trig) else (None if not lim_now else st.get("limit"))
        if not lim_now and st.get("limit"):
            st["limit"] = None
        changed = True
    # 越限本身也是机会: 超上限=卖出兑现, 跌破下限=低位建仓; 若该类机会上述已记过则不重复
    if lim_now:
        if price > eff["high"]:
            act = "highlimit"
        elif eff["tiers"] and price <= eff["tiers"][-1]:
            act = "buy" + str(int(eff["tiers"][-1]))
        else:
            act = "buy" + str(int(eff["tiers"][0])) if eff["tiers"] else "buy768"  # 弹药已尽(BUY_TIERS=[])时跌破下限仍提示低位机会
        day_key = datetime.datetime.now().strftime("%m-%d") + "_" + act
        if day_key not in st.get("month", {}).get("ops", {}):
            month_progress(st, price, act, calc_est(price, act))
        gnew = gain_estimate(price, act)
        if gnew and gnew not in gains:
            gains.insert(0, gnew)

    # 附加内容: 收益测算 + 策略提示 + 区间调整 + 月度账本
    tail = ""
    uniq_gains = list(dict.fromkeys(g for g in gains if g))  # 去重
    if uniq_gains:
        tail += "\n\n---\n\n**🎯 围绕月目标8000:**\n\n" + "\n\n".join(uniq_gains)
    tail += "\n\n" + month_status(st)
    if advisory:
        tail += "\n\n---\n\n**📋 策略提示:** " + advisory
    if notice:
        tail += "\n\n---\n\n**📊 区间调整:** " + notice
    if plan_msg:
        tail += "\n\n---\n\n**🧭 方案校验:** " + plan_msg

    # 注意: 空仓时超上限 trig 置空(卖出类噪音), 此时不应推送——必须按 trig 判断而非 threshold_hit
    if trig:
        title = f"金价提醒:{price:g}元/克 {trig}"
        desp = f"**当前金价:** {price:g} 元/克（{source}）\n\n**时间:** {now.strftime('%H:%M')}\n\n**触发:** {trig}"
        if extras:
            title += "(含档位)"
            desp += "\n\n**同时触及:** " + "；".join(extras)
        desp += tail
    elif extras:
        title = f"金价提醒:{extras[0]} 现价{price:g}"
        desp = (f"**当前金价:** {price:g} 元/克（{source}）\n\n**时间:** {now.strftime('%H:%M')}\n\n"
                + "\n\n".join(f"**{e}**" for e in extras)) + tail
    elif advisory or notice or plan_msg:
        if plan_msg and not advisory and not notice:
            title = "金价方案调整提醒" if plan_bad is False else "金价方案校验异常"
        elif notice and not advisory:
            title = "金价区间调整提醒"
        elif advisory:
            if "振幅" in advisory:
                kind = "波动加剧"
            elif "趋势" in advisory:
                kind = "趋势转变"
            else:
                kind = "盘中大变动"
            title = f"金价策略提醒:{kind}"
        desp = (f"**当前金价:** {price:g} 元/克（{source}）\n\n**时间:** {now.strftime('%H:%M')}\n\n") + tail
    else:
        # 全天监测后价格常长时间不动(T+D未成交), 价格未变则不重复刷日志, 每小时留一条心跳
        prev = st.get("_silent_price")
        if prev is None or abs(price - float(prev)) >= 0.01 or now.minute < 3:
            log(f"SILENT ({period}) price={price} source={source}")
        st["_silent_price"] = price
        save_state(st)
        return

    save_state(st)  # 保存越限分支可能新增的月度账本记录
    # 信息类消息(波动加剧/区间调整/趋势)一律静默: 不占用每天5条免费额度, 留给真触发;
    info_only = (not trig and not extras and not plan_msg)
    if info_only:
        log(f"INFO-SILENT (信息类不推送) price={price} kind={'策略' if advisory else '区间'}")
        return
    # 通道分工: Worker在线时本地主告警静默(Worker每分钟覆盖), 仅本地独有消息(方案校验/v12趋势信号)照发
    # v12信号(📈趋势/🎯吃进/⚠️转跌/📊盘中调整)依赖伦敦金原始趋势数据, worker.js无此逻辑, 必须本地发
    v12_only = bool(extras) and any(
        any(tag in e for tag in ("📈国际趋势", "🎯趋势吃进", "🎯重心档", "🎯趋势仓机会", "⚠️国际趋势转跌", "⚠️趋势回撤", "🛡️崩盘保险档", "📊盘中形势变化", "🌍大盘方向", "🌍波动状态转变", "🌍大盘接近金叉", "🛡️短平快已停用", "🎯趋势增强仓", "🚀国际大涨加速"))
        for e in extras)
    local_only = bool(plan_msg) or v12_only
    if not local_only and worker_alive() is True:
        log(f"ALERT-SKIP (worker在线, 本地静默防重复) price={price} extras={extras}")
    else:
        ok = push_wechat(title, desp)
        log(f"ALERT ({period}) price={price} trig={trig} extras={extras} "
            f"range={eff['high']:g}/{low:g} push={ok}")
        if ok:
            sync_state_to_github(st)  # 同步"已报标记"到仓库, 云端复用以防重复报

if __name__ == "__main__":
    try:
        main()
    except Exception:
        log("ERROR " + traceback.format_exc().replace("\n", " | "))
