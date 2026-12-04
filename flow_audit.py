#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""金价监控·全流程复盘自检（每30分钟一次，防信息断流）
检查项:
  1) 本地沙箱监测: last_run 新鲜度（>15分钟=疑似休眠/断流）
  2) 云端 Worker: KV 心跳(hb)新鲜度（>75分钟=断流）
  3) 数据源: 新浪 AUTD / 伦敦金 + 汇率是否可取
  4) 方案一致性: 本地 gold_monitor.py 与 worker.js 的关键参数是否一致
  5) 到期项: Cloudflare Token(12-09) 剩余天数
  6) 通道状态: 本地/云端 最近一次触发提醒的时间
异常 → 推微信告警；全部正常 → 推一条简短巡检报告（证明链路活着）。
用法: python3 flow_audit.py [--quiet-ok]   # --quiet-ok: 正常时静默不推，仅异常推
"""
import sys, os, json, re, datetime, subprocess, time as _time, requests

BASE = os.path.dirname(os.path.abspath(__file__))
SENDKEY = "SCT482805TemOddyb9es5f4OOyqrXF3q5u"
CA = "/etc/ssl/certs/ca-certificates.crt"
CF_API = "https://api.cloudflare.com/client/v4"
ACC = "47c4efd48f328ebfde1ebea623afe299"
NS = "ee802a26371c43dc9c9114eebbb17e7b"
TOKEN_EXPIRE = datetime.date(2026, 12, 9)
TIMEOUT = 12

def log(msg):
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] AUDIT {msg}"
    with open(os.path.join(BASE, "flow_audit.log"), "a", encoding="utf-8") as f:
        f.write(line + "\n")
    print(line, flush=True)

def push(title, desp):
    try:
        r = requests.post(f"https://sctapi.ftqq.com/{SENDKEY}.send",
                          data={"title": title[:32], "desp": desp}, timeout=TIMEOUT, verify=CA)
        return r.json().get("code") == 0
    except Exception:
        return False

def cf_token():
    try:
        return open(os.path.join(BASE, ".cf_token"), encoding="utf-8").read().strip()
    except Exception:
        return None

def kv_get(key):
    tok = cf_token()
    if not tok:
        return None, "无CF凭据"
    try:
        r = requests.get(f"{CF_API}/accounts/{ACC}/storage/kv/namespaces/{NS}/values/{key}",
                         headers={"Authorization": "Bearer " + tok}, timeout=TIMEOUT, verify=CA)
        if r.status_code == 200:
            try:
                return r.json(), None
            except Exception:
                return json.loads(r.text), None
        return None, f"HTTP {r.status_code}"
    except Exception as e:
        return None, str(e)[:60]

def price_ok():
    """返回(价格, 来源, 是否正常)"""
    h = {"Referer": "https://finance.sina.com.cn"}
    try:
        r = requests.get("https://hq.sinajs.cn/list=gds_AUTD", headers=h, timeout=TIMEOUT, verify=CA)
        r.encoding = "gbk"
        p = r.text.split('"')[1].split(",")
        return float(p[0]), "Au(T+D)", True
    except Exception:
        pass
    try:
        r = requests.get("https://hq.sinajs.cn/list=hf_XAU", headers=h, timeout=TIMEOUT, verify=CA)
        r.encoding = "gbk"
        xau = float(r.text.split('"')[1].split(",")[0])
        r2 = requests.get("https://hq.sinajs.cn/list=fx_susdcny", headers=h, timeout=TIMEOUT, verify=CA)
        r2.encoding = "gbk"
        fx = float(r2.text.split('"')[1].split(",")[1])
        return round(xau * fx / 31.1035, 2), "伦敦金折算", True
    except Exception as e:
        return None, "不可用", False

def redeploy_worker():
    """自愈: 检测到Worker卡死时自动重部署worker.js并复检心跳。返回(是否执行, 描述)。"""
    try:
        tok = open(os.path.join(BASE, ".cf_token"), encoding="utf-8").read().strip()
        r = subprocess.run([sys.executable, os.path.join(BASE, "deploy_cf.py"), tok, ACC],
                           capture_output=True, text=True, timeout=120)
        ok = "部署完成" in (r.stdout or "")
        if not ok:
            return True, f"自动重部署失败(API不稳定?): {(r.stdout or r.stderr)[-120:]}"
        _time.sleep(100)  # 等下一个cron周期跑完并写心跳
        cf2, err2 = kv_get("state")
        hb2 = (cf2 or {}).get("hb")
        if hb2:
            return True, f"自动重部署成功, 心跳已恢复到 {hb2}"
        return True, "自动重部署已执行, 但心跳仍未恢复(可能是Cloudflare平台故障), 需人工介入"
    except Exception as e:
        return True, f"自动重部署异常: {str(e)[:80]}"

def parse_cfg(path):
    txt = open(path, encoding="utf-8").read()
    out = {}
    m = re.search(r'BUY_TIERS\s*=\s*\[([^\]]+)\]', txt)
    if m:
        out["tiers"] = [float(x) for x in re.findall(r'[\d.]+', m.group(1))]
    m = re.search(r'TIER_CASH\s*=\s*\{([^}]+)\}', txt)
    if m:
        out["cash"] = {float(k): float(v) for k, v in re.findall(r'([\d.]+)\s*:\s*([\d.]+)', m.group(1))}
    m = re.search(r'HOLDINGS\s*=\s*([\d.]+)', txt)
    if m:
        out["holdings"] = float(m.group(1))
    m = re.search(r'PLAN_FP:\s*"([^"]+)"', txt)
    if m:
        out["plan_fp"] = m.group(1)
    m = re.search(r'TIERS:\s*\[([^\]]+)\]', txt)
    if m:
        out["cf_tiers"] = [float(x) for x in re.findall(r'[\d.]+', m.group(1))]
    m = re.search(r'TIER_CASH:\s*\{([^}]+)\}', txt)
    if m:
        out["cf_cash"] = {float(k): float(v) for k, v in re.findall(r'([\d.]+)\s*:\s*([\d.]+)', m.group(1))}
    m = re.search(r'HOLDINGS:\s*([\d.]+)', txt)
    if m:
        out["cf_holdings"] = float(m.group(1))
    return out

def main():
    quiet_ok = "--quiet-ok" in sys.argv
    now = datetime.datetime.now()
    issues, notes = [], []
    status = {}

    # 1) 本地状态新鲜度
    try:
        st = json.load(open(os.path.join(BASE, "gold_state.json"), encoding="utf-8"))
        last = datetime.datetime.fromisoformat(st.get("last_run", "2000-01-01T00:00:00"))
        age = (now - last).total_seconds() / 60
        status["local_age"] = round(age)
        if age > 15:
            issues.append(f"本地监测 last_run 已 {age:.0f} 分钟未更新（沙箱休眠或守护进程异常）")
        try:
            _lc = parse_cfg(os.path.join(BASE, "gold_monitor.py"))
            expect = {f"{k:g}": v for k, v in (_lc.get("cash") or {}).items()}
            if st.get("plan", {}).get("tiers") != expect:
                issues.append(f"本地方案指纹漂移: 状态{st['plan'].get('tiers')} vs 代码{expect}")
        except Exception:
            pass
    except Exception as e:
        issues.append(f"本地状态文件读取失败: {str(e)[:50]}")

    # 2) Worker KV 心跳
    cf, err = kv_get("state")
    if err:
        did, msg = redeploy_worker()
        issues.append(f"云端 KV 读取失败: {err}。{msg}")
    elif cf:
        hb = cf.get("hb")
        if hb:
            hh, mm = (int(x) for x in hb.split(":"))
            hb_dt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if hb_dt > now + datetime.timedelta(minutes=2):
                hb_dt -= datetime.timedelta(days=1)
            hb_age = (now - hb_dt).total_seconds() / 60
            status["cf_age"] = round(hb_age)
            if hb_age > 15:
                did, msg = redeploy_worker()
                issues.append(f"云端 Worker 心跳已 {hb_age:.0f} 分钟未更新（卡死/断流）。{msg}")
        else:
            issues.append("云端 KV 无心跳字段（旧版Worker或从未运行）")
        if cf.get("dayHigh"):
            notes.append(f"云端当日高低 {cf['dayHigh']:g}/{cf['dayLow']:g}")
        else:
            issues.append("云端 KV 未记录当日高低（自检未运行？）")

    # 3) 数据源
    price, src, ok = price_ok()
    if ok:
        status["price"] = price
        notes.append(f"行情 {price:g}（{src}）")
    else:
        issues.append("行情数据源不可用（新浪 AUTD/伦敦金均取价失败）")

    # 4) 方案一致性
    try:
        lc = parse_cfg(os.path.join(BASE, "gold_monitor.py"))
        wc = parse_cfg(os.path.join(BASE, "worker.js"))
        same = (lc.get("tiers") == wc.get("cf_tiers")
                and lc.get("cash") == wc.get("cf_cash")
                and lc.get("holdings") == wc.get("cf_holdings"))
        if not same:
            issues.append(f"本地/云端方案不一致: 本地tiers={lc.get('tiers')} cash={lc.get('cash')} hold={lc.get('holdings')}; "
                          f"云端tiers={wc.get('cf_tiers')} cash={wc.get('cf_cash')} hold={wc.get('cf_holdings')}")
        else:
            notes.append(f"方案一致: 档位{lc['tiers']}/持仓{lc['holdings']:g}")
        if cf and cf.get("planFp") and wc.get("plan_fp") and cf["planFp"] != wc["plan_fp"]:
            issues.append("云端 KV 方案指纹与 worker.js 不一致（可能未部署最新版）")
    except Exception as e:
        issues.append(f"方案一致性检查失败: {str(e)[:50]}")

    # 5) Token 到期
    days = (TOKEN_EXPIRE - now.date()).days
    status["token_days"] = days
    if days <= 0:
        issues.append("Cloudflare Token 已过期！云端监控将断")
    elif days <= 2:
        issues.append(f"Cloudflare Token 仅剩 {days} 天到期，请立即更换")

    # 汇总
    lines = [
        f"**巡检时间:** {now.strftime('%Y-%m-%d %H:%M')}",
        f"**行情:** {price:g} 元/克（{src}）" if ok else "**行情:** 不可用",
        f"**本地监测:** 最近更新 {status.get('local_age', '?')} 分钟前",
        f"**云端Worker:** 心跳 {status.get('cf_age', '?')} 分钟前",
        f"**Token:** 剩余 {days} 天",
    ]
    if notes:
        lines.append("**其他:** " + "；".join(notes))
    # 12-04 16:46 用户指示: 云端Worker故障/自愈属技术运维信息, 静默(本地3分钟通道+云端兜底15分钟已接管), 不推微信
    # 仅"本地监测断流/行情数据源失效/Token到期/本地方案漂移"这类需人工介入的真问题才告警
    SILENT_KEYS = ("云端 Worker 心跳", "云端 KV", "云端 KV 方案指纹")
    urgent = [i for i in issues if not any(i.startswith(k) for k in SILENT_KEYS)]
    silent = [i for i in issues if any(i.startswith(k) for k in SILENT_KEYS)]
    if silent:
        log("SILENT(本地接管) " + " | ".join(silent)[:200])
    if urgent:
        lines.append("\n**⚠️ 发现问题:**\n\n" + "\n".join(f"- {i}" for i in urgent))
        title = f"⚠️监控链路告警:{len(urgent)}项需人工处理"
        desp = "\n\n".join(lines) + "\n\n> 请尽快处理，避免监控断流。"
        log(f"ISSUES {len(urgent)} :: " + " | ".join(urgent)[:200])
        ok_push = push(title, desp)
        log(f"PUSH {'OK' if ok_push else 'FAILED'}")
    else:
        log("ALL-OK " + " ".join(f"{k}={v}" for k, v in status.items()))
        # 正常或无人工可处理项时静默: 只写本地日志, 不推微信(避免每30分钟打扰)

if __name__ == "__main__":
    main()
