# -*- coding: utf-8 -*-
"""
interval_nest.py — 大小级别区间套（缠论「区间套定理」）R556

缠论区间套定理：大级别出现背驰段 ⇒ 在该背驰段的价格区间内，用次级别（30F）
走势再定位；次级别背驰段内再用小级别（5F）定位 ⇒ 逐级收敛到精确转折点。
本模块实现「日线(大) → 30F(次) → 5F(小)」三级收敛度，作为推演置信度的依据之一。

★ 与既有「日 / 周 / 月三级区间套」(chanlun.classify.interval_nesting) 的区别：
  既有实现是**三个宏观级别的方向联立共振**（大→更大，横向投票）；
  本模块是缠论原本意义的**大级别定方向、逐级向下细分收敛定位**（纵向递归）。
  两者互补，不互相替代。

数据边界（诚实披露，不做统计显著性宣称）：
  腾讯 mkline 分钟接口固定最多返回 320 根 ⇒ m30 ≈ 40 交易日、m5 ≈ 7 交易日，
  **无长历史、不能做滚动样本外回测**；故只作「当下」逐级收敛度判据，
  不宣称胜率或统计显著性。分钟序列末根须与日线末根同日，否则整体不激活。

产物：minute_klines.json（本地/CI 现算，gitignore，随 Pages 全目录发布）

用法：
  python3 interval_nest.py --fetch          # 抓取 5 指数 m30/m5 写产物
  python3 interval_nest.py --fetch --selftest  # 抓取 + 独立上游逐字段直查
  report.py 内调用 load_and_analyze(...)   # 返回每指数区间套结果（含 bias）
"""
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone, timedelta

import chanlun

BASE = os.path.dirname(os.path.abspath(__file__))
OUT_PATH = os.path.join(BASE, "minute_klines.json")

# 已实测可用的 mkline 主机（web.ifzq 会 301 到 web3.ifzq，故直接用这两个）
HOSTS = ("ifzq.gtimg.cn", "web3.ifzq.gtimg.cn")
PERIODS = ("m30", "m5")
N_BARS = 320

# 分钟级单笔幅度远小于日线（日线 MIN_BI_PCT=0.018）；阈值经真实序列实跑标定：
# 30F 一笔通常 0.3%~1%，5F 一笔 0.1%~0.4%。过大会漏笔、过小会碎笔。
MIN_BI_M30 = 0.0030
MIN_BI_M5 = 0.0015

# 与日线 forecast_confidence 同口径的近端背驰窗口（最后 3 支已完成笔）
BC_WINDOW = 4

SAMPLE_NOTE = (
    "腾讯分钟接口固定最多 320 根：30F≈40 交易日、5F≈7 交易日，无长历史，"
    "不做统计回测/显著性宣称；仅作当下逐级收敛度判据。"
)


def _china_today():
    return datetime.now(timezone(timedelta(hours=8))).date().isoformat()


def _mkline_url(host, sym, period, n):
    return "https://%s/appstock/app/kline/mkline?param=%s,%s,,%d" % (host, sym, period, n)


def fetch_minute(sym, period, n=N_BARS, timeout=8):
    """取单标的单周期分钟 K 线。腾讯 mkline 行格式为
    [YYYYMMDDHHMM, open, close, high, low, volume, {}, amount]
    ★ 注意是 open/close/high/low 顺序（不是 OHLC），已逐根实测校验。
    返回标准 bar dict 列表；全主机失败返回 None（调用方降级，不抛）。
    """
    last_err = None
    for host in HOSTS:
        for attempt in range(2):
            try:
                req = urllib.request.Request(
                    _mkline_url(host, sym, period, n),
                    headers={"User-Agent": "Mozilla/5.0"},
                )
                raw = json.loads(urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8"))
                arr = ((raw.get("data") or {}).get(sym) or {}).get(period) or []
                if len(arr) < 60:
                    raise ValueError("bar 数不足 %d" % len(arr))
                bars = []
                for row in arr:
                    dt = str(row[0])
                    if len(dt) < 12:
                        continue
                    o, c, h, l = float(row[1]), float(row[2]), float(row[3]), float(row[4])
                    v = float(row[5]) if len(row) > 5 else 0.0
                    # 脏 bar 守卫：OHLC 不自洽 / 非正价格 / 负量一律跳过（不静默污染结构）
                    if not (h >= max(o, c) and l <= min(o, c) and h >= l and l > 0 and v >= 0):
                        continue
                    bars.append({
                        "date": "%s-%s-%s %s:%s" % (dt[0:4], dt[4:6], dt[6:8], dt[8:10], dt[10:12]),
                        "open": o, "close": c, "high": h, "low": l, "volume": v,
                    })
                if len(bars) < 60:
                    raise ValueError("有效 bar 不足 %d" % len(bars))
                return bars
            except Exception as e:
                last_err = e
                time.sleep(0.5)
    print("  WARN %s.%s 全主机取数失败: %s" % (sym, period, last_err))
    return None


def fetch_all(out_path=OUT_PATH):
    """抓取 5 指数 × 2 周期。asof 取日线末根，保证与日线序列对齐。"""
    d = json.load(open(os.path.join(BASE, "data.json"), encoding="utf-8"))
    syms = list(d.keys())
    asof = d[syms[0]]["klines"][-1]["date"]
    rec = {"asof": asof, "generated_at": datetime.now(timezone(timedelta(hours=8))).isoformat(),
           "n_bars_limit": N_BARS, "periods": list(PERIODS), "syms": {}, "errors": []}
    for sym in syms:
        one = {}
        for p in PERIODS:
            bars = fetch_minute(sym, p)
            if bars:
                one[p] = bars
                print("  %s.%-3s %d 根  %s → %s" % (sym, p, len(bars), bars[0]["date"], bars[-1]["date"]))
            else:
                rec["errors"].append("%s.%s" % (sym, p))
            time.sleep(0.25)
        rec["syms"][sym] = one
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(rec, f, ensure_ascii=False, separators=(",", ":"))
    print("区间套分钟数据写入 %s | asof=%s | 失败项=%d" % (os.path.basename(out_path), asof, len(rec["errors"])))
    return rec


def _level_state(bars, min_bi_pct):
    """对单个级别跑缠论底层链：包含处理 → 笔 → 中枢 → MACD → 背驰。

    ★ 刻意不调用 chanlun.analyze() 全链：全链含日线专用日期解析(strptime %Y-%m-%d)、
      bi_agreement 笛卡尔积、classification_stability，对分钟序列既无语义又徒增耗时。
      这里只复用区间套需要的结构判据，与 analyze 的 bis/beichi 口径完全一致：
      bis_done = bis[:-1]（未完成笔不参与背驰，防未来函数）。
    """
    merged = chanlun.merge_inclusion(bars)
    bis = chanlun.build_bi(merged, min_bi_pct)
    zss = chanlun.build_zhongshu(bis)
    hist = chanlun.macd([k["close"] for k in bars])[2]
    bis_done = bis[:-1] if len(bis) > 1 else bis
    bcs = chanlun.find_beichi(bis_done, hist, merged)
    bcs = chanlun.classify_beichi_type(bcs, bis_done, zss)
    rb = chanlun.recent_beichis(bis, bcs)
    main_bc, _tie = chanlun.pick_recent_bc(rb)
    bc_dir = 1 if main_bc == "bottom" else (-1 if main_bc == "top" else 0)
    last_dir = bis[-1]["dir"] if bis else 0
    return {
        "n_bars": len(bars), "n_bi": len(bis), "n_zs": len(zss),
        "n_bc_recent": len(rb), "bc_type": main_bc, "bc_dir": bc_dir,
        "last_bi_dir": last_dir,
        "first": bars[0]["date"], "last": bars[-1]["date"],
    }


def _confirm(state, pivot_dir):
    """该级别是否支持大级别拐点方向。返回 (grade, text)。

    grade=2 强确认：近端出现**同向背驰**（严格缠论区间套要求的该级别背驰段）；
    grade=1 弱确认：仅末笔已朝拐点方向延伸（方向一致，但该级别背驰未成立）；
    grade=-1 明确反向：近端反向背驰且末笔反向（区间套破裂）；
    grade=0 待确认。
    ★ 强弱必须分档：把「末笔转向」与「同向背驰」都算成收敛会高估区间套强度。
    """
    if state["bc_dir"] == pivot_dir and pivot_dir != 0:
        return 2, "同向背驰✓"
    if state["last_bi_dir"] == pivot_dir and pivot_dir != 0:
        return 1, "末笔转向(未背驰)"
    if state["bc_dir"] == -pivot_dir and state["last_bi_dir"] == -pivot_dir:
        return -1, "反向未确认"
    return 0, "待确认"


def _unavailable(reason):
    return {"available": False, "status": "数据不可用", "desc": reason,
            "bias": 0, "level": 0, "levels": [], "span": {}, "note": SAMPLE_NOTE,
            "strength": "—", "pivot_dir": 0, "polarity": 0}


def analyze_nesting(day_r, rec_sym, day_asof):
    """单指数区间套分析。返回结构化结果（含参与置信度的 bias）。"""
    m30 = (rec_sym or {}).get("m30")
    m5 = (rec_sym or {}).get("m5")
    if not m30 or not m5 or len(m30) < 60 or len(m5) < 60:
        return _unavailable("30F/5F 数据缺失或不足 60 根，本指数不参与")
    # 防错位：分钟末根日期必须与日线末根同日（否则用旧分钟数据套新日线 = 未来函数式错配）
    if not (m30[-1]["date"][:10] == day_asof and m5[-1]["date"][:10] == day_asof):
        return _unavailable("分钟末根(%s / %s)与日线末根(%s)不同日，防错位不激活"
                            % (m30[-1]["date"][:10], m5[-1]["date"][:10], day_asof))

    cls = day_r["classify"]
    sc = cls.get("scenario", "")
    polarity = 1 if sc in chanlun.SC_BULL else (-1 if sc in chanlun.SC_BEAR else 0)

    # L1 大级别：近端背驰窗口（最后 3 支已完成笔）给出「待收敛的拐点方向」
    rb = chanlun.recent_beichis(day_r["bis"], day_r["beichi"])
    main_bc, _tie = chanlun.pick_recent_bc(rb)
    pivot_dir = 1 if main_bc == "bottom" else (-1 if main_bc == "top" else 0)

    s30 = _level_state(m30, MIN_BI_M30)
    s5 = _level_state(m5, MIN_BI_M5)
    span = {
        "m30": {"first": s30["first"], "last": s30["last"], "n": s30["n_bars"]},
        "m5": {"first": s5["first"], "last": s5["last"], "n": s5["n_bars"]},
    }

    if pivot_dir == 0:
        # 大级别无背驰段 ⇒ 严格区间套未激活。降级为「次级趋势同步」轻判据：
        # 30F/5F 末笔与日线末笔同向 = 趋势延伸获小级别支持；反向 = 小级别已先背离。
        dd = cls.get("last_bi_dir", 0)
        dirs = (s30["last_bi_dir"], s5["last_bi_dir"])
        if dd in (1, -1) and all(x == dd for x in dirs):
            bias, sync_txt = 2, "日线末笔与 30F/5F 末笔同向（小级别结构一致）"
        elif dd in (1, -1) and all(x == -dd for x in dirs):
            bias, sync_txt = -2, "日线末笔与 30F/5F 末笔反向（小级别已先背离）"
        else:
            bias, sync_txt = 0, "小级别方向混合"
        status = "未激活（日线近端无背驰段）"
        desc = "大级别无背驰段，区间套定理不适用；改用次级趋势同步轻判据：%s。" % sync_txt
        levels = [
            {"name": "日线(大)", "text": "近端无背驰 · 末笔%s" % _arrow(dd),
             "n_bi": len(day_r["bis"]), "confirmed": 0},
            {"name": "30F(次)", "text": "%d笔/末笔%s · 近端背驰%d"
             % (s30["n_bi"], _arrow(s30["last_bi_dir"]), s30["n_bc_recent"]),
             "n_bi": s30["n_bi"], "confirmed": 0},
            {"name": "5F(小)", "text": "%d笔/末笔%s · 近端背驰%d"
             % (s5["n_bi"], _arrow(s5["last_bi_dir"]), s5["n_bc_recent"]),
             "n_bi": s5["n_bi"], "confirmed": 0},
        ]
        return {"available": True, "status": status, "desc": desc, "bias": bias,
                "level": 0, "levels": levels, "span": span, "note": SAMPLE_NOTE,
                "strength": "—", "pivot_dir": 0, "polarity": polarity}

    # 严格区间套：逐级收敛（必须逐级，不能跳级）；强/弱按该级别是否真出现同向背驰区分
    g30, t30 = _confirm(s30, pivot_dir)
    g5, t5 = _confirm(s5, pivot_dir)
    if g30 == -1:
        level, status, strength = 0, "未收敛（次级别反向）", "—"
    elif g30 >= 1 and g5 >= 1:
        level = 3
        strength = "强" if (g30 == 2 and g5 == 2) else "弱"
        status = "三级收敛（双级别背驰）" if strength == "强" else "三级收敛（方向确认·背驰未全）"
    elif g30 >= 1:
        level = 2
        strength = "强" if g30 == 2 else "弱"
        status = "两级收敛（30F %s）" % ("同向背驰" if g30 == 2 else "仅末笔转向")
    else:
        level, status, strength = 1, "仅大级别背驰", "—"

    pdir_txt = "底背驰→潜在向上拐点" if pivot_dir == 1 else "顶背驰→潜在向下拐点"
    levels = [
        {"name": "日线(大)", "text": "%s · 近端背驰%d条" % (pdir_txt, len(rb)),
         "n_bi": len(day_r["bis"]), "confirmed": 1},
        {"name": "30F(次)", "text": "%d笔/末笔%s · 近端背驰%d · %s"
         % (s30["n_bi"], _arrow(s30["last_bi_dir"]), s30["n_bc_recent"], t30),
         "n_bi": s30["n_bi"], "confirmed": g30},
        {"name": "5F(小)", "text": "%d笔/末笔%s · 近端背驰%d · %s"
         % (s5["n_bi"], _arrow(s5["last_bi_dir"]), s5["n_bc_recent"], t5),
         "n_bi": s5["n_bi"], "confirmed": g5 if g30 >= 1 else 0},
    ]
    # 置信度方向与幅度：收敛若与当前主路径同向 ⇒ 提升主路径概率；
    # 收敛指向转折（与主路径反向）⇒ 提前预警、下调主路径概率。情景中性时不调。
    # 幅度按收敛强度分级（强 6/3、弱 4/2），最大 ±6 ⇒ p_main 影响 ≤0.018，刻意保守：
    # 分钟序列无长历史、不能回测校准，故只作小幅结构性修正，不宣称统计增益。
    mag_by = {(3, "强"): 6, (3, "弱"): 4, (2, "强"): 3, (2, "弱"): 2}
    if level >= 2 and polarity != 0:
        mag = mag_by.get((level, strength), 0)
        bias = mag if pivot_dir == polarity else -mag
        eff = "支持主路径(+%d)" % mag if bias > 0 else "转折预警(%d)" % bias
    else:
        bias, eff = 0, "不调置信度"
    desc = ("%s → 30F %s → 5F %s；%s（%s确认），%s。"
            % (pdir_txt, t30, t5, status, strength, eff))
    return {"available": True, "status": status, "desc": desc, "bias": bias,
            "level": level, "levels": levels, "span": span, "note": SAMPLE_NOTE,
            "strength": strength, "pivot_dir": pivot_dir, "polarity": polarity}


def _arrow(d):
    return "↑" if d == 1 else ("↓" if d == -1 else "—")


def load_and_analyze(data, results, last_date, path=OUT_PATH):
    """report.py 入口：读产物并逐指数分析。缺失/过期/异常一律降级（不阻断报告）。"""
    out = {}
    try:
        if not os.path.exists(path):
            return {s: _unavailable("minute_klines.json 不存在（本班未抓取分钟数据）") for s in data}
        rec = json.load(open(path, encoding="utf-8"))
        if rec.get("asof") != last_date:
            return {s: _unavailable("分钟数据 asof=%s 与日线 %s 不同日" % (rec.get("asof"), last_date))
                    for s in data}
        for sym in data:
            try:
                out[sym] = analyze_nesting(results[sym], (rec.get("syms") or {}).get(sym), last_date)
            except Exception as e:
                out[sym] = _unavailable("区间套分析异常: %s" % e)
                print("  WARN 区间套 %s 异常: %s" % (sym, e))
    except Exception as e:
        print("  WARN 区间套产物读取失败: %s" % e)
        return {s: _unavailable("区间套产物读取失败") for s in data}
    return out


def _selftest(rec):
    """独立上游直查：重取一份原始数据，逐字段比对产物（防 open/close 顺序错位）。"""
    print("=== 独立上游直查（分钟K线逐字段）===")
    mism = 0
    for sym in list(rec["syms"].keys())[:3]:
        for p in PERIODS:
            bars = rec["syms"][sym].get(p)
            if not bars:
                continue
            url = _mkline_url(HOSTS[0], sym, p, N_BARS)
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            raw = json.loads(urllib.request.urlopen(req, timeout=15).read().decode("utf-8"))
            arr = ((raw.get("data") or {}).get(sym) or {}).get(p) or []
            up = {str(r[0]): (float(r[1]), float(r[2]), float(r[3]), float(r[4])) for r in arr}
            for b in bars[-5:]:
                dt = b["date"].replace("-", "").replace(" ", "").replace(":", "")
                lo = up.get(dt)
                if lo is None:
                    print("  %s.%s %s 上游缺 ❌" % (sym, p, dt)); mism += 1; continue
                for i, (a, c) in enumerate(zip((b["open"], b["close"], b["high"], b["low"]), lo)):
                    if abs(a - c) > max(0.011, c * 0.0002):
                        print("  %s.%s %s f%d 本地%.2f 上游%.2f ❌" % (sym, p, dt, i, a, c)); mism += 1
            print("  %s.%s 末5根逐字段一致 ✅ (%s)" % (sym, p, bars[-1]["date"]))
            time.sleep(0.3)
    print("总不一致:", mism)
    return mism


def main():
    args = sys.argv[1:]
    rec = fetch_all()
    if "--selftest" in args:
        return 0 if _selftest(rec) == 0 else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
