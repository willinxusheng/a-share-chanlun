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
from datetime import datetime, timezone, timedelta, date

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

# R558: 区间套「新鲜度」上限（自然日）。缠论区间套的使命是定位转折点，
#   大级别背驰段结束太久后，该转折点已成过去式，再用它调「当前」推演置信度会过期。
#   超过上限 → 降级为不调置信度并如实披露（不静默延续旧结论）。
STALE_DAYS = 30

# 近端背驰窗口由 chanlun.recent_beichis 统一定义（bi_index >= len(bis)-4，
# 即最后 3 支已完成笔）。本模块不另设常量，避免与日线主链产生第二份口径。

SAMPLE_NOTE = (
    "腾讯分钟接口固定最多 320 根：30F≈40 交易日、5F≈7 交易日，无长历史，"
    "不做统计回测/显著性宣称；以日线背驰段的时间区间锚定次级别，只认该段内的同向背驰。"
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


def trim_to_asof(bars, asof):
    """R560: 只保留 asof 当日及之前的分钟 bar（纯函数，生产链与门禁共用）。

    腾讯 mkline 固定返回最近 320 根，盘中 CI 会抓到 **asof 之后当日**的未完成 bar：
    例如日线 asof=12-15、盘中 12-16 12:59 抓取时末根是 12-16 11:30。
    analyze_nesting 的「末根同日」校验会因此把整份产物判为错配、区间套静默全量降级
    （12-16 线上报告实测「激活 0/5、bias +0」，而对齐数据本应「激活 5/5、bias +14」）。
    按 asof 截断后：既不含未来函数（asof 当日 bar 都是已收盘的），又保住盘中班次的功能。
    """
    if not bars:
        return bars
    return [b for b in bars if b.get("date", "")[:10] <= asof]


def fetch_all(out_path=OUT_PATH):
    """抓取 5 指数 × 2 周期。asof 取日线末根，保证与日线序列对齐。"""
    d = json.load(open(os.path.join(BASE, "data.json"), encoding="utf-8"))
    syms = list(d.keys())
    # R557: asof 必须与 report.py(L4511) / audit_interval_nest.py 同源 —— 取各指数
    #   meta.last_date 的最大值。旧实现取 d[syms[0]]["klines"][-1]["date"]，一旦第一个
    #   指数停牌/日线滞后，写出的 asof 就比 report 用的 last_date 旧，导致整份分钟产物
    #   被 load_and_analyze 判为错配而静默全量降级（R549 同类静默漂移）。
    asof = max(v["meta"]["last_date"] for v in d.values())
    for s in syms:
        _k = d[s]["klines"][-1]["date"]
        _m = d[s]["meta"]["last_date"]
        if _k != _m:
            print("  WARN %s klines末根(%s) 与 meta.last_date(%s) 不一致，如实记录" % (s, _k, _m))
    rec = {"asof": asof, "generated_at": datetime.now(timezone(timedelta(hours=8))).isoformat(),
           "n_bars_limit": N_BARS, "periods": list(PERIODS), "syms": {}, "errors": []}
    for sym in syms:
        one = {}
        for p in PERIODS:
            bars = fetch_minute(sym, p)
            if bars:
                cut = trim_to_asof(bars, asof)
                dropped = len(bars) - len(cut)
                # 截断后不足 60 根则显式记 error（不写半截序列），保持降级可解释
                if len(cut) < 60:
                    rec["errors"].append("%s.%s(asof截断后仅%d根)" % (sym, p, len(cut)))
                    print("  %s.%-3s asof截断后仅 %d 根，记失败项不写入" % (sym, p, len(cut)))
                else:
                    one[p] = cut
                    if cut[-1]["date"][:10] != asof:
                        print("  WARN %s.%-3s 截断后末根 %s 未落在 asof %s（该指数本班将降级）"
                              % (sym, p, cut[-1]["date"][:10], asof))
                    print("  %s.%-3s %d 根  %s → %s%s"
                          % (sym, p, len(cut), cut[0]["date"], cut[-1]["date"],
                             ("（剔除 asof 之后 %d 根盘中 bar）" % dropped) if dropped else ""))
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
    # R558: 保留**全部**背驰的端点区间，供「大级别背驰段内找次级别同向背驰」使用。
    #   旧实现只暴露 recent_beichis(最后 3 笔) 的结果，日线背驰段(如 11-05→11-26)
    #   内的 30F 同向背驰会随着 30F 笔数增长滑出「最后 3 笔」窗口而被漏判。
    bc_list = []
    for b in bcs:
        bi = bis[b["bi_index"]]
        bc_list.append({"type": b["type"], "bi_index": b["bi_index"],
                        "start": bi["date_start"], "end": bi["date_end"],
                        "area_ratio": b.get("area_ratio")})
    return {
        "n_bars": len(bars), "n_bi": len(bis), "n_zs": len(zss),
        "n_bc_recent": len(rb), "bc_type": main_bc, "bc_dir": bc_dir,
        "last_bi_dir": last_dir, "bcs": bc_list,
        "first": bars[0]["date"], "last": bars[-1]["date"],
    }


def _confirm(state, pivot_dir, anchor_span=None):
    """该级别是否支持大级别拐点方向。返回 (grade, text)。

    R558：anchor_span=(start_date, end_date) 为**大级别背驰段的时间区间**。
    缠论区间套定理要求「次级别在该背驰段区间内出现同向背驰」才算严格收敛定位；
    旧实现只看「最后 3 笔」，日线背驰段内的 30F 同向背驰会随笔数增长滑出窗口
    （12-10 实测：4 个指数均有段内 30F 同向底背驰，却全部被判「待确认」）。

    grade=2 强确认：anchor_span 内存在**同向背驰**（真区间套）；无 anchor 时回退到「近端同向背驰」；
    grade=1 弱确认：无同向背驰，但末笔已朝拐点方向延伸（方向一致，该级别背驰未成立）；
    grade=-1 明确反向：近端反向背驰且末笔反向（区间套破裂）；
    grade=0 待确认。
    ★ 强弱必须分档：把「末笔转向」与「同向背驰」都算成收敛会高估区间套强度。
    ★ R559：有 anchor_span 但段内无同向背驰时，**不得**回退到「段外近端背驰」给 grade=2。
      5F 只有约 7 天历史、覆盖不到 11 月的 30F 背驰段，其 12 月近端背驰与 11-26 的
      转折点是两个时间点；旧实现在此 fall through 到近端判据，把 L2强+3 虚抬成 L3强+6。
    """
    ptype = "bottom" if pivot_dir == 1 else ("top" if pivot_dir == -1 else None)
    if ptype and anchor_span:
        hits = [b for b in (state.get("bcs") or [])
                if b["type"] == ptype
                and anchor_span[0][:10] <= b["end"][:10] <= anchor_span[1][:10]]
        if hits:
            hb = hits[-1]  # 段内最近的一条
            return 2, "段内同向背驰✓(%s)" % hb["end"][:16]
        # R559: 有明确锚定段、段内却无同向背驰 ⇒ 禁止用「段外近端背驰」冒充段内收敛。
        #   缠论区间套要求的是「该大级别背驰段内的次级别背驰」；段外的近端背驰是
        #   另一个时间点的信号（典型：5F 只有约 7 天历史，物理上覆盖不到 11 月的
        #   30F 背驰段），给它打分等于用 12 月的新走势去确认 11-26 的旧转折点，
        #   时间错配。此处最多退到 grade=1「末笔转向」仅作方向印证，不构成强确认。
        if state["last_bi_dir"] == pivot_dir:
            return 1, "段内无背驰·末笔转向"
        if state["bc_dir"] == -pivot_dir and state["last_bi_dir"] == -pivot_dir:
            return -1, "段内无背驰·反向未确认"
        return 0, "段内无同向背驰"
    # 无锚定段（区间套主线未激活，仅作级别冲突披露/兼容）：才用近端判据。
    if state["bc_dir"] == pivot_dir and pivot_dir != 0:
        return 2, "近端同向背驰✓"
    if state["last_bi_dir"] == pivot_dir and pivot_dir != 0:
        return 1, "末笔转向(未背驰)"
    if state["bc_dir"] == -pivot_dir and state["last_bi_dir"] == -pivot_dir:
        return -1, "反向未确认"
    return 0, "待确认"


# 收敛级别 → 置信度幅度（R558 严格单调：L1=0 < L2弱2 < L2强3 < L3强6）
MAG_BY = {(3, "强"): 6, (2, "强"): 3, (2, "弱"): 2}


def convergence_grade(g30, g5):
    """R558: 逐级收敛判定 —— 每一级必须由该级别**段内背驰**定义，末笔转向不算收敛。

    - L3 强：30F 段内同向背驰 **且** 5F 段内同向背驰（三级都出现背驰段）；
    - L2 强：仅 30F 段内同向背驰（5F 未确认）；
    - L2 弱：30F 仅末笔转向（5F 即便段内背驰也不能跳级）；
    - L1：次级别均未确认；L0：30F 明确反向（区间套破裂）。
    幅度严格单调：L1=0 < L2弱2 < L2强3 < L3强6。

    ★ 两次同族错误的教训：
      R556 旧实现 `g30>=1 and g5>=1 → L3` 把「双末笔转向」判成 L3，使 (1,1)=4 > (2,0)=3 倒挂；
      R557 收紧到 `g30==2 and g5>=1` 但仍接受 g5=1（仅末笔转向）作 L3，等于让「末笔方向」
      继续冒充「5F 收敛」——与 R556 同源。R558 彻底收紧为 `g5==2`，L3 只由「双段内背驰」定义。
    """
    strong30, strong5 = (g30 == 2), (g5 == 2)
    if g30 == -1:
        level, strength = 0, "—"
    elif strong30 and strong5:
        level, strength = 3, "强"
    elif strong30:
        level, strength = 2, "强"
    elif g30 >= 1:
        level, strength = 2, "弱"
    else:
        level, strength = 1, "—"
    return level, strength, MAG_BY.get((level, strength), 0)


def _unavailable(reason):
    return {"available": False, "status": "数据不可用", "desc": reason,
            "bias": 0, "level": 0, "levels": [], "span": {}, "note": SAMPLE_NOTE,
            "strength": "—", "pivot_dir": 0, "polarity": 0}


def sync_bias(dd, dirs, polarity):
    """R561: 未激活态「次级趋势同步」轻判据 → (bias, eff, sync_txt, align_txt)。

    纯函数，生产链与 audit_interval_nest 合成断言共用（唯一来源）。
    eff = 小级别末笔方向（仅当 30F/5F 一致时有效，否则 0）。
    ★ bias 语义是「对主路径的支持度」，必须相对 polarity 裁定：
      eff==polarity ⇒ +2（支持主路径）；eff==-polarity ⇒ -2（转折预警）；
      polarity=0（情景中性）或 eff=0（方向混合）⇒ 0（不调置信度）。
    与严格区间套分支 `bias = mag if pivot_dir == polarity else -mag` 同构。
    """
    if dd in (1, -1) and all(x == dd for x in dirs):
        eff, sync_txt = dd, "日线末笔与 30F/5F 末笔同向（小级别结构一致）"
    elif dd in (1, -1) and all(x == -dd for x in dirs):
        eff, sync_txt = -dd, "日线末笔与 30F/5F 末笔反向（小级别已先背离）"
    else:
        eff, sync_txt = 0, "小级别方向混合"
    if polarity == 0 or eff == 0:
        bias, align_txt = 0, "情景中性/小级别方向混合，不调置信度"
    elif eff == polarity:
        bias, align_txt = 2, "小级别方向与主路径同向，支持主路径(+2)"
    else:
        bias, align_txt = -2, "小级别方向与主路径反向，转折预警(-2)"
    return bias, eff, sync_txt, align_txt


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
        # ★ R561 方向对齐：bias 会被直接加到 forecast_confidence，语义是「对主路径的
        #   支持度」，符号必须相对 polarity 裁定，不能只看「是否与日线末笔同向」。
        #   旧实现把「同向→+2 / 反向→-2」当置信度修正：当主路径方向与日线末笔
        #   **相反**时符号整体颠倒。12-18 实证 深证成指 scenario「反弹未回中枢」
        #   (polarity=-1 看空)、日线末笔 +1、30F/5F 末笔 (-1,-1) 向下=支持看空主路径，
        #   却因与末笔反向被判 -2 下调看空置信度（应为 +2）。这与严格分支
        #   `bias = mag if pivot_dir == polarity else -mag` 的纪律不一致。
        #   统一口径：eff=小级别末笔方向；eff==polarity ⇒ +2（支持主路径），
        #   eff==-polarity ⇒ -2（转折预警），polarity=0/方向混合 ⇒ 0（不调置信度）。
        dd = cls.get("last_bi_dir", 0)
        dirs = (s30["last_bi_dir"], s5["last_bi_dir"])
        bias, eff, sync_txt, align_txt = sync_bias(dd, dirs, polarity)
        status = "未激活（日线近端无背驰段）"
        desc = ("大级别无背驰段，区间套定理不适用；改用次级趋势同步轻判据：%s；%s。"
                % (sync_txt, align_txt))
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

    # 严格区间套：逐级收敛（必须逐级，不能跳级）。
    # R557 修正：真背驰才算该级别「已收敛定位」；仅「末笔转向」只是方向印证，
    #   不能把 L2 抬成 L3，更不能让「双弱确认」拿到比「30F 真背驰」更高的置信度幅度。
    #   R556 旧实现 (g30=1,g5=1) 也判 L3 ⇒ 两级别都无背驰的上证拿 +4，而 30F 真同向
    #   背驰的深证成指只拿 L2强 +3，证据强度与置信度倒挂。现统一由 convergence_grade 裁定。
    # R558: 取驱动 pivot 的那条日线背驰的**笔区间**，作为 30F 的锚定区间；
    #   30F 段内同向背驰的区间再作为 5F 的锚定区间（逐级递归、不可跳级）。
    #   旧实现 `_confirm(s30, pivot_dir)` 只看 30F「最后 3 笔」，日线背驰段内的
    #   同向背驰随笔数增长滑出窗口 ⇒ 12-10 实测 4 个指数均有段内 30F 同向底背驰
    #   却被全判「待确认」，区间套形同虚设。
    _pb = chanlun.pick_scenario_bc(rb, main_bc)
    anchor30, _age_days = None, None
    if _pb:
        _pbi = day_r["bis"][_pb["bi_index"]]
        anchor30 = (_pbi["date_start"], _pbi["date_end"])
        _age_days = _days_between(_pbi["date_end"], day_asof)
    g30, t30 = _confirm(s30, pivot_dir, anchor30)
    anchor5 = None
    if g30 == 2 and anchor30:
        _ptype = "bottom" if pivot_dir == 1 else "top"
        _hits = [b for b in s30["bcs"] if b["type"] == _ptype
                 and anchor30[0][:10] <= b["end"][:10] <= anchor30[1][:10]]
        if _hits:
            anchor5 = (_hits[-1]["start"], _hits[-1]["end"])
    g5, t5 = _confirm(s5, pivot_dir, anchor5)
    level, strength, mag = convergence_grade(g30, g5)
    strong30, strong5 = (g30 == 2), (g5 == 2)
    # 新鲜度：大级别背驰段结束太久 ⇒ 区间套已过期（只展示结构、不调置信度）
    _stale = (_age_days is not None and _age_days > STALE_DAYS)
    if level == 0:
        status = "未收敛（次级别反向）"
    elif level == 3:
        status = "三级收敛（30F/5F 双段内背驰）"
    elif level == 2:
        status = "两级收敛（30F %s）" % ("段内同向背驰" if strong30 else "仅末笔转向")
    else:
        status = "仅大级别背驰（次级别未确认）"
    if _stale:
        status = "区间套过期（日线背驰段距今 %d 天）" % _age_days

    _anchor_txt = ("%s~%s" % (anchor30[0][:10], anchor30[1][:10])) if anchor30 else "—"
    pdir_txt = "底背驰→潜在向上拐点" if pivot_dir == 1 else "顶背驰→潜在向下拐点"
    levels = [
        {"name": "日线(大)", "text": "%s · 段 %s · 距今%d天"
         % (pdir_txt, _anchor_txt, _age_days if _age_days is not None else -1),
         "n_bi": len(day_r["bis"]), "confirmed": 1},
        {"name": "30F(次)", "text": "%d笔/末笔%s · 段内背驰 · %s"
         % (s30["n_bi"], _arrow(s30["last_bi_dir"]), t30),
         "n_bi": s30["n_bi"], "confirmed": g30},
        {"name": "5F(小)", "text": "%d笔/末笔%s · 段内背驰 · %s"
         % (s5["n_bi"], _arrow(s5["last_bi_dir"]), t5),
         "n_bi": s5["n_bi"], "confirmed": g5},
    ]
    # 如实披露被「逐级不可跳级」原则压下的小级别信号，不静默丢弃（R557）。
    _g5_note = ""
    if g30 == -1 and g5 >= 1:
        _g5_note = "；5F %s 与 30F 反向并存，级别冲突如实披露" % t5
    elif g5 >= 1 and g30 == 0:
        _g5_note = "；5F %s，但 30F 未确认，按逐级不可跳级原则不计入收敛" % t5
    elif g5 == 2 and g30 == 1:
        _g5_note = "；5F 段内同向背驰，但 30F 仅末笔转向，按不可跳级原则不抬升收敛级别"
    # R558 数据边界披露：5F 序列起点晚于 30F 背驰段 ⇒ 该段本就不可能被 5F 确认，
    #   如实说明「不是没有 5F 背驰，而是 5F 只有约 7 天历史覆盖不到」，避免误读为结构否定。
    if g5 != 2 and anchor5 and s5["first"][:10] > anchor5[0][:10]:
        _g5_note += "；5F 序列自 %s 起，未覆盖 30F 背驰段(%s 起)，无法段内确认" % (
            s5["first"][:10], anchor5[0][:10])
    # R563: 过期态下 strength 只是**历史结构**的收敛级别，不是当前预测依据。
    #   旧实现仍拼「（强确认）」，得到「区间套过期（距今34天）（强确认）」这种自相
    #   矛盾的披露（12-30 生产实证）。过期时去掉确认措辞，改用「结构 L2·强 仅作历史展示」，
    #   把「结构曾经确认」与「时效已过期、不调置信度」明确分开，不误导读者。
    _str_note = ("（%s确认）" % strength) if (strength != "—" and not _stale) else ""
    _struct_note = ("；结构 L%d%s 仅作历史展示"
                    % (level, ("·%s" % strength) if strength != "—" else "")) if _stale else ""
    # 置信度方向与幅度：收敛若与当前主路径同向 ⇒ 提升主路径概率；
    # 收敛指向转折（与主路径反向）⇒ 提前预警、下调主路径概率。情景中性时不调。
    # mag 由 convergence_grade 给出（唯一来源），最大 ±6 ⇒ p_main 影响 ≤0.018，
    # 刻意保守：分钟序列无长历史、不能回测校准，只作小幅结构性修正，不宣称统计增益。
    if _stale:
        bias, eff = 0, "日线背驰段距今 %d 天 > %d，区间套已过期，不调置信度" % (_age_days, STALE_DAYS)
    elif level >= 2 and polarity != 0:
        bias = mag if pivot_dir == polarity else -mag
        eff = "支持主路径(+%d)" % mag if bias > 0 else "转折预警(%d)" % bias
    else:
        bias, eff = 0, "不调置信度"
    desc = ("%s → 30F %s → 5F %s；%s%s%s，%s%s。"
            % (pdir_txt, t30, t5, status, _str_note, _struct_note, eff, _g5_note))
    return {"available": True, "status": status, "desc": desc, "bias": bias,
            "level": level, "levels": levels, "span": span, "note": SAMPLE_NOTE,
            "strength": strength, "pivot_dir": pivot_dir, "polarity": polarity}


def _arrow(d):
    return "↑" if d == 1 else ("↓" if d == -1 else "—")


def _days_between(d1, d2):
    """两个 YYYY-MM-DD 日期之间的自然日差（d2 - d1）。解析失败返回 None（不抛）。"""
    try:
        a = date(int(d1[0:4]), int(d1[5:7]), int(d1[8:10]))
        b = date(int(d2[0:4]), int(d2[5:7]), int(d2[8:10]))
        return (b - a).days
    except Exception:
        return None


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
            bad = 0
            for b in bars[-5:]:
                dt = b["date"].replace("-", "").replace(" ", "").replace(":", "")
                lo = up.get(dt)
                if lo is None:
                    print("  %s.%s %s 上游缺 ❌" % (sym, p, dt)); mism += 1; bad += 1; continue
                for i, (a, c) in enumerate(zip((b["open"], b["close"], b["high"], b["low"]), lo)):
                    if abs(a - c) > max(0.011, c * 0.0002):
                        print("  %s.%s %s f%d 本地%.2f 上游%.2f ❌" % (sym, p, dt, i, a, c)); mism += 1; bad += 1
            # R560: 旧实现无条件打印「一致 ✅」，有缺失/偏差时也误报绿色，属诚实性瑕疵
            print("  %s.%s 末5根%s (%s)"
                  % (sym, p, "逐字段一致 ✅" if bad == 0 else "存在 %d 处不一致 ❌" % bad,
                     bars[-1]["date"]))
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
