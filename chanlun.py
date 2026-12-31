# -*- coding: utf-8 -*-
"""缠论分析流水线：包含处理 → 分型 → 笔 → 中枢 → 背驰 → 买卖点 → 分类推演"""
import json
import os
import math

MIN_BI_PCT = 0.018       # 日线单笔最小幅度过滤
MIN_BI_PCT_WEEK = 0.04   # 周线单笔最小幅度过滤
MIN_BI_PCT_MONTH = 0.08  # 月线单笔最小幅度过滤（月线波动更大，阈值相应提高）

# R494: 背驰面积比阈值 —— 相邻同向结构价格创新极值、但 MACD 面积萎缩到前者的 85% 以下 ⇒ 记为背驰。
# 原本 4 处硬编码 0.85（笔级 find_beichi 2 处 + 段级 find_beichi_segment 2 处）提为常量，
# 是为了让**展示层引用同一来源**：report.py 要在「今日结构信号」横幅里把这条阈值画成条形刻度
# 并写进表头，若在展示层另写一遍 0.85 就是第二份副本 —— 判据一旦调整，图上的刻度会与引擎
# 实际判据静默不一致（规则 20）。★ 数值未变，纯重构，无正确性影响。
BC_AREA_RATIO_TH = 0.85

# 牛/熊情景集合（与 report.SC_BULL/SC_BEAR 对齐）。R161 上移至模块顶部作单一来源，
# 供 classify/forecast_confidence/_polarity 等处引用，杜绝多处内联定义造成的口径分裂
# （历史上因集合不完整已修 3 处 bug：R159 _base_p、R160 KPI 与 trend_type 护栏）。
# R165: 补全「无中枢·向上/向下笔」(classify 在 pos==无中枢 时产出, detail 明确"暂按笔级别多/空头对待"),
# 此前漏进常量→_polarity/_path_targets 静默返回中性(main_dir=0), 与文字意图矛盾。统一单一来源。
SC_BULL = ("多头延续", "中枢震荡偏多", "高位整理未破前高", "背驰见底机会", "无中枢·向上笔")
SC_BEAR = ("背驰见顶风险", "中枢震荡偏空", "弱势反弹", "反弹未回中枢", "空头延续", "无中枢·向下笔")


# ---------- MACD ----------
def ema(values, period):
    # R165: 空序列防御——analyze([]) 等退化输入会令 values[0] 抛 IndexError; 空入空出保持下游安全
    if not values:
        return []
    k = 2.0 / (period + 1)
    out = []
    e = values[0]
    for v in values:
        e = v * k + e * (1 - k)
        out.append(e)
    return out


def macd(closes):
    e12 = ema(closes, 12)
    e26 = ema(closes, 26)
    dif = [a - b for a, b in zip(e12, e26)]
    dea = ema(dif, 9)
    hist = [(d - s) * 2 for d, s in zip(dif, dea)]
    return dif, dea, hist


# ---------- 1. K线包含处理 ----------
def merge_inclusion(klines):
    """返回合并后的K线列表 [{date,high,low,idx_start,idx_end}]"""
    merged = []
    for i, k in enumerate(klines):
        bar = {"date": k["date"], "high": k["high"], "low": k["low"],
               "idx_start": i, "idx_end": i}
        if len(merged) >= 2:
            prev, cur = merged[-1], bar
            contained = (prev["high"] >= cur["high"] and prev["low"] <= cur["low"]) or \
                        (prev["high"] <= cur["high"] and prev["low"] >= cur["low"])
            if contained:
                # 方向由再前一根决定
                direction = 1 if merged[-1]["high"] > merged[-2]["high"] else -1
                if direction == 1:  # 向上取高高
                    prev["high"] = max(prev["high"], cur["high"])
                    prev["low"] = max(prev["low"], cur["low"])
                else:  # 向下取低低
                    prev["high"] = min(prev["high"], cur["high"])
                    prev["low"] = min(prev["low"], cur["low"])
                prev["idx_end"] = i
                prev["date"] = k["date"]
                continue
        merged.append(bar)
    return merged


# ---------- 2. 顶底分型 ----------
def find_fractals(merged):
    tops, bottoms = [], []
    for i in range(1, len(merged) - 1):
        a, b, c = merged[i - 1], merged[i], merged[i + 1]
        # 改用 >= 处理"相等高点/低点"：避免严格 > 漏判平顶/平底分型（#10）
        if b["high"] >= a["high"] and b["high"] >= c["high"] and \
           b["low"] >= a["low"] and b["low"] >= c["low"]:
            tops.append(i)
        if b["low"] <= a["low"] and b["low"] <= c["low"] and \
           b["high"] <= a["high"] and b["high"] <= c["high"]:
            bottoms.append(i)
    return tops, bottoms


# ---------- 3. 笔 ----------
def build_bi(merged, min_pct=MIN_BI_PCT):
    tops, bottoms = find_fractals(merged)
    top_set, bot_set = set(tops), set(bottoms)
    candidates = []  # (merged_idx, type) type: 1=顶 -1=底
    for i in sorted(tops + bottoms):
        candidates.append((i, 1 if i in top_set else -1))

    bis = []  # {start_idx, end_idx, dir, high, low}
    if not candidates:
        return bis
    # 从第一个分型开始，顶底交替
    seq = []
    for idx, t in candidates:
        if not seq:
            seq.append((idx, t))
            continue
        li, lt = seq[-1]
        if t == lt:
            # 同类分型：保留更极值者
            if t == 1 and merged[idx]["high"] >= merged[li]["high"]:
                seq[-1] = (idx, t)
            elif t == -1 and merged[idx]["low"] <= merged[li]["low"]:
                seq[-1] = (idx, t)
        else:
            # 交替：要求间隔至少1根独立K线 + 幅度过滤
            gap = idx - li
            if lt == 1:
                amp = (merged[li]["high"] - merged[idx]["low"]) / (merged[li]["high"] or 1e-9)   # R324: 分母零守卫(fuzz 2万例命中 float division by zero, 与 R278 同族)
            else:
                amp = (merged[idx]["high"] - merged[li]["low"]) / (merged[li]["low"] or 1e-9)   # R324: 同上
            if gap >= 2 and amp >= min_pct:
                seq.append((idx, t))
            else:
                # 交替但不满足间隔(>=2根独立K)/幅度(min_pct)约束：跳过，不强行新增伪笔；
                # 后续若出现更极值的同类型分型，会在上方「同类保留极值」分支吸收，笔划分保持稳健
                pass
    for j in range(1, len(seq)):
        (i0, t0), (i1, t1) = seq[j - 1], seq[j]
        d = 1 if t0 == -1 else -1  # 底->顶 为向上笔
        hi = max(merged[i0]["high"], merged[i1]["high"])
        lo = min(merged[i0]["low"], merged[i1]["low"])
        bis.append({
            "start": i0, "end": i1, "dir": d,
            "start_price": merged[i0]["low"] if d == 1 else merged[i0]["high"],
            "end_price": merged[i1]["high"] if d == 1 else merged[i1]["low"],
            "high": hi, "low": lo,
            "date_start": merged[i0]["date"], "date_end": merged[i1]["date"],
        })
    return bis


# ---------- 4. 笔中枢 ----------
def build_zhongshu(bis):
    zss = []
    i = 0
    while i + 2 < len(bis):
        b1, b2, b3 = bis[i], bis[i + 1], bis[i + 2]
        zg = min(b1["high"], b2["high"], b3["high"])
        zd = max(b1["low"], b2["low"], b3["low"])
        if zg > zd:
            zs = {"start": b1["start"], "end": b3["end"], "zg": zg, "zd": zd,
                  "gg": max(b1["high"], b2["high"], b3["high"]),
                  "dd": min(b1["low"], b2["low"], b3["low"]),
                  "date_start": b1["date_start"], "date_end": b3["date_end"],
                  "count": 3, "extension": False}
            j = i + 3
            while j < len(bis):
                b = bis[j]
                # 与新笔有重叠则扩展
                if min(b["high"], zs["zg"]) > max(b["low"], zs["zd"]):
                    zs["end"] = b["end"]
                    zs["date_end"] = b["date_end"]
                    zs["count"] += 1
                    zs["gg"] = max(zs["gg"], b["high"])
                    zs["dd"] = min(zs["dd"], b["low"])
                    j += 1
                else:
                    break
            # 中枢延伸：构成笔数 ≥9（缠论中一个中枢内连续 ≥9 笔视为延伸，级别升级信号）
            zs["extension"] = zs["count"] >= 9
            zss.append(zs)
            i = j
        else:
            i += 1
    return zss


# ---------- 5. 背驰 ----------
def bi_macd_area(bi, hist, merged):
    s, e = merged[bi["start"]]["idx_start"], merged[bi["end"]]["idx_end"]
    if e < s:
        s, e = e, s
    seg = hist[s:e + 1]
    if bi["dir"] == 1:
        return sum(v for v in seg if v > 0)
    return abs(sum(v for v in seg if v < 0))


def find_beichi(bis, hist, merged):
    """返回 [{bi_index, type}] type: top/bottom"""
    out = []
    for i in range(2, len(bis)):
        cur = bis[i]
        # 找前一同向笔
        prev = None
        for j in range(i - 2, -1, -2):
            prev = bis[j]
            break
        if prev is None or prev["dir"] != cur["dir"]:
            continue
        a_cur = bi_macd_area(cur, hist, merged)
        a_prev = bi_macd_area(prev, hist, merged)
        # R515: ★★ 零面积退化守卫 —— 旧实现只防 a_prev<=0，不防 a_cur==0。
        #   bi_macd_area 只累加**与笔方向同号**的 MACD 柱 ⇒ 若该笔区间内柱子全为反号
        #   （价格在涨但 DIF 全程低于 DEA，典型"底部反转初期"形态），面积恒为 0，
        #   比值恒 0 ⇒ 无条件满足 a_cur < a_prev*0.85 ⇒ **假背驰**。
        #   实证(2026-09-22 线上产物)：5 指数×日/周/月 共 142 条笔级背驰中 15 条(10.6%)
        #   零面积；radar 87 个信号中 5 个(5.7%) area=0。这些笔的价格变动多为大涨
        #   (+4.5%~+21.4%)、vol_ratio 多为 >1（量能放大）⇒ 与"力度衰竭"直接矛盾。
        #   后果实例：上证周线 bi#37(3794.68→4258.86, +12.2%) 被判顶背驰 ⇒ 周线情景
        #   「背驰见顶风险」，且页面 detail 显示"面积比 0.00"。
        #   判据：**两段都须有非零面积**，比值才有意义。本守卫只删不增（有界）。
        if a_cur <= 0 or a_prev <= 0:
            continue
        if cur["dir"] == 1 and cur["end_price"] > prev["end_price"] and a_cur < a_prev * BC_AREA_RATIO_TH:
            out.append({"bi_index": i, "type": "top", "area_ratio": a_cur / a_prev})
        if cur["dir"] == -1 and cur["end_price"] < prev["end_price"] and a_cur < a_prev * BC_AREA_RATIO_TH:
            out.append({"bi_index": i, "type": "bottom", "area_ratio": a_cur / a_prev})
    return out


def classify_beichi_type(beichis, bis, zss):
    """背驰级别判定（缠论核心框架，此前缺失）：
    趋势背驰 —— 背驰笔之前已有 ≥2 个同向趋势中枢（本级别趋势已走出至少两段同向中枢），
                是缠论中「大级别转折」的高胜率信号，级别最大。
    盘整背驰 —— 背驰笔之前仅有 1 个中枢（背驰发生在单中枢盘整内部），转折级别小、
                多为中枢震荡的折返，可靠性远低于趋势背驰。
    新生     —— 背驰笔之前无已完成中枢（趋势尚未成型），仅作 nascent 标注。
    该级别直接影响买卖点可信度：趋势背驰的一类买卖点是教科书级高确定性入场/离场点。"""
    # 首笔方向反查表: 中枢第一笔 dir 判中枢"中继方向"(上涨中继=[上-下-上] 首笔 dir=1, 下跌中继=[下-上-下] 首笔 dir=-1)。
    # 建表一次供全循环 O(1) 反查。zs["start"] 在 build_zhongshu 扩展时不变(恒为首笔 merged 起点)。
    _first_dir = {b["start"]: b["dir"] for b in bis}
    for bc in beichis:
        i = bc["bi_index"]
        if i < 0 or i >= len(bis):
            bc["bc_type"] = ""
            continue
        bi = bis[i]
        # 已完成且结束于本笔之前的中枢数量（合并索引口径，与 find_signals 一致）
        prev_zs = [z for z in zss if z["end"] < bi["start"]]
        # R324: 趋势背驰须 ≥2 个【同向】中枢(docstring 既有契约, 代码此前漏同向过滤)——
        # 底背驰须前有 ≥2 个下跌中继中枢(dir=-1), 顶背驰须 ≥2 个上涨中继(dir=1);
        # 跨级震荡(一上一下)后被夸大为"趋势背驰·大级别转折"是误标 → 降级盘整背驰。
        _want = -1 if bc["type"] == "bottom" else 1
        _same = sum(1 for z in prev_zs if _first_dir.get(z["start"]) == _want)
        if _same >= 2:
            bc["bc_type"] = "趋势背驰"
        elif prev_zs:
            bc["bc_type"] = "盘整背驰"
        else:
            bc["bc_type"] = ""
    return beichis


# ---------- 5b. 走势段（笔的同向序列聚合）与段级背驰 ----------
def build_segments(bis, zss=None, min_zigzag=0.06):
    """走势段（更高一级结构）：在笔端点序列上做高阶 zigzag 聚合。

    笔必然顶底交替，若仅按"同向合并"聚合，每段只等于单笔，段背驰会与笔背驰完全等价、
    毫无增量。这里取所有笔的端点价序列，仅在反向突破前极值超过 ``min_zigzag``（默认 6%）
    时才确认一个新腿——这样会把小于阈值的次级折返"吸收"进同一腿，得到更大级别、更少、
    更平滑的走势腿。相邻同向腿之间必隔一个反向腿，段背驰才是跨级别的更高一层背离信号。

    ``zss`` 参数保留以备将来做"中枢连接段"细化，当前 zigzag 聚合不依赖它。
    """
    if not bis:
        return []
    if len(bis) < 3:
        return [{"dir": bis[0]["dir"], "start": bis[0]["start"], "end": bis[-1]["end"],
                 "start_price": bis[0]["start_price"], "end_price": bis[-1]["end_price"],
                 "high": max(b["high"] for b in bis), "low": min(b["low"] for b in bis)}]
    # 笔端点序列：(笔末端 merged 索引, 末端价)
    pts = [(b["end"], b["end_price"]) for b in bis]
    extremes = [pts[0]]
    trend = 1 if pts[1][1] >= pts[0][1] else -1
    for k in range(1, len(pts)):
        pr = pts[k][1]
        if trend == 1:
            if pr >= extremes[-1][1]:
                extremes[-1] = pts[k]
            elif pr <= extremes[-1][1] * (1 - min_zigzag):
                extremes.append(pts[k])
                trend = -1
        else:
            if pr <= extremes[-1][1]:
                extremes[-1] = pts[k]
            elif pr >= extremes[-1][1] * (1 + min_zigzag):
                extremes.append(pts[k])
                trend = 1
    if len(extremes) < 2:
        return [{"dir": bis[0]["dir"], "start": bis[0]["start"], "end": bis[-1]["end"],
                 "start_price": bis[0]["start_price"], "end_price": bis[-1]["end_price"],
                 "high": max(b["high"] for b in bis), "low": min(b["low"] for b in bis)}]
    segs = []
    for a, b in zip(extremes[:-1], extremes[1:]):
        i0, p0 = a
        i1, p1 = b
        chunk = [x for x in bis if i0 <= x["end"] <= i1]
        if not chunk:
            continue
        d = 1 if p1 >= p0 else -1
        segs.append({
            # R472: 起点必须取**本段的极值点本身**（chunk[0]["end"] 恒 == i0），原实现取
            # chunk[0]["start"]（= 第一笔的起点 = **上一段的终点**），等于把每段起点前移
            # 一整笔、使相邻线段区间互相重叠。实测 5 指数段间接续率
            # 0/33 · 0/54 · 0/74 · 0/36 · 0/56 —— **全部断裂**（线段定义上必须首尾相接，
            # 正确应为 100%）；并连带使 seg_macd_area 的面积区间多算上一笔、
            # find_beichi_segment 的段背驰判定整体偏移。start_price 同理取 p0
            # （原取 chunk[0]["start_price"] = 上一个笔端点价），这正是旧数据里
            # 「dir=+1 而 start_price > end_price」自相矛盾的来源（dir 本就用 p0/p1 判）。
            "dir": d, "start": i0, "end": i1,
            "start_price": p0, "end_price": p1,
            "high": max(c["high"] for c in chunk),
            "low": min(c["low"] for c in chunk),
        })
    return segs


def seg_macd_area(seg, hist, merged):
    s = merged[seg["start"]]["idx_start"]
    e = merged[seg["end"]]["idx_end"]
    if e < s:
        s, e = e, s
    segm = hist[s:e + 1]
    if seg["dir"] == 1:
        return sum(v for v in segm if v > 0)
    return abs(sum(v for v in segm if v < 0))


def find_beichi_segment(segs, hist, merged):
    """段级背驰：相邻同向走势段，价格创新极值但 MACD 面积萎缩 >=15%。
    段级背离比笔级更高一层，是缠论抓拐点的高胜率信号（#2）。"""
    out = []
    for i in range(2, len(segs)):
        cur = segs[i]
        prev = segs[i - 2]
        if prev["dir"] != cur["dir"]:
            continue
        a_cur = seg_macd_area(cur, hist, merged)
        a_prev = seg_macd_area(prev, hist, merged)
        # R515: 与 find_beichi 同一守卫（零面积退化 ⇒ 比值无意义 ⇒ 假背驰），
        #   实证段级 67 条中 4 条(6.0%)零面积。与会话内 R515 笔级修复同批。
        if a_cur <= 0 or a_prev <= 0:
            continue
        if cur["dir"] == 1 and cur["high"] > prev["high"] and a_cur < a_prev * BC_AREA_RATIO_TH:
            out.append({"seg_index": i, "type": "top", "area_ratio": a_cur / a_prev})
        if cur["dir"] == -1 and cur["low"] < prev["low"] and a_cur < a_prev * BC_AREA_RATIO_TH:
            out.append({"seg_index": i, "type": "bottom", "area_ratio": a_cur / a_prev})
    return out


# ---------- 5c. 跳空缺口（支撑/压力位与趋势确认信号，此前维度空白） ----------
def find_gaps(klines, min_gap=0.001):
    """跳空缺口检测（基于原始日线，前复权数据已基本抹平除权跳空，残留即真实交易日跳空）。

    向上跳空 up：当日 low > 前日 high —— 缺口区间 [前高, 当低]；
    向下跳空 down：当日 high < 前日 low —— 缺口区间 [当高, 前低]。
    回补 filled：向上缺口后续任一 K 线 low ≤ 缺口下沿(前高) → 回补（缺口被封闭）；
                向下缺口后续任一 K 线 high ≥ 缺口上沿(前低) → 回补。
                缺口上方/下方的真空区在回补前构成强支撑（向下跳空）或强压力（向上跳空），
                A 股「逢缺必补」经验规律下，未补缺口是缠论中枢之外最重要的价位锚之一。

    R540：min_gap 由 0.003 下调至 0.001（旭总 2026-10-11 反馈「9/28 向下跳空缺口是压力位，
    图上却没标」）。下调依据（三条，均有实测支撑）：
      ① 原阈值自述用途是「过滤**复权因子微调**日」—— 但本函数的唯一调用方是 analyze()，
         而 analyze() 服务的是 5 个**指数**；指数由成分股加权算出，**不存在除权跳空** ⇒ 该理由不成立。
      ② 实测（上证 1395 根 K）「未补缺口」数在 **0.10% 处饱和**：
         min_gap=0.001 → 9 个、0.0005 → 同为 9 个（再降不增）⇒ 0.1% 即"真实未补缺口"的自然下界，
         更小的缝隙全部会在短期内被回补（不构成长期价位锚）。
      ③ 原 0.3% 会漏掉**假期跳空** —— 2026-09-28（w=0.257%）与 2026-09-24（w=0.101%）双双被滤，
         而假期跳空恰是 A 股最强的支撑/压力锚（休市数日期间的情绪在开盘一次性释放）。
    返回 [{date, idx, type, top, bottom, filled}]。"""
    gaps = []
    n = len(klines)
    for i in range(1, n):
        prev, cur = klines[i - 1], klines[i]
        if cur["low"] > prev["high"]:
            top, bottom = cur["low"], prev["high"]
            if (top - bottom) / bottom < min_gap:
                continue
            filled = any(klines[j]["low"] <= bottom for j in range(i + 1, n))
            gaps.append({"date": cur["date"], "idx": i, "type": "up",
                         "top": top, "bottom": bottom, "filled": filled})
        elif cur["high"] < prev["low"]:
            top, bottom = prev["low"], cur["high"]
            if (top - bottom) / bottom < min_gap:
                continue
            filled = any(klines[j]["high"] >= top for j in range(i + 1, n))
            gaps.append({"date": cur["date"], "idx": i, "type": "down",
                         "top": top, "bottom": bottom, "filled": filled})
    return gaps


# ---------- 6. 买卖点 ----------
def find_signals(bis, zss, beichis, klines=None, merged=None):
    """买卖点体系（缠论标准定义）：
    一类：背驰拐点（底背驰=买，顶背驰=卖）。
    二类：一类之后的次低点/次高点折返——二类买=一类买之后向下折返笔末端价 > 一类买价
          （不破前低，更高低点）；二类卖=一类卖之后向上折返笔末端价 < 一类卖价（不破前高）。
          这是缠论二类的本质定义（与一类同侧的次级折返），比「落在中枢内」更严谨。
    三类：中枢完成后离去再抽，低点/高点不重新进入中枢区间——三类买=回抽低点不破 ZD
          （ep>ZD，留在中枢上方）；三类卖=反抽高点不破 ZG（ep<ZG，留在中枢下方）。
          此前用 ep>ZG / ep<ZD 过严，会把真正的三类（仅不进中枢、仍可落在中枢半区）漏判，现已修正。
    每个一类信号附带 vol_confirm：该笔量能较前一同向笔萎缩（量价背离确认）。
    """
    signals = []
    bc_map = {b["bi_index"]: b for b in beichis}
    p1_buys, p1_sells = [], []
    # 一类买卖点（背驰拐点），并携带该背驰的级别（趋势背驰/盘整背驰）——级别决定信号可信度。
    for i, b in enumerate(bis):
        vc = bc_map[i].get("vol_confirm", False) if i in bc_map else False
        if i in bc_map:
            bt_type = bc_map[i].get("bc_type", "")
            if bc_map[i]["type"] == "bottom":
                kind = "一类买点(底背驰)" + ("·趋势" if bt_type == "趋势背驰"
                                            else ("·盘整" if bt_type == "盘整背驰" else ""))
                signals.append({"bi_index": i, "kind": kind, "dir": 1,
                                "date": b["date_end"], "price": b["end_price"],
                                "vol_confirm": vc, "bc_type": bt_type})
                p1_buys.append((i, b["end_price"]))
            else:
                kind = "一类卖点(顶背驰)" + ("·趋势" if bt_type == "趋势背驰"
                                            else ("·盘整" if bt_type == "盘整背驰" else ""))
                signals.append({"bi_index": i, "kind": kind, "dir": -1,
                                "date": b["date_end"], "price": b["end_price"],
                                "vol_confirm": vc, "bc_type": bt_type})
                p1_sells.append((i, b["end_price"]))
    # 二/三类买卖点：去重为「每锚点的前若干有效折返」——缠论中二类是紧接一类后的次低/次高折返、
    # 三类是中枢离开后的首个回抽；此前逐笔判断导致长年累积出上百个冗余信号（噪声），
    # 既失真又拖垮回测读数。现改为：每个一类买卖点取其后的**前 2 支**有效折返笔
    # （R484 扩为 2 支：第 1 支 = 二类、第 2 支 = 类二，见下方依据）；
    # 每个中枢只取其离开后的首个回抽/反抽（不重新进入中枢区间）作为三类。
    # 二类买点：一类买之后，向下折返笔末端价 > 一类买价（次低，不破前低）。取前 2 支。
    # R338: 任一反向折返若破前低(end<=pr0) = 一类买点失效(底背驰被走势否定, 创新低续跌),
    # 该锚点立即终止、不再后扫 —— 原实现破低后继续后扫，会把数笔之后(数十日后)的普通折返
    # 错配成该失效一类的"二类买点"(时序错位+语义误导)。R484 扩大扫描范围时**保留**该终止律。
    # R484: 由「只取首支」改为**累计到第 2 支** —— 第 1 支仍为「二类点」（逐字不变），
    # 第 2 支为「类二点」。依据（5 指数 2021 至今、直接跑生产模块、随机基准 20 日 49.1%）：
    # 一类点之后第 k 个「不破位反向折返」的 20 日胜率 —— 第 1 次 59.3%(买)/62.9%(卖)、
    # **第 2 次 68.2%(买)/73.1%(卖, p=0.011)**、第 3 次退化到 58.8%/59.1%（合并口径
    # 第 2 次 70.8% p=0.002 显著）。⇒ **第 2 次不弱于首个、第 3 次起衰减 ⇒ 只补到第 2 次**。
    # 与段级 R483「段类点」同律（段级：76.0% → 78.3% → 54.5%）—— 两侧同一机制、同一取舍。
    # ★ 反向对照（本轮同时量化）：**三类族**第 2 次起明显退化（笔 73.1%→61.5%→56.4%；
    #   段 81.5%→66.7%→70.6%）⇒ 三类点**不**做同样扩展，两级一致。故本条只扩二类族。
    # ★ 命名让 `kind[:3]` **自带方向**（`类二买`/`类二卖`）；且不含「一类」「三类」子串 ⇒
    #   find_signals 的 `_prio` 归入二类档、attach_rr 走「近程前低」止损 —— 与二类点同族，正确。
    for idx0, pr0 in p1_buys:
        _hit = 0
        for j in range(idx0 + 1, len(bis)):
            bj = bis[j]
            if bj["dir"] != -1:          # 只看向下折返笔（次级别反向）
                continue
            if bj["end_price"] <= pr0:
                # R338: 破前低 = 一类买点被走势否定（底背驰证伪）⇒ 锚点失效、不再后扫
                break
            _hit += 1
            if _hit > 2:
                break                    # 只取到第 2 次（第 3 次起统计上退化）
            signals.append({"bi_index": j,
                            "kind": ("二类买点(次低不破)" if _hit == 1
                                     else "类二买点(二次回抽不破)"),
                            "dir": 1,
                            "date": bj["date_end"], "price": bj["end_price"],
                            "vol_confirm": False, "bc_type": ""})
    # 二类卖点：一类卖之后，向上折返笔末端价 < 一类卖价（次高，不破前高）。同律累计到第 2 支。
    # R338: 对称修复 —— 首支向上反抽若破前高(end>=pr0) = 一类卖点失效, 不再后扫错配二类。
    for idx0, pr0 in p1_sells:
        _hit = 0
        for j in range(idx0 + 1, len(bis)):
            bj = bis[j]
            if bj["dir"] != 1:           # 只看向上反抽笔（次级别反向）
                continue
            if bj["end_price"] >= pr0:
                break                    # R338: 破前高 = 一类卖点证伪 ⇒ 锚点失效
            _hit += 1
            if _hit > 2:
                break
            signals.append({"bi_index": j,
                            "kind": ("二类卖点(次高不破)" if _hit == 1
                                     else "类二卖点(二次反抽不破)"),
                            "dir": -1,
                            "date": bj["date_end"], "price": bj["end_price"],
                            "vol_confirm": False, "bc_type": ""})
    # 三类买卖点：每个中枢离开后的首个回抽/反抽（不重新进入中枢区间）。
    # 起点价约束确保笔确已「离开」中枢（回抽起点已破 ZG / 反抽起点已破 ZD），
    # 排除中枢内普通折返被误判为三类。每个中枢只取其首个三类点，避免多年累积噪声。
    for z in zss:
        for j in range(len(bis)):
            bj = bis[j]
            if bj["start"] > z["end"]:  # 笔起点在中枢结束之后（中枢已成形）
                if bj["dir"] == -1 and bj["start_price"] > z["zg"] and bj["end_price"] > z["zd"]:
                    signals.append({"bi_index": j, "kind": "三类买点(回抽不进)", "dir": 1,
                                    "date": bj["date_end"], "price": bj["end_price"],
                                    "vol_confirm": False, "bc_type": ""})
                    break
                if bj["dir"] == 1 and bj["start_price"] < z["zd"] and bj["end_price"] < z["zg"]:
                    signals.append({"bi_index": j, "kind": "三类卖点(反抽不进)", "dir": -1,
                                    "date": bj["date_end"], "price": bj["end_price"],
                                    "vol_confirm": False, "bc_type": ""})
                    break
    signals.sort(key=lambda s: s["bi_index"])
    # 信号去重（fix R97）：同一笔可能被标记为多个买卖点——（1）多个一类买点共享同一支折返笔
    # 会重复生成「二类买」；（2）一支折返笔同时满足二类与三类判定会叠加；（3）同一支笔可能满足
    # 多个中枢的三类条件被多重标记。同一 bi_index 仅保留一个信号，优先级 一类 > 三类 > 二类
    # （一类买卖点确定性最高，三类次之，二类为次级折返），消除图上叠加三角形与回测重复计数偏倚。
    _prio = lambda k: 0 if "一类" in k else (1 if "三类" in k else 2)
    _seen = {}
    _dedup = []
    for s in signals:
        i = s["bi_index"]
        if i in _seen:
            if _prio(s["kind"]) < _prio(_seen[i]["kind"]):
                for n, x in enumerate(_dedup):
                    if x["bi_index"] == i:
                        _dedup[n] = s
                        _seen[i] = s
                        break
        else:
            _seen[i] = s
            _dedup.append(s)
    signals = _dedup
    # R478: R:R 计算抽成 attach_rr() 供**笔级与段级**共用（单一来源，防两份数学漂移）。
    # 抽取是纯搬移：缩进未变（函数体 for 在 4 空格、循环体仍在 8 空格），笔级输出逐字节不变
    # —— 已用「同数据跑 find_signals 前后 diff」实证（见 _dbg/r478/unit_rr_refactor.py）。
    return attach_rr(signals, bis, zss, klines, merged)


def attach_rr(signals, bis, zss, klines, merged):
    """风险收益比（R:R）量化——缠论实战必备：每个买卖点须有明确止损位与目标位才算完整交易计划。
    止损（stop）：买点取该点之前「局部前低」（最近 30 笔窗口内的笔末端最低价）下破一点点；
      卖点取局部前高上破一点点。窗口限制至关重要——此前误用全历史最低点导致止损远低于现价、
      R:R 被严重压低失真（实测中位仅 0.3）；缠论止损是「跌破近期前低/中枢下沿」，非数年极值。
      若窗口内无更低/更高参考（买点即新低），则用价位 ±3% 默认止损，保证 risk>0。
    目标（target）：取该笔之前最近已完成中枢的 ZG（买点向上空间第一目标）/ ZD（卖点向下空间第一目标）；
      无中枢时用价位 ±6% 默认目标。R:R = reward / risk，并按阈值给「值博率」标签（优/良/中/差）。
    原地写入 s["stop"]/s["target"]/s["rr"]/s["quality"]/s["rr_capped"]，并返回 signals。
    调用约束：signals 里每条的 bi_index 必须是 bis 的下标（笔级/段级同构，段级锚点也是笔）。
    """
    _LOOK = 30  # 局部前低/前高窗口（日线约 30 笔≈1.5 个月，捕捉近期结构而非历史极值）
    _RR_CAP = 6.0  # R:R 封顶：超出部分为多年极值噪声锚定，对交易计划无意义（此前出现 16~31 倍失真）
    for s in signals:
        i = s["bi_index"]
        bj = bis[i]
        price = s["price"]
        _prev = bis[max(0, i - _LOOK):i]
        # 近程摆动极值：最近 30 笔的真实高低点（b["high"]/b["low"] 为整笔区间极值），
        # 作为贴合当前结构的"最近阻力/支撑"。此前用 z_prev 历史极值中枢锚定目标，
        # 会把多年高/低位（如卖点 target=2022 年低点）纳入，导致 16~31 倍失真 R:R。
        prev_hi = max((b["high"] for b in _prev), default=price)
        prev_lo = min((b["low"] for b in _prev), default=price)
        z_prev = None
        # R480: 信号可自带**锚定中枢**（`zs_ref`）—— 段级三类点必须锚在**段级**中枢的下沿/上沿，
        # 用笔中枢会把止损位放到错误的级别上。缺省（键不存在）⇒ 走原逻辑，笔级与段级
        # 一类/二类的 stop/target/rr **逐字节不变**（已用 R480 零回归对照实证）。
        if s.get("zs_ref"):
            z_prev = s["zs_ref"]
        else:
            for z in zss:
                if z["end"] <= bj["start"]:
                    z_prev = z
        if s["dir"] == 1:  # 买点
            # 三类买（回抽不进中枢）：价格已在中枢上方，止损看「跌破中枢下沿 ZD」而非久远前低；
            # R480: "段三" 同样走此分支 —— kind 是「段三买点(回抽不进段中枢)」，其中「三类」
            # 二字不相邻，用 `"三类" in kind` **匹配不到** ⇒ 会错走普通分支、把止损锚到近程前低，
            # 丢掉的正是三类点最重要的「跌破中枢即证伪」语义。
            if ("三类" in s["kind"] or "段三" in s["kind"]) and z_prev:
                stop = z_prev["zd"] * 0.99
            else:
                stop = prev_lo * 0.99 if prev_lo < price else price * 0.97
            # 目标：近程摆动高点优先；仅当最近中枢上沿 ZG 在合理距离内(≤现价20%)才纳入，
            # 避免锚到多年极值高位；再叠加「中枢高度×0.618」斐波扩展作更高目标候选（#预测优化·C），
            # 最终受 ≤6 倍 R:R 封顶约束。
            tgt = max(price * 1.06, prev_hi)
            if z_prev and z_prev["zg"] <= price * 1.20:
                tgt = max(tgt, z_prev["zg"])
            if z_prev:
                _zh = z_prev["zg"] - z_prev["zd"]
                tgt = max(tgt, z_prev["zg"] + _zh * 0.618 * 0.9)
            target = tgt
        else:  # 卖点
            # R480: "段三" 与 "三类" 同分支（理由见上方买点处的注释）
            if ("三类" in s["kind"] or "段三" in s["kind"]) and z_prev:
                stop = z_prev["zg"] * 1.01
            else:
                stop = prev_hi * 1.01 if prev_hi > price else price * 1.03
            tgt = min(price * 0.94, prev_lo)
            if z_prev and z_prev["zd"] >= price * 0.80:
                tgt = min(tgt, z_prev["zd"])
            if z_prev:
                _zh = z_prev["zg"] - z_prev["zd"]
                tgt = min(tgt, z_prev["zd"] - _zh * 0.618 * 0.9)
            target = tgt
        # 波动率自适应止损（#预测优化·C）：叠加 1.5×ATR(14) 缓冲，避免窄幅震荡被毛刺扫损。
        # 仅当 klines/merged 传入且笔末索引足够才启用，否则退回结构止损。买点取更靠下(更宽松)、
        # 卖点取更靠上(更宽松)，使止损不被近期噪声击穿却不过度远离现价。
        if klines is not None and merged is not None:
            _e = merged[bj["end"]]["idx_end"]
            if _e >= 13:
                _trs = []
                for _j in range(max(1, _e - 13), _e + 1):
                    _h, _l, _c0 = klines[_j]["high"], klines[_j]["low"], klines[_j - 1]["close"]
                    _trs.append(max(_h - _l, abs(_h - _c0), abs(_l - _c0)))
                _atr = sum(_trs) / len(_trs) if _trs else 0.0
                if s["dir"] == 1:
                    stop = min(stop, price - 1.5 * _atr)
                else:
                    stop = max(stop, price + 1.5 * _atr)
        risk = abs(price - stop)
        # R:R 封顶（#29·修复失真）：折算目标不得使风险收益比超过 _RR_CAP，
        # 超出部分为多年极值噪声，对交易计划无意义且严重误导（此前 16~31 倍）。
        if s["dir"] == 1:
            target = min(target, price + risk * _RR_CAP)
        else:
            target = max(target, price - risk * _RR_CAP)
        # 透明度标记(R109): 目标被 _RR_CAP 封顶时, 真实 R:R 可能远高于 6(近程摆动极值锚定的
        # 合法高值博率 setup); 标注供看板显示「≥6.0」, 避免把封顶值误读为精确 6.0。
        s["rr_capped"] = (abs(target - tgt) > 1e-9)
        reward = abs(target - price)
        rr = reward / risk if risk > 0 else None
        s["stop"] = round(stop, 2)
        s["target"] = round(target, 2)
        s["rr"] = round(rr, 2) if rr is not None and rr > 0 else None
        if s["rr"] is None:
            s["quality"] = "—"
        elif s["rr"] >= 2.5:
            s["quality"] = "优"
        elif s["rr"] >= 1.5:
            s["quality"] = "良"
        elif s["rr"] >= 1.0:
            s["quality"] = "中"
        else:
            s["quality"] = "差"
    return signals


# ---------- 6b. 段级（线段级别）买卖点 ----------
SEG_LAG_LOOKBACK = 400   # 段二类：一类段之后「次级别首个反向折返」的搜索上限（笔数，防御式上限）


def build_seg_zhongshu(segments, merged):
    """在线段序列上重构「段级中枢」（R480）。

    与笔中枢**同构**：连续 3 条线段的重叠区间即段级中枢，其后线段有重叠则扩展
    （含 ≥9 段延伸标记）。实现上**直接复用 `build_zhongshu`** —— `segments` 的元素与
    笔在字段上同构（`start`/`end`/`high`/`low`/`start_price`/`end_price`），唯一差别是
    `build_zhongshu` 会读 `date_start`/`date_end` ⇒ 这里补上。

    ⚠ 本函数**只服务于段级三类点**的判断，不改动任何既有结构：笔中枢 `zss` 仍由
    `build_zhongshu(bis)` 产出，图上中枢区间/分类推演的读数**不受影响**。
    """
    if not segments:
        return []
    _segs = []
    for s in segments:
        t = dict(s)
        t["date_start"] = merged[s["start"]]["date"]
        t["date_end"] = merged[s["end"]]["date"]
        _segs.append(t)
    return build_zhongshu(_segs)


def find_seg_signals(bis_done, segments, seg_beichi, zss, klines, merged):
    """段级（线段级别）买卖点 —— 级别联立的第二个级别（R478 新增）。

    **为什么需要**：缠论是级别递归体系（笔 → 线段 → 走势类型）。此前引擎只产出**笔级**
    一/二/三类买卖点；线段级别仅把段端点当「结构参照位」画出来（label 形如「段底·背驰」，
    优先级 0，与买卖点冲突时让位），**不产生任何买卖点信号**。实测后果（R478）：

      ① 段底背驰（= 段级一类买点）之后的「次级别首个回抽不破前低」（= 段级二类买点）
         **系统性缺失** —— 二类点只以**笔级**一类买为锚，段级锚点压根不在锚点集合里。
         上证 4 例全漏：2022-05-10 / 2024-03-28 / 2025-05-28 / **2026-07-30**
         （末例低点 3767.50 > 07-20 段底 3741.11 ⇒ 标准段级二类买点，正是用户红框 A）。
      ② 对称地，段顶背驰（05-14 4258.86）之后的次级别回抽（06-23 4175.35）**恰好**被
         `_seg2_label` 覆盖成「段顶·次高」，但那只因为它同时是**段端点**；段底那次回抽
         落在**笔**端点（07-30）就漏了 ⇒ 同一机制两侧表现不一致，根因是把「折返」写成
         必须由**段**充当（缠论要求的是**次级别**折返，即笔）。
      ③ 段级背驰点本身也从未作为**买卖点**出现在图上。

    定义（与笔级同构，级别换成线段）：
      段一类买/卖点 = 线段级背驰端点（段底背驰 = 买；段顶背驰 = 卖）。
      段二类买/卖点 = 段一类之后**次级别（笔）首个反向折返**不破前极值
                      （段底背驰后首支向下笔低点 > 段底价；破则锚点失效、不再后扫 —— 与
                      find_signals 的 R338 语义一致，避免把数十日后的普通折返错配成二类）。
      段三类买/卖点 = **段级中枢**形成后，次级别（笔）回抽/反抽**不重新进入**段级中枢区间
                      （R480 补齐；定义与笔级三类点逐字同构，只把「笔中枢」换成「段级中枢」、
                      把「离开-回抽」的级别升一层。**段级中枢由 build_seg_zhongshu 在线段序列
                      上重构**，此前 R478 因缺这一步而整族缺失）。

    未来函数防护：段端点所在笔必须是**已完成笔**（bis_done 内）。最后一段若仍挂在未完成笔上，
    该段不产出信号（原「段底·背驰」结构参照位不受影响 —— 那是结构标注，不是交易信号）。
    三类点的回抽体同样只在 `bis_done` 里取，且要求其起点晚于段级中枢的结束 ⇒ 天然落在过去。

    返回与笔级信号同构（bi_index 指向 bis 下标），可直接喂 attach_rr()。
    """
    if not segments:
        return []
    end2bi = {}
    for i, b in enumerate(bis_done):
        end2bi.setdefault(b["end"], i)      # merged 索引 → 已完成笔下标
    raw = []
    # ── R480: 段级三类买卖点（段级中枢的「离开-回抽」）──────────────────────────
    # 判定逐字照抄 find_signals 的笔级三类点（第 434~447 行），只把中枢来源从「笔中枢」
    # 换成「段级中枢」、把回抽体从「笔」保持不变（段级的次级别就是笔）。
    # 每个段级中枢只取其离开后的**首个**有效回抽（与笔级同律，避免多年累积噪声）。
    # 实测（5 指数 2021 至今日线）：段级中枢 39 个 → 三类点 34 条，其中 18 条与笔级三类点
    # **同坐标**（图上按既有机制合并成「3买·段3买」），16 条为纯增量。
    for z in build_seg_zhongshu(segments, merged):
        for j in range(len(bis_done)):
            bj = bis_done[j]
            if bj["start"] > z["end"]:      # 笔起点在段级中枢结束之后
                if bj["dir"] == -1 and bj["start_price"] > z["zg"] and bj["end_price"] > z["zd"]:
                    raw.append({"bi_index": j, "kind": "段三买点(回抽不进段中枢)", "dir": 1,
                                "date": bj["date_end"], "price": bj["end_price"],
                                "vol_confirm": False, "bc_type": "", "level": "seg",
                                # ★ 自带锚定中枢：attach_rr 据此把止损锚在**段级**中枢下沿，
                                #   而不是笔中枢（否则级别错配，止损位无意义）。
                                "zs_ref": {"zg": z["zg"], "zd": z["zd"], "end": z["end"]}})
                    break
                if bj["dir"] == 1 and bj["start_price"] < z["zd"] and bj["end_price"] < z["zg"]:
                    raw.append({"bi_index": j, "kind": "段三卖点(反抽不进段中枢)", "dir": -1,
                                "date": bj["date_end"], "price": bj["end_price"],
                                "vol_confirm": False, "bc_type": "", "level": "seg",
                                "zs_ref": {"zg": z["zg"], "zd": z["zd"], "end": z["end"]}})
                    break
    for sb in (seg_beichi or []):
        si = sb.get("seg_index")
        if si is None or si < 0 or si >= len(segments):
            continue
        sg = segments[si]
        ai = end2bi.get(sg["end"])
        if ai is None:
            continue                        # 端点笔未完成 / 对不齐 ⇒ 跳过（未来函数防护）
        anchor = bis_done[ai]
        typ = sb.get("type")
        vc = bool(sb.get("vol_confirm", False))
        if typ == "top":
            if anchor["dir"] != 1:
                continue
            raw.append({"bi_index": ai, "kind": "段一卖点(段顶背驰)", "dir": -1,
                        "date": anchor["date_end"], "price": anchor["end_price"],
                        "vol_confirm": vc, "bc_type": "段级顶背驰", "level": "seg",
                        "anchor_seg": si})
            want, is_buy = 1, False         # 段二类卖：首个向上折返，高点 < 段顶价
        elif typ == "bottom":
            if anchor["dir"] != -1:
                continue
            raw.append({"bi_index": ai, "kind": "段一买点(段底背驰)", "dir": 1,
                        "date": anchor["date_end"], "price": anchor["end_price"],
                        "vol_confirm": vc, "bc_type": "段级底背驰", "level": "seg",
                        "anchor_seg": si})
            want, is_buy = -1, True         # 段二类买：首个向下折返，低点 > 段底价
        else:
            continue
        pr0 = anchor["end_price"]
        _lim = min(len(bis_done), ai + 1 + SEG_LAG_LOOKBACK)
        # R483: 第 1 支反向折返 = 段二类点（原有，逐位不变）；若它**未破位**，
        #       再取**第 2 支** = 「段类二点」（类二买 / 类二卖）。
        #       实测（5 指数 2021 至今，n=23）：第 1 次回抽 20 日胜率 76.0% / 均 +3.09%、
        #       第 2 次 **78.3% / +4.40%**，两者都显著高于随机基准（49.1% / +0.22%）；
        #       第 3 次起衰减到基准（54.5%、60 日仅 40.9%）⇒ **只取到第 2 次为止**。
        #       任一反向折返破位 = 锚点失效，立即终止（与原有「首支破位即终止」同律）。
        #       ★ 命名让 `kind[:3]` **自带方向**（`段类买` / `段类卖`）—— report.py 用
        #       `kind[:3]` 查 `_KIND_SHORT`；若命名成「段二类买」则前 3 字「段二类」买卖
        #       同串，会静默取到同一短名（R480 的 `kind[:3]` 同类坑）。
        _hit = 0
        for k in range(ai + 1, _lim):
            bk = bis_done[k]
            if bk["dir"] != want:
                continue
            ep = bk["end_price"]
            ok = (ep > pr0) if is_buy else (ep < pr0)
            if not ok:
                break                       # 破位 = 锚点失效，不再后扫
            _hit += 1
            if _hit == 1:
                kind = "段二买点(次低不破)" if is_buy else "段二卖点(次高不破)"
            elif _hit == 2:
                kind = "段类买点(二次回抽不破)" if is_buy else "段类卖点(二次反抽不破)"
            else:
                break
            raw.append({"bi_index": k, "kind": kind,
                        "dir": 1 if is_buy else -1,
                        "date": bk["date_end"], "price": ep,
                        "vol_confirm": False, "bc_type": "", "level": "seg",
                        "anchor_seg": si})
            if _hit >= 2:
                break                       # 只取到第 2 次（第 3 次起统计上退化）
    # 去重：同一支笔可能被多个段锚点选中（一类优先，与 find_signals 的 _prio 同序）
    def _prio(k):
        # R480: 加入段三点后，优先级为 一类 > 三类 > 二类 —— 与 find_signals 的
        # `_prio = lambda k: 0 if "一类" in k else (1 if "三类" in k else 2)` 逐字同序。
        # 「段一 > 段二」的相对顺序未变 ⇒ 无段三点参与冲突时输出与 R478 逐字节一致。
        return 0 if "段一" in k else (1 if "段三" in k else 2)

    _seen, dedup = {}, []
    for s in sorted(raw, key=lambda x: (x["bi_index"], _prio(x["kind"]))):
        i = s["bi_index"]
        if i in _seen:
            if _prio(s["kind"]) < _prio(_seen[i]["kind"]):
                dedup[dedup.index(_seen[i])] = s
                _seen[i] = s
        else:
            _seen[i] = s
            dedup.append(s)
    return attach_rr(dedup, bis_done, zss, klines, merged)


# ---------- 7. 分类推演 ----------
# R492: 段级背驰「当前是否仍然有效」的活跃窗口（单位 = 段数，自末段往回数）。
# 依据：find_beichi_segment 扫 range(2, len(segs)) **含最后一项** ⇒ 某条段级背驰刚出现时
# 必然锚在末段（gap=0，R487 实测买 30/30、卖 19/19 全为 0），此后每生成一个新段 gap +1。
# 取 2 = 末段与其前 2 段（≈ 结构上仍在"最近一轮"内）。⚠ 这是**语义口径**而非拟合参数：
# 它回答"当下还有没有一条段级背驰在起作用"，不是"历史上有没有出现过"。
SEG_BC_ACTIVE_GAP = 2
# R495: 段级背驰「新鲜度」阈值（单位 = **交易日**，端点距末根 ≤ N 根）。
# ★ 与 SEG_BC_ACTIVE_GAP 回答的是**不同**问题，两者不可互换：
#     SEG_BC_ACTIVE_GAP = 结构活跃度（自末段往回数的**段数**）—— 当下还有没有段级背驰在起作用
#     SEG_BC_FRESH_DAYS = 时间新鲜度（端点距末根的**交易日根数**）—— 它是不是刚刚才出现
#   实测可差 90 倍量级：上证 2026-09-18 那条活跃段级底背驰 gap=1（结构上"就在最近一轮"）
#   而 days=44（时间上已是 44 个交易日前）—— 只报 gap 用户会误读成"昨天刚出的"。
# 语义依据：段级背驰刚出现时必然锚在末段且端点≈末根（R487 实测出现日只比段端点晚 1 个
# 交易日），故新鲜度是"这条背驰值不值得今天看"的直接判据。取 5 = 一个交易周。
# ★ R526 更正（规则 109 / 78：定量断言必须先扫同表反例，且同一事实的各出口必须同口径）——
#   250 根 × 5 指数实测（探针 `_dbg/r526/r526_segbc_{lag,anchor}.py`），R487 的两个数字里
#   **只有第一个不成立**：
#     · 「出现日只比段端点晚 1 个交易日」：**绝对化不成立** —— lag=1 占 85.19%（23/27）、
#       lag=2 占 14.81%（4/27），最大 2 日；
#     · 「100% 锚在末段」：**成立** —— 出现那一刻 27/27 全为 gap=0（与本行 R487 的
#       「买 30/30、卖 19/19」同总体）。★ 用「出现后仍留在窗口内的 122 条可显示行」去量会得
#       92.62%，那是**另一个总体**（信号随新段生成而外移），不可用来否定"出现时"的断言。
#   且出现时该段**必定未闭合**（27/27 closed=0）⇒ 端点价 / 面积比会随段延伸而变
#   （`r526_segbc_drift.py`：18 对中 6 对变动，端点价最大位移 5.4%、面积比最大 11.5×，
#   0 对跨越 0.85 阈值）。
#   ⇒ 阈值 5 仍然站得住（新鲜度问的是"端点离最新一根多远"，与上述比例无关），**不改判据**；
#     只把主界面/雷达的披露文案改成实测口径 + 补「未确认」说明（规则 112）。
# ★ 单一来源：主界面 report.py 的「新」标识与雷达 scan_radar.py 的背驰提示**共用本常量**，
#   避免同一语义在两处各写一个数字而静默漂移（R494 的 BC_AREA_RATIO_TH 同款处理）。
SEG_BC_FRESH_DAYS = 5


def pick_recent_bc(recent_bc):
    """R492(Ⓑ)：窗口内顶/底背驰**并存**时，取「更新的那一个」。

    返回 (主背驰类型 or None, 是否并存)。

    旧实现是 `if bc_top: ... elif bc_bot:`，即**顶背驰无条件优先** —— 只要窗口内有顶背驰，
    哪怕它是 3 笔前的、而更新的底背驰刚形成，也一律判"见顶"。实测（R490）深证成指近 500 日
    有 **15 天（3.0%）**顶底并存（如 2026-03-12 top=bi175 / bottom=bi176，更新的 bottom 被忽略）。
    语义上「力度衰竭方向」应该以**最近一次衰竭**为准（更新的那笔才是当下的结构状态），
    故改为按 `bi_index` 取最新；并存本身作为事实**如实报出**（见 classify 的 detail 附注），
    不静默丢弃另一方向。★ 本函数是判定顶/底背驰优先级的**唯一来源**（classify 与
    forecast_confidence 共用），避免出现两处方向相反的第二份副本（旧实现两处恰好相反：
    861 行顶优先、1740 行底优先）。"""
    if not recent_bc:
        return None, False
    _top = any(b["type"] == "top" for b in recent_bc)
    _bot = any(b["type"] == "bottom" for b in recent_bc)
    if _top and _bot:
        _newest = max(recent_bc, key=lambda b: b["bi_index"])
        return _newest["type"], True
    return ("top" if _top else "bottom"), False


def recent_beichis(bis, beichis):
    """R513：「近端背驰窗口」的**唯一来源**（原内联于 classify L849）。

    窗口 = `bi_index >= len(bis) - 4`。★ 索引口径（R173/BUG4 注释）：`beichi["bi_index"]`
    指向 `bis_done = bis[:-1]`，故 `len(bis) - 4 == len(bis_done) - 3`，恰好覆盖**最后 3 支
    已完成笔**。若写成 `len(bis) - 3` 会漏判倒数第 3 支已完成笔的背驰。
    """
    return [b for b in beichis if b["bi_index"] >= len(bis) - 4]


def pick_scenario_bc(recent_bc, direction):
    """R513：从近端窗口里取**最新一条**指定方向（"top"/"bottom"）的背驰；无则 None。

    ★ 这是「判定 detail 面积比 / 反向证伪位该用哪一条背驰」的**唯一来源**（原为 classify
    内联的 `next((b["area_ratio"] for b in reversed(recent_bc) if b["type"] == d), 0.0)`）。
    与 `pick_recent_bc` 的关系：后者回答「方向是顶还是底」（并存时取更新的那条），本函数
    回答「该方向的具体那一条是谁」。二者自洽 —— 当 `pick_recent_bc` 返回 "top" 时，本函数
    取到的 top 必是窗口内最新的一条（即驱动方向判定的那一条）。
    """
    return next((b for b in reversed(recent_bc) if b["type"] == direction), None)


def bc_invalidation(bis, beichis):
    """R513：背驰判据的**反向证伪位** —— 价格走到哪里，这个背驰判断就被推翻。

    缠论语义（一类买卖点的证伪条件）：
      · 顶背驰（一类卖点）：价格**上破**该笔终点（前高）⇒ 创新高且力度未衰竭 ⇒ 见顶判断失败；
      · 底背驰（一类买点）：价格**跌破**该笔终点（前低）⇒ 再创新低且力度未衰竭 ⇒ 见底判断失败。

    与 radar 侧同口径：`radar/radar.html` 的 `dv`（现价相对背驰端点的偏离）—— 顶侧
    `dv > 0`（已上破背驰高点）= 见顶判据被证伪（R410/R454/R500 四段制的第 3 段「已失效」）。
    实测（R501）352 条顶信号里 **45 条（12.8%）** 判据已被上破 ⇒ 该现象是常态而非理论顾虑。

    ⚠ 顶/底**不对称**，不可统一（R489/R500）：
      · 顶侧该位 = **风险情景的作废条件**，上破即推翻，语义明确；
      · 底侧该位 = **机会情景的作废条件**，但 R489 已证「线段端点被跌破**不能当止损**
        （端点破位后胜率 53%、p=0.598）」，故调用方必须显式注明「仅作判据证伪、不作止损」。

    返回 {"top": entry|None, "bot": entry|None}，entry =
        {"price": 端点价, "date": 端点日, "bi_index": 笔索引, "area_ratio": 面积比,
         "bc_type": 背驰级别("趋势背驰"/"盘整背驰")}
    """
    recent = recent_beichis(bis, beichis)
    out = {"top": None, "bot": None}
    # ★ direction 的取值必须是 beichi["type"] 的**原值** "top"/"bottom"；输出键才用短名
    #   "top"/"bot"。R513 初版把短名 "bot" 当 direction 传入 ⇒ **底侧永久取不到**
    #   （顶侧因 "top" 恰好同名而正常）⇒ 若只看顶侧正控会全绿放行。已并入判据。
    for key, direction in (("top", "top"), ("bot", "bottom")):
        b = pick_scenario_bc(recent, direction)
        if not b:
            continue
        i = b.get("bi_index")
        # 边界守卫：bi_index 指向 bis_done(=bis[:-1])，越界（退化/短行情）时跳过该项，
        # 不抛错——该值仅用于「补充提示」，缺失时应静默降级为"本轮无此项"，
        # 绝不能让整份报告因它崩掉。
        if not isinstance(i, int) or not (0 <= i < len(bis)):
            continue
        bi = bis[i]
        # 端点 = 该笔的**终点**：`find_beichi` 的判据是「当前笔创新极值 但 MACD 面积萎缩」，
        # 故带背驰的笔，其终点**恒**为该笔的极值端（向上笔=高点、向下笔=低点）。
        # ★ 不可按 dir 分支取 start_price —— 那会把底背驰的"低点"错取成该笔**起点**
        #   （=前一个高点），得到一个方向相反、且比现价还高的假证伪位。
        out[key] = {
            "price": bi["end_price"],
            "date": bi["date_end"],
            "bi_index": i,
            "dir": bi["dir"],
            "area_ratio": b.get("area_ratio"),
            "bc_type": b.get("bc_type"),
        }
    return out


def cross_level_conflict(scenario, active_seg_bc):
    """R516：**跨级别冲突**判据（唯一来源）—— 笔级情景方向与**活跃**段级背驰方向相反。

    为什么需要它：`classify()` 的 `scenario` **只由笔级背驰 + 位置**决定（背驰优先于位置）；
    段级背驰在旧实现里仅作 detail 的**半句修饰**，且**只在同向时输出**
    （`seg_top` 配顶情景、`seg_bot` 配底情景）。于是「笔级看空 + 活跃段底背驰（段级看多）」
    这类**跨级别冲突**在页面判据里**无任何条文** —— 引擎既不说明、也不改口述，读者无从知道
    两个级别正在打架。R515 实测 2026-09-22 **5 指数中 4 个**（上证/深证/创业板/中证500）
    日线同处此态。

    ★ 判据只回答「**是否存在方向相反的活跃段级背驰**」，**不改变** `scenario`
      —— 实证（R516，5 指数 2021 至今逐日重放，H=20，见 `_dbg/r516/`）
      支持「披露」而**不支持**「让段级翻多」：看空情景内有无段底背驰的差异远小于
      看多情景内有无段底背驰的差异。故本函数只产出**标注**，方向仍由笔级裁决
      （与 R514「方向锁」、R515「有证据地不改 scenario」同一纪律）。

    参数：
      scenario      —— classify 已判定的情景字符串
      active_seg_bc —— **活跃**段级背驰列表（调用方负责按 SEG_BC_ACTIVE_GAP 过滤）

    返回 None（无冲突）或：
      {"kind": "笔级看空×段级看多" / "笔级看多×段级看空",
       "bi_dir": -1 / 1, "seg_type": "bottom" / "top",
       "seg_index": int|None, "area_ratio": float|None,
       "seg_internal_split": bool,      # 段级内部同时存在另一方向的活跃背驰
       "label": "跨级别冲突", "note": "【跨级别冲突】…"}
    """
    bi_dir = 1 if scenario in SC_BULL else (-1 if scenario in SC_BEAR else 0)
    if bi_dir == 0 or not active_seg_bc:
        # 中性情景（既不在 SC_BULL 也不在 SC_BEAR）没有「方向」可言，谈不上冲突
        return None
    # 段级看多的证据 = 活跃的段级**底**背驰；段级看空 = 活跃的段级**顶**背驰
    opp = "bottom" if bi_dir == -1 else "top"
    same = "top" if bi_dir == -1 else "bottom"
    cand = [b for b in active_seg_bc if b.get("type") == opp]
    if not cand:
        return None
    # 取**最新**的一条（seg_index 最大）—— 与 pick_recent_bc「并存取更新者」同口径
    b = max(cand, key=lambda z: z.get("seg_index", -1))
    si = b.get("seg_index")
    ar = b.get("area_ratio")
    seg_internal_split = any(x.get("type") == same for x in active_seg_bc)

    bi_cn = "看多" if bi_dir == 1 else "看空"
    seg_cn = "看多" if opp == "bottom" else "看空"
    seg_nm = "底" if opp == "bottom" else "顶"
    kind = "笔级看空×段级看多" if bi_dir == -1 else "笔级看多×段级看空"

    # ★ 文本里**不得**出现 markdown 记号（`**`）—— detail 直接进 HTML，星号会原样显示（规则 84）
    _ev = "（走势段 #%s%s）" % (
        "?" if si is None else si,
        "" if ar is None else "，面积比 %.2f" % ar)
    _ext = "；段级内部亦同时存在另一方向的活跃背驰，级别内部亦分歧" if seg_internal_split else ""
    note = ("【跨级别冲突】笔级判为「%s」（%s），但走势段级别另有活跃的%s背驰%s（%s）"
            "—— 两个级别的方向相反。引擎按既定规则「笔级定方向、段级定买卖点」"
            "维持现判；此处只作披露，不改变情景。该冲突意为多空力度在不同级别上分歧，"
            "宜降低仓位、并以下方失效位为准%s。"
            % (scenario, bi_cn, seg_nm, _ev, seg_cn, _ext))

    return {"kind": kind, "bi_dir": bi_dir, "seg_type": opp,
            "seg_index": si, "area_ratio": ar,
            "seg_internal_split": seg_internal_split,
            "label": "跨级别冲突", "note": note}


def classify(bis, zss, beichis, close, wcls=None, segments=None, seg_beichi=None, mcls=None):
    if not bis:
        # R166: 早返回必须补齐正常路径(约L721-726)的全部键，否则下游
        # classification_stability()(L855 base["last_bi_dir"]) / health_score()
        # (L1353 cls["last_bi_dir"]) 直接下标访问会 KeyError 崩溃(退化/空 bis 输入)。
        # 补中性默认值，保证键齐备、下游安全。
        return {"scenario": "数据不足", "detail": "",
                "seg_bc_bottom": False, "seg_bc_top": False, "cross_conflict": None,
                "interval_nesting": "",
                "position": "无中枢", "last_bi_dir": 0, "last_bi_pct": 0.0,
                "month_context": "", "trend_type": "", "month_dir": 0, "week_dir": 0,
                "week_scenario": "数据不足", "month_scenario": "数据不足",
                "resonance": ""}
    last = bis[-1]
    last_zs = zss[-1] if zss else None
    # R173(BUG4): beichi["bi_index"] 指向 bis_done(=bis[:-1]); 用 len(bis)-3 会漏判倒数第3支已完成笔的背驰。
    # 阈值改用 len(bis)-4(=len(bis_done)-3), 使"近3笔背驰"覆盖最后3支已完成笔。
    # R513: 抽为 recent_beichis() —— 与 bc_invalidation() 共用**同一窗口口径**，
    # 杜绝「detail 说 A 笔、失效位取 B 笔」式第二份映射。
    recent_bc = recent_beichis(bis, beichis)

    pos = "无中枢"
    if last_zs:
        if close > last_zs["zg"]:
            pos = "中枢上方"
        elif close < last_zs["zd"]:
            pos = "中枢下方"
        else:
            pos = "中枢内部"

    bc_top = any(b["type"] == "top" for b in recent_bc)
    bc_bot = any(b["type"] == "bottom" for b in recent_bc)
    # 背驰级别定语：趋势背驰=本级别大级别转折（确定性高），盘整背驰=单中枢内折返（级别小）
    _recent_types = [b.get("bc_type") for b in recent_bc if b.get("bc_type")]
    if "趋势背驰" in _recent_types:
        _bc_qual = "（趋势背驰·本级别大级别转折信号，确定性更高）"
    elif _recent_types:
        _bc_qual = "（盘整背驰·级别较小，多为中枢震荡折返）"
    else:
        _bc_qual = ""

    # 段级背驰（走势段级别的更高层级背离，#2）
    # R492: ★★ 修复「恒真」缺陷 —— 旧实现 `any(... for b in seg_beichi)` 扫的是**全历史**
    #   段级背驰（find_beichi_segment 返回 2021 至今全部，实测上证 6 条 / 创业板 13 条），
    #   于是 seg_bot/seg_top 几乎恒为 True。线上 radar.json 实证（2026-09-18，6916 标的）：
    #   seg_bot=True **6412（92.7%）**、seg_top=True **6424（92.9%）** ⇒ 两处后果：
    #   ① 本函数 detail 里"且走势段级别同步出现顶/底背驰"**只要笔级背驰成立就必然输出** ——
    #      实测当前上证**没有**活跃的段级顶背驰（最近的段级顶背驰是 2026-05-14 seg#29，
    #      其后 5 段都没有）⇒ 该句是虚假陈述；
    #   ② radar 的 `strong = 2 if (bc_type=="趋势背驰" or seg_bot) else 1` 强度升级被
    #      **96% 的信号**触发 ⇒ 强度字段失去区分度（"背驰见底机会"333 条里 320 条 seg_bot=True）。
    #   判据改为「**近段仍然活跃**」（定义见 SEG_BC_ACTIVE_GAP）—— 回答的是"当下还有没有一条
    #   段级背驰在起作用"，而非"历史上有没有出现过"。
    _n_seg = len(segments or [])
    _active_seg_bc = [b for b in (seg_beichi or [])
                      if _n_seg - 1 - b["seg_index"] <= SEG_BC_ACTIVE_GAP]
    seg_bot = any(b["type"] == "bottom" for b in _active_seg_bc)
    seg_top = any(b["type"] == "top" for b in _active_seg_bc)

    # 日×周区间套（#2）：日线背驰与周线趋势方向组合，给出更高一级共振判断
    nest = ""
    if wcls is not None:
        wdir = wcls.get("last_bi_dir")
        if bc_bot and wdir == -1:
            nest = "日线底背驰与周线向下笔共振（区间套·潜在周线级低点），拐点确认概率提升"
        elif bc_top and wdir == 1:
            nest = "日线顶背驰与周线向上笔共振（区间套·潜在周线级高点），见顶风险提升"
        elif bc_bot and wdir == 1:
            nest = "日线底背驰、周线已转多（区间套·共振向上），反弹延续性更强"
        elif bc_top and wdir == -1:
            nest = "日线顶背驰、周线仍向下（区间套·反弹中的高点），减仓防守为主"

    # 月线背景定调（第三层区间套）：月线方向决定大级别趋势背景，与日×周共振互补
    mdesc = ""
    month_dir = 0  # 月线大级别方向：1=多头背景 / -1=空头背景 / 0=待明；供 forecast 三重共振使用
    if mcls is not None:
        m_scen = mcls.get("scenario", "")
        # 月线背景方向以「月线自身情景分类」判定（比单看 last_bi_dir 更稳健，能区分震荡与趋势）
        if m_scen in SC_BULL:
            month_dir = 1
        elif m_scen in SC_BEAR:
            month_dir = -1
        # R394: mdesc 方向与 month_dir 同源——旧实现 mdesc 按月线 last_bi_dir 描述方向，而
        # month_dir/resonance 按 scenario 极性判定，口径分裂致「高位整理未破前高」(SC_BULL 强势
        # 整理、月线回调笔 dir=-1) 时 mdesc 渲染「月线处空头背景」与 month_dir=+1 自相矛盾，
        # 且同步污染 detail 的【区间套】文本与卡片 month_context 两处展示。统一 scenario 极性。
        if month_dir == 1:
            mdesc = "月线处多头背景(%s)" % m_scen
        elif month_dir == -1:
            mdesc = "月线处空头背景(%s)" % m_scen
        else:
            mdesc = "月线方向待明(%s)" % m_scen
        nest = (nest + "；" + mdesc) if nest else mdesc

    # R492(Ⓑ): 顶/底并存时**取更新的那个**（旧实现是 `if bc_top...elif bc_bot`，顶背驰
    #   无条件优先 —— 详见 pick_recent_bc 的说明与实测数据）。判据只在这里算一次。
    _bc_main, _bc_tie = pick_recent_bc(recent_bc)
    if _bc_tie:
        _tie_note = ("【顶底背驰并存】本窗口内同时存在顶背驰(bi#%d)与底背驰(bi#%d)，"
                     "已按**更近发生**的那一笔判方向；另一方向亦已出现，意为多空力度同时衰竭，"
                     "仓位宜更保守、并以下方失效位为准。"
                     % (max(b["bi_index"] for b in recent_bc if b["type"] == "top"),
                        max(b["bi_index"] for b in recent_bc if b["type"] == "bottom")))
    else:
        _tie_note = ""

    # R543: ★ 背驰分支的「目标达成度」补充 —— 原实现是无条件模板（顶背驰固定输出
    #   "回落目标先看最近中枢ZG"，底背驰固定输出"第一压力看最近中枢ZD"），**不读 pos**。
    #   后果（2026-10-12 实测，上证）：bi#165 顶背驰端点在 2026-09-01 的 3995.18、判定于 09-17，
    #   而价格早在 09-24 就收在 ZG 3884.44 下方、至 10-12 已在中枢内部停留 24 个交易日
    #   （收盘 3797.24）——「回落目标先看 ZG」**早已达成**却仍以未达成语气输出，且整段 detail
    #   **完全不含当前位置信息**。对照同一份报告的非背驰分支（同日沪深300「空头延续」）：
    #   "当前向下笔运行于最后中枢ZD(4492.1)下方，走势偏弱。反抽不过ZD将构成三类卖点" ——
    #   同一事实（价格相对中枢的位置）两个分支信息量悬殊 ⇒ 呈现层不一致。
    #   判据：**只在目标已达成/越界时追加**（有界：中枢上方对顶背驰=未达成 ⇒ 不追加，对称地
    #   中枢下方对底背驰 ⇒ 不追加），且**追加而非替换**原句 ⇒ 保留判据来源原文、历史可比、
    #   下游消费方（report.py 卡片/结论列表）与探针期望值不受影响。
    _pos_note = ""
    if last_zs and _bc_main in ("top", "bottom"):
        _zg, _zd = last_zs["zg"], last_zs["zd"]
        if _bc_main == "top":
            if pos == "中枢内部":
                _pos_note = ("　现价已回落至中枢内部（ZG %.1f / ZD %.1f），"
                             "上述回落目标已达成，转为关注 ZD 是否失守。" % (_zg, _zd))
            elif pos == "中枢下方":
                _pos_note = ("　现价已跌破中枢下沿 ZD %.1f，回落目标早于达成且结构进一步转弱，"
                             "下看中枢最低 DD %.1f。" % (_zd, last_zs.get("dd", _zd)))
        else:  # bottom
            if pos == "中枢内部":
                _pos_note = ("　现价已反弹回中枢内部（ZG %.1f / ZD %.1f），"
                             "上述反弹目标已达成，转为关注 ZG 能否站稳。" % (_zg, _zd))
            elif pos == "中枢上方":
                _pos_note = ("　现价已站上中枢上沿 ZG %.1f，反弹目标已达成且转强，"
                             "上看中枢最高 GG %.1f。" % (_zg, last_zs.get("gg", _zg)))

    if _bc_main == "top":  # R155: 背驰信号优先于 last 笔方向——底/顶背驰后必有反向笔(last 已回调/反弹)，
                # 若再加 last.dir 约束会把最标准的「底背驰+反弹」「顶背驰+回调」结构错判为多头/空头延续，
                # 实证 5 指数中 4 个底背驰因此被忽略、看板失真。去掉约束让背驰优先显示。
        # R140 修复：detail 面积比须取「顶背驰」类型，而非 recent_bc[-1]——当 recent_bc 混合
        # top/bottom 且最后一支是 bottom 时，recent_bc[-1] 会张冠李戴显示底背驰面积比。
        # R513: 取法抽为 pick_scenario_bc()（唯一来源），与 bc_invalidation 的端点取法同源。
        _bc_used = pick_scenario_bc(recent_bc, "top")
        _ar = _bc_used["area_ratio"] if _bc_used else 0.0
        scenario = "背驰见顶风险"
        detail = "最近向上笔价格创新高但MACD红柱面积明显萎缩（面积比 %.2f）" % _ar
        if seg_top:
            detail += "，且走势段级别同步出现顶背驰"
        detail += ("，构成顶背驰%s。短线警惕一类卖点确认，回落目标先看最近中枢ZG(%.1f)。"
                   % (_bc_qual, last_zs["zg"] if last_zs else close))
        detail += _pos_note + _tie_note
    elif _bc_main == "bottom":  # R155: 同上，背驰信号优先于 last 笔方向
        # R513: 同 pick_scenario_bc()（唯一来源）。
        _bc_used = pick_scenario_bc(recent_bc, "bottom")
        _ar = _bc_used["area_ratio"] if _bc_used else 0.0
        scenario = "背驰见底机会"
        detail = "最近向下笔价格创新低但MACD绿柱面积明显萎缩（面积比 %.2f）" % _ar
        if seg_bot:
            detail += "，且走势段级别同步出现底背驰"
        detail += ("，构成底背驰%s。关注一类买点后的反弹，第一压力看最近中枢ZD(%.1f)。"
                   % (_bc_qual, last_zs["zd"] if last_zs else close))
        detail += _pos_note + _tie_note
    elif last["dir"] == 1 and pos == "中枢上方":
        scenario = "多头延续"
        detail = "当前向上笔运行于最后中枢上方，走势处于强势区。只要不跌破中枢上沿ZG(%.1f)，按多头延续对待；若回踩ZG不破，构成三类买点。" % (last_zs["zg"] if last_zs else close)
    elif last["dir"] == 1 and pos == "中枢内部":
        scenario = "中枢震荡偏多"
        detail = "价格在中枢内部向上运行，区间ZG %.1f / ZD %.1f。向上突破ZG并站稳才能打开空间，否则按区间震荡处理。" % ((last_zs["zg"], last_zs["zd"]) if last_zs else (close, close))
    elif last["dir"] == -1 and pos == "中枢上方":
        scenario = "高位整理未破前高"
        detail = "向上趋势中出现回调笔，但仍在中枢ZG(%.1f)上方，属强势整理。回踩不破ZG即三类买点；若跌回中枢内部则转为震荡。" % (last_zs["zg"] if last_zs else close)
    elif last["dir"] == -1 and pos == "中枢内部":
        scenario = "中枢震荡偏空"
        detail = "价格在中枢内部向下运行，区间ZG %.1f / ZD %.1f。向下跌破ZD需警惕中枢级别扩大或三类卖点。" % ((last_zs["zg"], last_zs["zd"]) if last_zs else (close, close))
    elif last["dir"] == -1 and pos == "中枢下方":
        scenario = "空头延续"
        detail = "当前向下笔运行于最后中枢ZD(%.1f)下方，走势偏弱。反抽不过ZD将构成三类卖点；只有重回中枢内部才能扭转弱势。" % (last_zs["zd"] if last_zs else close)
    elif last["dir"] == 1 and pos == "中枢下方":
        # 向上笔尝试收复，但仍未站回最后中枢下沿 ZD——属弱势反弹，尚未扭转空头结构
        scenario = "反弹未回中枢"
        detail = "当前向上笔运行于最后中枢ZD(%.1f)下方，属弱势反弹。只有重新站回中枢内部才算扭转弱势；若再次跌破前低，则确认空头延续。" % (last_zs["zd"] if last_zs else close)
        # R548(2026-11-21): 前低破位**状态标记**（R514/R547 同族第 4 处）—— 上面那句
        #   「若再次跌破前低，则确认空头延续」是条件句，而本情景的 pos 只看中枢、不看前低，
        #   前低被收盘跌破后 pos 不变 ⇒ 情景标签与这句承诺**都不会自动兑现**，页面却
        #   不作任何状态标注 ⇒ 读者无从知道条件**已经成立**。实测 2026-11-20 收盘：
        #   上证 3533.79 < 前低 3574.27（−1.13%）、深证 10256.39 < 前低 10810.42（−5.13%），
        #   两指数「前低已破」全库出现 0 次标注。口径与 R514 一致：**收盘价** vs 前低
        #   （前低 = 末笔向上笔的 start 分型价，即句子里的「前低」本体）。
        #   ★ 情景标签**故意不切换**：进行中向下笔尚待底分型确认（未来函数防护），
        #     确认后 bis[-1] 翻转为向下笔，classify 自然落进「空头延续」分支——
        #     此处只作披露，与 R514/R516 的「只披露、不改变 scenario」同一纪律。
        _prev_low = last.get("start_price")
        if isinstance(_prev_low, (int, float)) and _prev_low > 0 and close < _prev_low:
            detail += ("　【前低已破】前低 %.1f 已被收盘价 %.1f 跌破（−%.2f%%）：本情景自设的"
                       "「确认空头延续」条件<b>已成立</b>——当前向下笔待分型确认后，情景将切换为空头延续。"
                       % (_prev_low, close, (_prev_low / close - 1) * 100))
    elif pos == "无中枢":
        if last["dir"] == 1:
            scenario = "无中枢·向上笔"
            detail = "当前尚无已完成中枢，向上笔运行中，暂按笔级别多头对待；待中枢成型后再定级别与买卖点。"
        else:
            scenario = "无中枢·向下笔"
            detail = "当前尚无已完成中枢，向下笔运行中，暂按笔级别空头对待；待中枢成型后再定级别与买卖点。"
    else:  # 兜底（理论上不会触达）：方向/位置组合未覆盖时的安全默认值
        scenario = "震荡待方向"
        detail = "价格处于中间位置、方向待确认，暂按中性震荡处理，等待分型与笔的进一步确认。"

    # R516: 跨级别冲突判据（唯一来源 = cross_level_conflict()）—— 笔级情景方向与**活跃**段级
    #   背驰方向相反时，在 detail 里**显式披露**。此前该情形**无任何条文**：段级背驰只在同向时
    #   输出半句修饰（seg_top 配顶情景、seg_bot 配底情景），方向相反则完全静默 ⇒ 读者无从知道
    #   两个级别正在打架（R515 实测 2026-09-22 上证/深证/创业板/中证500 日线同处此态）。
    #   ★ 只披露、**不改变** scenario。实证（R516，5 指数 2021 至今逐日重放 n=6540，H=20）：
    #     两类冲突后果**不对称** —— 「笔级看多×段顶背驰」后 20 日 -0.34%（上涨 40.5%，n=635），
    #     弱于看多情景无段背驰的 +0.33%（n=1737）⇒ 是真警示；「笔级看空×段底背驰」后 +0.06%
    #     （n=1058），好于看空情景无段背驰的 -0.32%（n=1631），但仍低于全样本基准 +0.29%
    #     ⇒ 只弱化看空、不足以翻多。且两组**逐指数正负分化**，故方向仍由笔级裁决。
    cross_conflict = cross_level_conflict(scenario, _active_seg_bc)
    if cross_conflict:
        detail += "　" + cross_conflict["note"]

    if nest:
        detail += "　【区间套】" + nest + "。"
    # 注：mdesc 已并入 nest（区间套）并在上方统一输出，避免「月线背景」在 detail 中重复出现。

    # 多周期共振结论（日/周/月三层方向联立，供卡片与汇总表结构化呈现，替代 detail 文本嵌套）：
    # 缠论「区间套」的本质就是大级别定方向、小级别找买卖点。三周期同向=强共振；
    # 日强周弱（当前 5 指数共性）=月线多头背景下的日线反弹、周线尚未确认，反弹非反转。
    week_dir = wcls.get("last_bi_dir") if wcls else None
    week_scenario = wcls.get("scenario") if wcls else None
    month_scenario = mcls.get("scenario") if mcls else None
    resonance = ""
    if wcls is not None and mcls is not None:
        d_dir, w_dir, m_dir = last["dir"], week_dir, month_dir
        ups = sum(1 for x in (d_dir, w_dir, m_dir) if x == 1)
        downs = sum(1 for x in (d_dir, w_dir, m_dir) if x == -1)
        if ups == 3:
            resonance = "三周期共振·多头"
            # R527: 措辞一致性护栏 —— 本分支只看**最后一笔方向**，而 scenario 看的是**结构位置**
            #   （背驰优先、其次中枢位置）。二者可同时成立：三级别末笔都向上 ⇏ 走势级别已转多。
            #   实证(2026-11-06 线上产物)：上证 日/周/月末笔均 ↑ ⇒ 标"三周期共振·多头"，而同卡片
            #   另三处写"反弹未回中枢"(SC_BEAR) / "空头排列" / "ADX 空头"，四处互相打架；
            #   根因=用"结果性"词（多头）描述"过程性"事实（末笔方向）。缠论里"多头"指走势类型，
            #   不是单笔方向 ⇒ 结构仍空时只陈述事实并标注性质，不借用多空结论词。
            #   与既有 trend_type 一致性护栏(下方 R160)同族：同一张卡片不得自相矛盾。
            if scenario in SC_BEAR:
                resonance = "三周期末笔齐升（结构仍空·属反弹）"
        elif downs == 3:
            resonance = "三周期共振·空头"
            if scenario in SC_BULL:
                resonance = "三周期末笔齐跌（结构仍多·属回调）"
        elif d_dir == 1 and w_dir == -1 and m_dir == 1:
            resonance = "月多·日反弹·周未确认（反弹非反转）"
        elif d_dir == -1 and w_dir == 1 and m_dir == -1:
            resonance = "月空·日回调·周未确认"
        elif d_dir != w_dir:
            resonance = "日强周弱背离" if d_dir == 1 else "日弱周强背离"
        else:
            # R530: 与 R527 同族护栏 —— 此分支日周同向但月级别不同向，标签必须带方向词：
            #   「日周共振」单独出现会被默认读成多头共振（实证 2026-11-09 创业板
            #   日↓周↓月↑，scenario=背驰见底机会，标签却写「日周共振·月背景定调」，
            #   方向信息缺失易误读）。此处只陈述方向事实，配色保持中性、不借用多空结论色。
            resonance = ("日周共振向上·月背景定调" if d_dir == 1
                         else "日周共振向下·月背景定调")

    # 走势类型（缠论核心框架）：取最近若干中枢区间中点拟合斜率，判断中枢递升/递降 → 趋势；
    # 否则盘整/扩张。用多中枢斜率而非仅相邻两个，避免单笔噪声造成的方向误判。
    # 关键修正（#24）：① 把「当前价」作为末端点纳入斜率序列——此前出现「scenario=多头延续
    #   （已突破最后中枢 ZG）却误标 下跌走势」的矛盾，根因是斜率只看历史中枢、看不见最新突破；
    #   纳入现价后，有效突破会翻转/拉平斜率，使走势类型与即时分类自洽。② 一致性护栏：若即时
    #   分类已有明确多/空偏置，而走势类型与之反向硬冲突，降级为中性「盘整/扩张走势」，
    #   杜绝「多头延续 + 下跌走势」式自相矛盾呈现。
    trend_type = "盘整走势"
    if len(zss) >= 3:
        _win = zss[-5:] if len(zss) >= 5 else zss
        _mids = [(z["zd"] + z["zg"]) / 2 for z in _win]
        _mids.append(close)  # 纳入当前价，反映最新突破/回落
        _n = len(_mids)
        _x = list(range(_n))
        _xm = sum(_x) / _n
        _ym = sum(_mids) / _n
        _num = sum((_x[k] - _xm) * (_mids[k] - _ym) for k in range(_n))
        _den = sum((_x[k] - _xm) ** 2 for k in range(_n)) or 1
        _slope = _num / _den
        _rel = _slope / _ym if _ym else 0
        if _rel > 0.008:
            trend_type = "上涨走势(趋势)"
        elif _rel < -0.008:
            trend_type = "下跌走势(趋势)"
        else:
            trend_type = "盘整/扩张走势"
    # 一致性护栏：走势类型不得与即时分类方向硬冲突（避免自相矛盾呈现）
    # R160 补全: _up_sc/_dn_sc 此前漏「中枢震荡偏多」「中枢震荡偏空」「弱势反弹」,
    # 会导致这些情景与反向趋势类型硬冲突时不降级、呈现「震荡偏多+下跌走势」式自相矛盾。
    # 现与 SC_BULL/SC_BEAR 全集对齐。
    _up_sc = scenario in SC_BULL
    _dn_sc = scenario in SC_BEAR
    if _up_sc and trend_type == "下跌走势(趋势)":
        trend_type = "盘整/扩张走势"
    if _dn_sc and trend_type == "上涨走势(趋势)":
        trend_type = "盘整/扩张走势"

    return {"scenario": scenario, "detail": detail, "position": pos,
            "last_bi_dir": last["dir"], "last_bi_pct": (last["end_price"] / last["start_price"] - 1),
            "seg_bc_bottom": seg_bot, "seg_bc_top": seg_top, "cross_conflict": cross_conflict,
            "interval_nesting": nest,
            "month_context": mdesc, "trend_type": trend_type, "month_dir": month_dir,
            "week_dir": week_dir, "week_scenario": week_scenario,
            "month_scenario": month_scenario, "resonance": resonance}


# ---------- 8b. 标准严格笔（第二套，无幅度过滤，交叉验证用） ----------
def build_bi_strict(merged, min_sep=3):
    """标准缠论笔：顶底交替，相邻顶底极值点间至少 min_sep 根独立K线，
    新分型必须创极值才接受。无幅度过滤，与第一套(振幅过滤)互为校验。"""
    tops, bottoms = find_fractals(merged)
    top_set, bot_set = set(tops), set(bottoms)
    cand = sorted(((i, 1 if i in top_set else -1) for i in tops + bottoms))
    seq = []
    for idx, t in cand:
        if not seq:
            seq.append((idx, t))
            continue
        li, lt = seq[-1]
        if t == lt:
            if t == 1 and merged[idx]["high"] >= merged[li]["high"]:
                seq[-1] = (idx, t)
            elif t == -1 and merged[idx]["low"] <= merged[li]["low"]:
                seq[-1] = (idx, t)
        else:
            if idx - li >= min_sep:
                seq.append((idx, t))
    bis = []
    for j in range(1, len(seq)):
        (i0, t0), (i1, t1) = seq[j - 1], seq[j]
        d = 1 if t0 == -1 else -1
        bis.append({
            "start": i0, "end": i1, "dir": d,
            "start_price": merged[i0]["low"] if d == 1 else merged[i0]["high"],
            "end_price": merged[i1]["high"] if d == 1 else merged[i1]["low"],
            "high": max(merged[i0]["high"], merged[i1]["high"]),
            "low": min(merged[i0]["low"], merged[i1]["low"]),
            "date_start": merged[i0]["date"], "date_end": merged[i1]["date"],
        })
    return bis


def _date_diff(d1, d2):
    from datetime import datetime
    try:
        a = datetime.strptime(d1, "%Y-%m-%d")
        b = datetime.strptime(d2, "%Y-%m-%d")
        return (a - b).days
    except (ValueError, TypeError):
        return 99999   # R324: 畸形日期(旁路校验数据脏)不击穿整链, 返回大数使该对不算一致


def _to_ord(s):
    """R461: 日期字符串 → ordinal(整数)。与 _date_diff 同语义：畸形/非字符串
    返回 None（= 该对永不满足 <=2），对应旧版返回 99999 的判据效果。"""
    from datetime import datetime
    try:
        return datetime.strptime(s, "%Y-%m-%d").toordinal()
    except (ValueError, TypeError):
        return None


def bi_agreement(bis_a, bis_b):
    """两套笔识别的一致性：按结束日期对齐，误差<=2交易日记为一致。
    R326: 方向必须一致——同窗内若另一套端点方向相反(顶/底矛盾，如幅度笔
    end=顶 vs 严格笔同窗 end=底)，说明两套算法对该局部结构方向判断分歧，
    不应计一致。真实 data.json 5 指数实测每指数 3~5 例方向矛盾被误计，
    一致率被系统性高估约 2~3 个百分点。
    返回 (一致笔数, 总笔数, 一致率)。一致率越高，划分越稳健。

    R461 性能（等价加速，输出不变）：原实现对**每一对** (b, d) 都调 _date_diff
    ⇒ 每次 2 次 strptime。bis×bis_strict 是全笛卡尔积（单票实测 17,963 次
    _date_diff / 35,926 次 strptime），占单票墙钟 **92.7%**（20 只 718,514 次
    strptime = 13.54s of 14.60s；见 _dbg/r460/bench_hotspot.py）。
    日期只需各自解析一次 ⇒ 改为**预解析**为 ordinal（n+m 次），内层改整数差
    （(a-b).days ≡ toordinal 之差）。循环顺序 / break 时点 / dir 判据 /
    畸形日期语义逐条保留 ⇒ 输出完全等价。
    验收：939 只逐票完整输出签名 0 差异 + 正控有效 + 24,649 日期对穷举一致；
    加速 8.93x（197→24 ms/票）。若将来改动此函数，必须重跑 dump_sigs.py 对照。
    """
    anchors_b = [(_to_ord(b["date_end"]), b["dir"]) for b in bis_b]
    n = len(bis_a)
    ok = 0
    for b in bis_a:
        oa = _to_ord(b["date_end"])
        if oa is None:      # 旧版此路径 _date_diff 返回 99999 ⇒ 内层恒不满足 ⇒ 等价
            continue
        for ob, bd in anchors_b:
            # 条件顺序保持与旧版一致(abs(...) <= 2 在前, b["dir"] 后取)
            if ob is not None and abs(oa - ob) <= 2 and bd == b["dir"]:
                ok += 1
                break
    return ok, n, (ok / n if n else 0)


# ---------- 8c. 已知拐点捕捉（算法准确度外部校验，方向性匹配） ----------
KNOWN_PIVOTS = {
    "2021-02-18": ("2021 年初顶部", "top"),
    "2021-12-13": ("2021 年末高点", "top"),
    "2022-04-27": ("2022-04 政策底", "bottom"),
    "2022-10-31": ("2022-10 市场底", "bottom"),
    "2023-01-30": ("2023 年初高点", "top"),
    "2024-02-05": ("2024-02 股灾底", "bottom"),
    "2024-09-24": ("2024 政策底(924)", "bottom"),
    "2024-10-08": ("2024 国庆后高点", "top"),
}


def known_pivot_capture(r):
    captured = []
    # dir==1 的笔为 底->顶，终点落在“顶”；dir==-1 为 顶->底，终点落在“底”
    # R461: 这两个集合原来是 set，而下方是「取第一个满足 <=12 的日期再 break」——
    #   set 的迭代顺序受 PYTHONHASHSEED 影响，导致同一份 K 线在不同进程可能匹配到
    #   不同日期（实测两次独立进程分别给出 2024-10-08 / 2024-10-15，同一标签）。
    #   改 sorted 使结果确定（等价于「取最早的那个，差 <=12 交易日」）。
    #   影响面：report.py 只消费标签 c[0]、radar 不消费 captured ⇒ 零产物影响；
    #   但修复后「逐票字节签名 diff」这类零回归手法恢复可用（此前会被噪声掩盖）。
    top_dates = sorted({r["merged"][b["end"]]["date"] for b in r["bis"] if b["dir"] == 1})
    bottom_dates = sorted({r["merged"][b["end"]]["date"] for b in r["bis"] if b["dir"] == -1})
    for d, (label, direction) in KNOWN_PIVOTS.items():
        pool = top_dates if direction == "top" else bottom_dates
        for pd in pool:
            if abs(_date_diff(pd, d)) <= 12:
                captured.append((label, direction, pd))
                break
    return captured


# ---------- 8f. 结论稳健度 / 信号成熟度（鲁棒性外部校验） ----------
def _polarity(sc):
    """情景多空极性：1=多头 / -1=空头 / 0=中性（数据不足等）。"""
    if sc in SC_BULL:
        return 1
    if sc in SC_BEAR:
        return -1
    return 0


def _trend_polarity(tt):
    """走势类型极性：1=上涨趋势 / -1=下跌趋势 / 0=盘整扩张。"""
    if "上涨" in tt:
        return 1
    if "下跌" in tt:
        return -1
    return 0


def classification_stability(klines, min_bi_pct=MIN_BI_PCT):
    """结论稳健度 / 信号成熟度（鲁棒性外部校验，#29 重构为三级）。

    返回 {base, drops, stable, maturity, last_bi_bars, level}。
      stable        —— 多空极性(_polarity)与走势类型极性(_trend_polarity)在砍掉 5/10/20 根 K 线后
                       是否一致；极性翻转(多↔空)属"结论脆弱"，需谨慎。
      maturity      —— "established" 信号成熟(最后一支已完成笔跨度≥12 交易日) / "young" 信号年轻；
                       年轻信号对近 1~2 周价格高度敏感，属"待确认"而非可靠结论。
      last_bi_bars  —— 最后一支已完成笔的真实交易日跨度（含被包含处理吸收的 K 线）。
      level         —— "稳健" / "边缘" / "敏感·待确认" 三级，供卡片与概述结构化呈现，
                       取代此前"一律不稳定"的二元判定，避免误导。
    设计要点：此前仅比较 scenario 字符串，而 scenario 几乎完全由最后一支已完成笔方向主导，
    近期反弹笔仅 ~7 根 K 线，砍掉即翻转 → 所有指数被一概判为不稳定且统一 -0.04 惩罚。
    现改为分级：极性翻转(多↔空)才判"敏感·待确认"(谨慎 -0.04)；趋势守住但最后笔年轻判"边缘"(-0.02)；
    其余"稳健"(0)。结论的真实性（当前为多头的指数确实依赖年轻笔）得以保留，但呈现更准确。"""
    base_res = analyze(klines, min_bi_pct, with_stability=False)
    base = classify(*_last_two(base_res, klines[-1]["close"]))
    base_pol = _polarity(base["scenario"])
    base_trend = _trend_polarity(base.get("trend_type", ""))
    # 信号成熟度（#39 修复 + 复合化）：此前量 bis[-2]（即确立当前方向前一棒的反向修正笔），
    # 导致所有指数清一色 young、三级稳健度永远显示不出「稳健」。现改为量「确立当前方向的笔」
    # （R326 实测: cur_dir=last_bi_dir 取自 classify 的末笔 bis[-1]，故 reversed 扫描命中的
    # 「最近同向笔」恒为末笔自身——即当前进行中笔从其 start 分型延伸至今的真实跨度，
    # 并非注释旧称的「已完成笔」；末笔刚反转起步则跨度短判 young/边缘，长笔或多连笔判成熟）。
    # 叠加「同向连笔总跨度」——真正的趋势市里长笔/多连笔会判为成熟，震荡市短单笔仍判年轻，
    # 三级稳健度才有真实区分度。
    cur_dir = base["last_bi_dir"]
    _dir_bi = None
    for _b in reversed(base_res["bis"]):
        if _b["dir"] == cur_dir:
            _dir_bi = _b
            break
    if _dir_bi is not None:
        _a = base_res["merged"][_dir_bi["start"]]["idx_start"]
        _e = base_res["merged"][_dir_bi["end"]]["idx_end"]
        dir_bi_bars = (_e - _a + 1) if _e >= _a else 1
    else:
        dir_bi_bars = 0
    # 同向连笔（当前方向连续笔）数量与总跨度
    _run = 0
    for _b in reversed(base_res["bis"]):
        if _b["dir"] == cur_dir:
            _run += 1
        else:
            break
    if _run > 0:
        _fb = base_res["bis"][len(base_res["bis"]) - _run]
        _fa = base_res["merged"][_fb["start"]]["idx_start"]
        _le = base_res["merged"][base_res["bis"][-1]["end"]]["idx_end"]
        run_span = (_le - _fa + 1) if _le >= _fa else dir_bi_bars
    else:
        run_span = dir_bi_bars
    last_bi_bars = dir_bi_bars or 1
    _established = (dir_bi_bars >= 12) or (_run >= 2 and run_span >= 20)
    out = {"base": base, "drops": {}, "stable": True,
           "maturity": "established" if _established else "young",
           "last_bi_bars": last_bi_bars, "level": "稳健",
           "run_span": run_span, "same_dir_run": _run}
    pol_drift = False
    # #39 修复：漂移测试窗口须为「噪声级」且短于「确立当前方向的笔」本身——此前固定
    # drop=(5,10,20)，而上涨笔常仅 8~11 根，drop 5~20 等于删掉整段行情再问"它还在不在"，
    # 必然翻转，导致几乎所有指数永远判「敏感·待确认」、三级稳健度失去区分度与预警价值。
    # 现改为噪声级窗口 (1,2,3)：仅测「结论是否依赖最后几根杂波」——8~11 根真实上涨笔删 1~3
    # 根仍多头(→边缘)，仅 1~2 根毛刺尖删 1~2 根即翻(→敏感)，成熟趋势则稳健。跳过 k>=方向笔长度。
    for k in (1, 2, 3):
        if k >= dir_bi_bars:
            continue
        if len(klines) > k + 30:
            sub = klines[: len(klines) - k]
            sc = classify(*_last_two(analyze(sub, min_bi_pct, with_stability=False), sub[-1]["close"]))
            out["drops"][k] = sc
            if _polarity(sc["scenario"]) != base_pol or _trend_polarity(sc.get("trend_type", "")) != base_trend:
                out["stable"] = False
                if _polarity(sc["scenario"]) != base_pol:
                    pol_drift = True
    # 三级稳健度（#39 重构）：极性翻转(多↔空)=敏感·待确认(-0.04)；稳定但信号年轻
    # (末笔跨度<12 且无多连笔确认)=边缘(-0.02)；稳定且成熟(长笔或多连笔确认)=稳健(0)。
    # 此前"稳定即稳健"会把年轻信号也标稳健，掩盖"待确认"属性，故纳入成熟度判定。
    if pol_drift:
        out["level"] = "敏感·待确认"
    elif not _established:
        out["level"] = "边缘"
    else:
        out["level"] = "稳健"
    return out


# ---------- 8h. 跨指数市场广度综合研判（日/周/月三级） ----------
def market_breadth(daily_sc, week_sc, month_sc):
    """把 5 个独立指数的情景聚合成市场级结论，避免「只看日线」掩盖更高级别背离。

    输入三个列表，各含 N 个指数的 scenario 字符串（顺序对应同一组指数）。
    返回 {daily:{bull,bear,neutral,total}, week:{...}, month:{...},
          composite:{score, label}, conclusion}。
    composite.score 为加权多空极性（月线 0.4 / 周线 0.4 / 日线 0.2，周线定节奏故提高权重），
    落在 [-1,1]；conclusion 显式识别「月多·日反弹·周偏空」类跨级别背离，
    而非单一分数，避免误导。"""

    def _cnt(sc_list):
        bull = sum(1 for x in sc_list if x in SC_BULL)
        bear = sum(1 for x in sc_list if x in SC_BEAR)
        return {"bull": bull, "bear": bear, "neutral": len(sc_list) - bull - bear, "total": len(sc_list)}

    def _pol(sc_list):
        s = 0
        for x in sc_list:
            if x in SC_BULL:
                s += 1
            elif x in SC_BEAR:
                s -= 1
        return s / len(sc_list) if sc_list else 0

    d_cnt, w_cnt, m_cnt = _cnt(daily_sc), _cnt(week_sc), _cnt(month_sc)
    score = 0.2 * _pol(daily_sc) + 0.4 * _pol(week_sc) + 0.4 * _pol(month_sc)
    if score >= 0.5:
        label = "多头主导"
    elif score >= 0.2:
        label = "偏多（高层级有分歧）"
    elif score > -0.2:
        label = "分歧震荡"
    elif score > -0.5:
        label = "偏空"
    else:
        label = "空头主导"
    # R166: 三级别情景列表全空时, m_cnt["bull"]>=m_cnt["total"]*0.6 退化为
    # 0>=0 恒真, 会误触发"月多+周偏空+日反弹"矛盾结论。全空则直接返回数据不足。
    if d_cnt["total"] == w_cnt["total"] == m_cnt["total"] == 0:
        return {"daily": d_cnt, "week": w_cnt, "month": m_cnt,
                "composite": {"score": 0.0, "label": "数据不足"},
                "conclusion": "数据不足（无情景样本，无法综合研判）。"}
    # 跨级别背离识别（结论比单一分数更诚实）
    # R173(BUG3): 单层 total==0 时 0>=0 恒真会伪造该层偏多/偏空; 空层视为中性(不计入方向主导)。
    # R344: ①分支1文案"周线 4/5 偏空"硬编码当前指数池, 改动态计数; ②分支3/4 条件只保证
    # "not m_bull/not w_bear"(层内可为中性), 文案却断言"月线偏空/周月均偏空"——实证历史 43
    # 快照零触发(5 指数齐备时层方向几乎恒明确)但属代码语义失实, 若指数池扩容或数据缺口致层
    # 计数变小即可达, 会反向误导结论横幅。现按层实际偏空/偏多细分文案。
    m_bull = (m_cnt["total"] > 0 and m_cnt["bull"] >= m_cnt["total"] * 0.6)
    w_bear = (w_cnt["total"] > 0 and w_cnt["bear"] >= w_cnt["total"] * 0.6)
    d_bull = (d_cnt["total"] > 0 and d_cnt["bull"] >= d_cnt["total"] * 0.6)
    m_bear = (m_cnt["total"] > 0 and m_cnt["bear"] >= m_cnt["total"] * 0.6)
    w_bull = (w_cnt["total"] > 0 and w_cnt["bull"] >= w_cnt["total"] * 0.6)
    if m_bull and w_bear and d_bull:
        conclusion = ("月线多头 + 周线偏空 + 日线反弹 → 当前日线上涨在更大级别上属<b>反弹而非主升浪</b>；"
                      "周线 %d/%d 偏空显示周线级调整尚未结束，反弹需<b>周线底分型确认</b>才能升级为反转，"
                      "仓位与预期应低于「日周共振多头」情形。" % (w_cnt["bear"], w_cnt["total"]))
    elif m_bull and w_bear:
        conclusion = ("月线多头背景下周线偏空，日线反弹更可能是周线调整中的修复段；"
                      "关注周线能否出现底分型，作为反转确认信号。")
    elif w_bear and not m_bull:
        if m_bear:
            conclusion = "周线与月线同步偏空，系统性环境压制，反弹持续性弱，防御为主。"
        else:
            conclusion = "周线偏空、月线方向未明（未确认偏多），系统性环境偏压制，反弹持续性弱，防御为主。"
    elif d_bull and not w_bear and not m_bull:
        if m_bear:
            conclusion = "日线偏多但月线仍偏空（周线未偏空），大级别弱势未改，短线反弹高度受限、持续性弱。"
        elif w_bull:
            conclusion = ("日线与周线偏多但月线未转多——短线反弹属次级修复，升级为主升浪需月线级多头确认，"
                          "仓位与预期应低于「日周月共振多头」情形。")
        else:
            conclusion = "日线偏多但周/月线方向未明，更大级别多头共振尚未建立，短线反弹持续性待确认。"
    elif not (m_bull or m_bear or w_bull or w_bear or d_bull):
        # R364: 三层无任何方向主导(全部中性/未明)时, 原 else 文案「方向大体一致·共识度高」失实
        # ——中性≠共识(如指数池扩容/多指数 震荡待方向/数据不足 场景即达)。改显式中性措辞与 label 匹配。
        conclusion = "日/周/月三级别均无明确方向主导（中性为主），系统性环境方向性弱，宜按震荡对待、等待结构确认。"
    else:
        conclusion = ("日/周/月三级别方向大体一致，结构共识度较高，系统性环境对推演方向形成支撑。"
                      if score >= 0 else "日/周/月三级别方向大体一致偏空，系统性环境压制。")
    return {"daily": d_cnt, "week": w_cnt, "month": m_cnt,
            "composite": {"score": round(score, 3), "label": label}, "conclusion": conclusion}


def _last_two(res, close):
    return res["bis"], res["zhongshu"], res["beichi"], close


# ---------- 8g. 前向收益波动（置信锥用） ----------
# ---------- 8c. 推演路径历史命中率验证（预测准确性自校验） ----------
def _path_targets(scenario, zg, zd, mid, last, move=0.05):
    """复刻 report.forecast_svg 的三路径目标锚定（同源，保证命中率校验与推演图语义一致）。
    返回 (up_tgt, risk_level, main_dir)：
      up_tgt      —— 主路径终点目标位（多头场景向上突破位 / 空头场景反抽不过位）
      risk_level  —— 风险路径终点位（跌破即确认转空）
      main_dir    —— 主路径方向 1=向上 / -1=向下 / 0=中性
    """
    if scenario == "多头延续":
        # 与 report.forecast_svg「多头延续」主路径终点 (up_tgt*1.03) 严格一致，避免校准锚与展示路径错位
        up_tgt = max(zg * 1.01, last * (1 + move)) * 1.03
        risk_level = zd * 0.94
    elif scenario in ("中枢震荡偏多", "高位整理未破前高"):
        up_tgt = zg * 1.03
        risk_level = zd * 0.94
    elif scenario == "背驰见底机会":
        up_tgt = zg * 1.02
        risk_level = zd * 0.93
    elif scenario in SC_BEAR:
        up_tgt = mid * 0.99   # 主路径=回落/中枢内，向上空间有限
        risk_level = zd * 0.92
    else:
        # 未命中任一已知情景(含 SC_BULL 未来新增成员)时, 用中性目标位兜底,
        # 但方向仍由下方 SC_BULL/SC_BEAR 单一来源判定, 杜绝「静默错方向」(R164)
        up_tgt = mid
        risk_level = zd * 0.99
    # R164: 主路径方向统一由单一来源常量判定, 避免分类成员变动时方向静默错判
    main_dir = 1 if scenario in SC_BULL else (-1 if scenario in SC_BEAR else 0)
    return up_tgt, risk_level, main_dir


def backtest_paths(klines, min_bi_pct=MIN_BI_PCT, horizon=60, step=20, with_stability=False):
    """推演路径历史命中率验证（预测准确性自校验）：
    滑动窗口回溯历史每个结构点 t（步进 step，t≥260 以保证均线/中枢完整），
    用当时数据 analyze 得到结构，按 _path_targets 锚定当时主/风险目标位，
    再看其后 horizon 日实际走势（用 high/low 而非 close 更贴近路径触及）落在
    主/次/风险哪条路径，统计各 scenario 命中率。
    返回 {"by_scenario": {sc: {n, main, alt, risk}}, "by_dir": {dir: {...}}, "total": {...}}。
      by_scenario —— 按精确分类分组（样本小，仅参考）
      by_dir     —— 按主路径方向分组（多头类 dir=1 / 空头类 dir=-1 / 中性 dir=0），
                    样本量大、稳健，是报告对照的主要依据
    这是直接校验「推演图概率标得准不准」的方法——p_main 是贝叶斯口径，而本函数
    用几何路径的实际兑现率交叉验证，二者对照可暴露校准偏差（偏乐观/偏保守）。

    关键修正（#23·校准真实性）：
      ① 命中判定改为「方向感知」。此前对所有方向统一用 hi>=up_tgt 判"主路径命中"，
         但空头情景 up_tgt=mid*0.99 低于现价，hi(区间最高)>=up_tgt 几乎恒真，
         导致空头指数"主路径命中率"被虚高到≈100%——path_hit_html 校准严重失真、
         且 forecast 据此锚定的概率不可信。现按 main_dir 分别判定：
           - 多头(main_dir=+1)：区间最高突破 up_tgt→主；最低跌破 risk_level→风险；否则次；
           - 空头(main_dir=-1)：最低触及 up_tgt(回落目标)→主；跌破更深 risk_level→风险；
                                  价格未回落(抗跌)→次(意外强势)；
           - 中性(main_dir=0)：围绕 mid 震荡→主；跌破 risk_level→风险；否则次。
      ② 样本近因加权。A股牛熊周期约 2~3 年，早年样本与当前 regime 可能已变，等权统计
         会稀释近期规律。现对每个历史样本按距今年限做指数衰减加权(w=0.5^age_years)，
         使校准更贴近当前市场状态、提升样本外稳健性；n/main/alt/risk 均为加权累计(浮点)。"""
    n = len(klines)
    by_sc = {}
    # R523: degen_* 为**纯增量**披露字段（退化口径统计，见循环内注释），不参与任何计算；
    #   加它们不改动 n/main/alt/risk/dir_main/dir_n 任一取值 ⇒ 对既有下游完全向后兼容。
    # R524: dw_* 同为**纯增量**字段 —— 方向未兑现(真实方向 != 主方向)样本的联合统计：
    #   dw_n = 方向未兑现的加权样本量; dw_risk = 其中「未来 horizon 内 lo<=risk_level」的加权量。
    #   供 report 余量分割改「方向口径条件概率」P(触风险|方向错)使用(见 report.py R524 注释)，
    #   亦不参与本函数任何既有统计。
    _z = lambda: {"n": 0.0, "main": 0.0, "alt": 0.0, "risk": 0.0,   # noqa: E731
                  "dir_main": 0.0, "dir_n": 0.0,
                  "dw_n": 0.0, "dw_risk": 0.0,
                  "degen_n": 0.0, "degen_main": 0.0, "degen_alt": 0.0, "degen_risk": 0.0}
    by_dir = {1: _z(), -1: _z(), 0: _z()}
    tot = {"n": 0.0, "main": 0.0, "alt": 0.0, "risk": 0.0}
    t = 260
    while t + horizon < n:
        sub = analyze(klines[:t + 1], min_bi_pct, with_stability=with_stability)
        zss = sub["zhongshu"]
        if not zss:
            t += step
            continue
        zs = zss[-1]
        zg, zd = zs["zg"], zs["zd"]
        mid = (zg + zd) / 2
        last = klines[t]["close"]
        sc = sub["classify"]["scenario"]
        # 用「当时最近完成笔的真实幅度」作为 move 锚（与 report.forecast_svg 口径一致），
        # 取代此前硬编码 0.05——否则校准命中率用的是 5% 固定目标、与展示路径(实测幅度)错位，
        # 导致 p_main 的命中率夹逼校准失真、预测概率不可信。
        _comp = sub["bis"][-2] if len(sub["bis"]) >= 2 else sub["bis"][-1]
        _move = max(abs(_comp["end_price"] / _comp["start_price"] - 1), 0.03)
        up_tgt, risk_level, main_dir = _path_targets(sc, zg, zd, mid, last, _move)
        hi = max(klines[i]["high"] for i in range(t + 1, t + 1 + horizon))
        lo = min(klines[i]["low"] for i in range(t + 1, t + 1 + horizon))
        # 方向感知命中判定（#23 修复空头情景虚高）
        if main_dir == 1:
            if hi >= up_tgt:
                hit = "main"
            elif lo <= risk_level:
                hit = "risk"
            else:
                hit = "alt"
        elif main_dir == -1:
            if lo <= risk_level:
                hit = "risk"
            elif lo <= up_tgt:       # 空头主路径=回落至 mid 附近，触及即兑现
                hit = "main"
            else:                    # 价格未回落(抗跌) → 意外强势，归为次路径
                hit = "alt"
        else:
            if hi >= up_tgt and lo > risk_level:
                hit = "main"
            elif lo <= risk_level:
                hit = "risk"
            else:
                hit = "alt"
        # 近因加权（#23）：age 以交易日计，约 244 日/年；w=0.5**(age/244)
        age = (n - t) / 244.0
        w = 0.5 ** age
        e = by_sc.setdefault(sc, {"n": 0.0, "main": 0.0, "alt": 0.0, "risk": 0.0})
        e["n"] += w
        e[hit] += w
        d = by_dir[main_dir]
        d["n"] += w
        d[hit] += w
        # R523 退化口径统计（**纯增量披露字段**，绝不参与判据 / 概率计算）：
        #   当主路径目标位已落在现价「顺方向一侧」之外时，主路径分支**无需兑现即成立**：
        #     · 空头 main_dir=-1：up_tgt = mid*0.99 >= last（现价已跌破中枢中位）
        #       ⇒ 判据 `lo <= up_tgt` 对任何「未跌破 risk_level」的区间恒真；
        #     · 多头 main_dir=+1：up_tgt（突破位）<= last（现价已在突破位之上）
        #       ⇒ 判据 `hi >= up_tgt` 恒真。
        #   此时 main 与 risk 互斥二分、alt 分支**不可达**（R523 实证 09-29：5/5 指数
        #   退化样本 alt ≡ 0.0%、main+risk ≡ 100%），故「主路径」列在该子集里实际度量的是
        #   「风险路径未兑现」，与「主路径兑现」不是同一件事 ⇒ 落点率被结构性抬高
        #   （R523 实证：退化子集 main 比非退化子集高 12.6~50.0pp，退化权重占 35~50%）。
        #   仅用于渲染层披露落点率的构成，**不改变 hit 判定、不进入任何加权**。
        if main_dir == -1:
            _degen = up_tgt >= last
        elif main_dir == 1:
            _degen = up_tgt <= last
        else:
            _degen = False
        if _degen:
            d["degen_n"] += w
            d["degen_" + hit] += w
        # 方向命中率(R172): 真实 net 方向与主路径方向一致的比例, 用于 p_main 上限诚实锚定。
        # 此前 p_main 上限锚的是「路径目标价命中率」(high/low 触及, 偏高), 而看板把 p_main 当
        # 方向概率展示; 实际方向命中更低, 导致高 p_main bin 系统性过自信。故单独累计方向命中率。
        if main_dir != 0:
            _real = klines[t + horizon]["close"]
            _rdir = 1 if _real > last else (-1 if _real < last else 0)
            d["dir_n"] += w
            if _rdir == main_dir:
                d["dir_main"] += w
            else:
                # R524 联合统计（纯增量）：方向未兑现样本中「触及风险位」的加权量。
                # risk_touch 独立于 hit 分类（多头 hi>=up_tgt 优先 ⇒ 存在 hit=main 但已触风险
                # 的样本，联合口径须按 lo<=risk_level 原始判定，不能复用 hit=="risk"）。
                d["dw_n"] += w
                if lo <= risk_level:
                    d["dw_risk"] += w
        tot["n"] += w
        tot[hit] += w
        t += step
    return {"by_scenario": by_sc, "by_dir": by_dir, "total": tot}


def forward_vol(closes, horizon=60, regime=True):
    """历史滚动"持有 horizon 交易日"**对数收益率**标准差（小数），用于推演置信锥带宽
    与结构存续概率——两者共用对数正态/几何布朗运动假设，σ 口径必须一致。

    关键修正（口径一致性 #）：此前返回「简单收益率」标准差，但置信锥带宽 med·σ·√f 与
    存续概率 Φ(ln(现价/ZD)/σ√2) 均在对数正态假设下推导；把简单收益 σ 直接套进对数正态
    公式会系统性错配：① 指数波动越大偏差越夸张（创业板 horizon≈30 日 simple σ=0.16 vs
    对数 σ=0.11，锥带宽此前虚胖约 50%）；② 结构存续概率被系统性低估约 7~8 个百分点
    （如创业板 69%→78%、中证500 83%→91%）。现统一改用对数收益 σ，使锥模型与存续概率
    自洽。regime=True 时按近 20 日对数波动率相对长期水平条件化：震荡市收窄、趋势/动荡市放大。"""
    rets = []
    for i in range(len(closes) - horizon):
        rets.append(math.log(closes[i + horizon] / closes[i]))
    if len(rets) < 30:
        return 0.095
    mean = sum(rets) / len(rets)
    var = sum((x - mean) ** 2 for x in rets) / len(rets)
    sigma = var ** 0.5
    if regime:
        sigma *= regime_factor(closes)
    return sigma


def adaptive_horizon(bis, merged=None):
    """按最近若干完成笔的平均持续交易日数自适应推演 horizon（#3），替代固定 60 日。

    修正：笔的 start/end 是「合并后 K 线」的索引，并非原始交易日索引。一笔可能跨越
    多根被包含处理吸收的 K 线，直接用合并索引差会系统性低估真实时长。传入 merged 后，
    用 merged[idx_start]/merged[idx_end] 还原到原始日线索引，得到真实的交易日的持续长度。
    """
    if not bis or len(bis) < 4:
        return 60
    durs = []
    for b in bis[-8:]:
        # R169: merged 为空列表或索引越界(退化输入)时退回简单笔内索引差估计,
        # 避免 merged[b["start"]] 抛 IndexError(原 merged is not None 不挡空/短列表)。
        if merged and b["start"] < len(merged) and b["end"] < len(merged):
            a = merged[b["start"]]["idx_start"]
            e = merged[b["end"]]["idx_end"]
            if e < a:
                a, e = e, a
            durs.append(e - a + 1)
        else:
            durs.append(abs(b["end"] - b["start"]) + 1)
    avg = sum(durs) / len(durs)
    return max(30, min(90, round(avg * 1.6)))


def regime_factor(closes):
    """近期对数波动率相对长期水平的比值（截面调节因子，单一来源）。

    震荡市(近期波动 < 长期) → 因子 <1，置信带宽收窄；趋势/动荡市(近期 > 长期) → 因子 >1，放宽。
    置信锥 σ(forward_vol) 与经验分位带离散度(_sd) 必须共用同一因子，否则两张不确定性图
    口径打架（创业板此前锥比经验带宽 27%、上证窄 11%）。夹逼 [0.6, 1.8] 防极端。"""
    import statistics
    daily = [math.log(closes[i + 1] / closes[i]) for i in range(len(closes) - 1)]
    if len(daily) < 40:
        return 1.0
    recent_sd = statistics.pstdev(daily[-20:])
    long_sd = statistics.pstdev(daily[-min(len(daily), 250):])
    if long_sd <= 0:
        return 1.0
    return max(0.6, min(1.8, recent_sd / long_sd))


def classify_regime(klines, win=60, bull=0.10, bear=-0.10):
    """按锚点前 win 交易日累计对数收益, 把市场环境分三档(无前视):
       牛(bull) > +10% | 熊(bear) < -10% | 其余震荡(range)。

    单一来源(R108): report.forecast_svg 的 regime 自适应置信带带宽缩放 与
    门禁(audit_tail_coverage / audit_forecast_calibration) 分 regime 覆盖分析(R80) 共用同一逻辑,
    保证「算带时取用的 regime」与「门禁切片用的 regime」口径精确一致, 否则自适应 κ 的改善
    会在门禁里测不到。klines 为含 'close' 键的 K 线列表; 取 anchor 之前 win 根, 无前视。"""
    if len(klines) < win + 2:
        return "range"
    pre = klines[-(win + 1):-1]  # anchor 之前的 win 根
    cum = 0.0
    for j in range(1, len(pre)):
        cum += math.log(pre[j]["close"] / pre[j - 1]["close"])
    if cum > bull:
        return "bull"
    if cum < bear:
        return "bear"
    return "range"


def realized_vol_annualized(closes, periods=244):
    """近 1 年(约 244 交易日)日对数收益率的标准差，年化（×√244），返回小数。
    作为专业度指标：量化指数近期波动剧烈程度，与缠论「结构健康/级别」互为补充。"""
    if len(closes) < 30:
        return None
    rets = [math.log(closes[i + 1] / closes[i]) for i in range(len(closes) - 1)]
    rets = rets[-periods:]  # 取近 1 年
    if len(rets) < 20:
        return None
    m = sum(rets) / len(rets)
    var = sum((x - m) ** 2 for x in rets) / len(rets)
    return var ** 0.5 * math.sqrt(periods)


# ---------- 8g-2. 均线多空排列（与缠论结构交叉验证，#4） ----------
def ma_alignment(closes):
    """返回 {ma20, ma60, ma120, ma250, alignment}；alignment: 多头排列/空头排列/纠缠。"""
    n = len(closes)
    if n < 260:
        return None
    ma20 = sum(closes[-20:]) / 20
    ma60 = sum(closes[-60:]) / 60
    ma120 = sum(closes[-120:]) / 120
    ma250 = sum(closes[-250:]) / 250
    if ma20 > ma60 > ma120 > ma250:
        alignment = "多头排列"
    elif ma20 < ma60 < ma120 < ma250:
        alignment = "空头排列"
    else:
        alignment = "纠缠"
    return {"ma20": round(ma20, 2), "ma60": round(ma60, 2), "ma120": round(ma120, 2),
            "ma250": round(ma250, 2), "alignment": alignment}


# ---------- 8g-3. 乖离率（BIAS）/ 超买超卖（#22 新增） ----------
def bias_indicator(closes):
    """乖离率：现价偏离均线的程度，量化「短线超买/超卖」——缠论结构之外的独立均值回归维度。
    返回 {bias20, bias60, state, level}。
      bias20 = (close-MA20)/MA20（短期超买超卖更敏感）；bias60 = (close-MA60)/MA60（中期趋势偏离）。
      state: 超买 / 超卖 / 中性；level: 极端(>±10%) / 明显(>±6%) / 轻度 / —。
    乖离过大提示「涨多了要回落 / 跌多了要反弹」的均值回归压力，与本级别缠论转折信号互为印证。"""
    n = len(closes)
    if n < 20:
        return None
    ma20 = sum(closes[-20:]) / 20 or 1e-9  # R173(BUG2): 退化全0价 ma20==0 时避免 ZeroDivisionError
    ma60 = ((sum(closes[-60:]) / 60) if n >= 60 else ma20) or 1e-9  # R278: 同族漏网 —— R173 只兜 ma20 漏了相邻行 ma60, n>=60 全0价时 bias60 除零(实测 analyze 全0K 崩于此)
    close = closes[-1]
    bias20 = (close - ma20) / ma20
    bias60 = (close - ma60) / ma60 if n >= 60 else 0.0
    ab = abs(bias20)
    if bias20 > 0.10:
        state, level = "超买", "极端"
    elif bias20 > 0.06:
        state, level = "超买", "明显"
    elif bias20 < -0.10:
        state, level = "超卖", "极端"
    elif bias20 < -0.06:
        state, level = "超卖", "明显"
    elif ab > 0.03:
        state, level = "中性", "轻度"
    else:
        state, level = "中性", "—"
    return {"bias20": round(bias20 * 100, 2), "bias60": round(bias60 * 100, 2),
            "state": state, "level": level,
            "ma20": round(ma20, 2), "ma60": round(ma60, 2)}


# ---------- 8g-4. ADX 趋势强度（Wilder，#专业度新增） ----------
def _adx_trend(adxv, pdi, mdi):
    """ADX 趋势强度定性：≥25 强趋势（方向由 ±DI 决定）；20~25 中等；<20 弱势震荡。"""
    if adxv >= 25:
        return "强趋势·" + ("多头" if pdi > mdi else "空头")
    if adxv >= 20:
        return "中等趋势"
    return "弱势震荡"


def adx(highs, lows, closes, period=14):
    """Wilder's ADX/DI：量化趋势强度（与方向无关），区分「趋势市/震荡市」的标准专业指标。
    返回 {adx, pdi, mdi, trend}；样本不足返回 None。ADX 与缠论「笔/中枢方向」互补——
    缠论给方向，ADX 给该方向是否具备趋势动能；低 ADX（震荡）下方向性信号可靠性下降、
    推演置信度应相应下调（见 forecast_confidence）。"""
    n = len(closes)
    if n < 2 * period + 1:
        return None
    tr = [0.0] * n
    pdm = [0.0] * n
    mdm = [0.0] * n
    for i in range(1, n):
        tr[i] = max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
        up = highs[i] - highs[i - 1]
        dn = lows[i - 1] - lows[i]
        if up > dn and up > 0:
            pdm[i] = up
        if dn > up and dn > 0:
            mdm[i] = dn
    atr = sum(tr[1:period + 1]) / period
    spdm = sum(pdm[1:period + 1]) / period
    smdm = sum(mdm[1:period + 1]) / period
    pdi = [0.0] * n
    mdi = [0.0] * n
    dx = [0.0] * n
    for i in range(period, n):
        atr = (atr * (period - 1) + tr[i]) / period
        spdm = (spdm * (period - 1) + pdm[i]) / period
        smdm = (smdm * (period - 1) + mdm[i]) / period
        p = 100 * spdm / atr if atr else 0.0
        m = 100 * smdm / atr if atr else 0.0
        pdi[i] = p
        mdi[i] = m
        dx[i] = 100 * abs(p - m) / (p + m) if (p + m) else 0.0
    a = 2 * period - 1
    if a >= n:
        return None
    adxv = sum(dx[period:a + 1]) / period
    for i in range(a + 1, n):
        adxv = (adxv * (period - 1) + dx[i]) / period
    return {"adx": round(adxv, 1), "pdi": round(pdi[n - 1], 1), "mdi": round(mdi[n - 1], 1),
            "trend": _adx_trend(adxv, pdi[n - 1], mdi[n - 1])}


# ---------- 8g-5. 最大回撤（专业风险度量，#专业度新增） ----------
def max_drawdown(closes, dates=None):
    """区间内最大回撤（峰值到谷值最大跌幅，小数→返回百分比）。返回 {mdd, peak_date, trough_date}。
    作为专业风险度量，与年化波动率互相补充：波动率看「抖不抖」，回撤看「最坏亏多少」。"""
    if len(closes) < 2:
        return None
    peak = closes[0]
    peak_i = 0
    mdd = 0.0
    ti = 0
    for i, c in enumerate(closes):
        if c > peak:
            peak = c
            peak_i = i
        # R278: peak<=0(全0/全负退化序列)时跳过回撤计算 —— 与 R173 bias_indicator
        # ma20==0 除零防护同族, 彼时只补了 bias 漏了 mdd: dd=(c-peak)/peak 在全 0 价
        # 序列下 ZeroDivisionError(实测 analyze(全0 K线) 崩在此处, 系全链路唯一除零盲点)。
        # 上游净化(R271)保证生产价>0 不可达, 但防御先例下补齐消除同族漏洞。
        if peak <= 0:
            continue
        dd = (c - peak) / peak
        if dd < mdd:
            mdd = dd
            ti = i
    return {"mdd": round(mdd * 100, 1),
            "peak_date": dates[peak_i] if dates else "",
            "trough_date": dates[ti] if dates else ""}


# ---------- 8g-6. 量能趋势（放量/缩量，#专业度新增） ----------
def vol_trend(volumes):
    """近 20 日成交量均量 / 近 60 日成交量均量，量化量能趋势。
    放量(>1.15)常伴随突破有效性提升；缩量(<0.85)提示动能衰减、方向待确认。
    返回 {ratio, state}。"""
    n = len(volumes)
    if n < 60:
        return None
    recent = sum(volumes[-20:]) / 20.0
    base = sum(volumes[-60:]) / 60.0
    ratio = recent / base if base else 1.0
    state = "放量" if ratio > 1.15 else ("缩量" if ratio < 0.85 else "温和")
    return {"ratio": round(ratio, 2), "state": state}


# ---------- 8d. 结构健康度（0-100，多空力量量化） ----------
def health_score(klines, r, wcls):
    s = 50
    cls = r["classify"]
    zs = r["zhongshu"][-1] if r["zhongshu"] else None
    close = klines[-1]["close"]
    if zs:
        if close > zs["zg"]:
            s += 15
        elif close < zs["zd"]:
            s -= 15
    if cls["last_bi_dir"] == 1:
        s += 10
    elif cls["last_bi_dir"] == -1:
        s -= 10
    # R364: last_bi_dir==0(空 bis/退化骨架 classify 早返回, scenario=数据不足)不进任何方向分——
    # 原 else 分支把 0 当 -1 惩罚(无数据被当作看空), 与 R363 report 侧 levels_table syn 守卫同族。
    # 对齐判定同理: 仅双方方向均有效(±1)才评对齐; 0==0 原判"对齐"+15、0 vs ±1 原判"背离"-10 均失实。
    if cls.get("last_bi_dir") in (1, -1) and wcls.get("last_bi_dir") in (1, -1):
        if cls.get("last_bi_dir") == wcls.get("last_bi_dir"):
            s += 15
        else:
            s -= 10
    recent_bc = [b for b in r["beichi"] if b["bi_index"] >= len(r["bis"]) - 4]  # R173(BUG4)
    if any(b["type"] == "top" for b in recent_bc):
        s -= 10
    if any(b["type"] == "bottom" for b in recent_bc):
        s += 10
    return max(0, min(100, s))


# ---------- 8e. 推演置信度（0-100） ----------
def forecast_confidence(r, wcls, bt, breadth_bias=0):
    c = 40
    cls = r["classify"]
    # R364: 方向对齐仅当双方 dir 均有效(±1)才判定——原 0==0(数据不足骨架)判"对齐"+20 虚高置信,
    # 0 vs ±1 亦非真"背离"。任一层方向未知时对齐无从判定, 不加不减(起点 40 已偏保守)。
    _d0, _w0 = cls.get("last_bi_dir"), wcls.get("last_bi_dir")
    if _d0 in (1, -1) and _w0 in (1, -1):
        c += 20 if _d0 == _w0 else -10
    recent_bc = [b for b in r["beichi"] if b["bi_index"] >= len(r["bis"]) - 4]  # R173(BUG4)
    # ⚠ R492 说明（有意保持"叠加"语义，勿与上面的方向判据合并）：这两项是**两个独立的风险
    #   因子**——顶背驰扣分表达"见顶风险"，底背驰加分表达"见底机会"，并存时净 −5 正是
    #   "多空力度同时衰竭、方向不明"的诚实表达。而下面 `_want_kind` 是**二选一**（选哪个
    #   方向的胜率），必须唯一 ⇒ 才统一到 pick_recent_bc。两者语义不同，不可同源化。
    if any(b["type"] == "top" for b in recent_bc):
        c -= 15
    if any(b["type"] == "bottom" for b in recent_bc):
        c += 10
    # 均线多空排列交叉验证：与缠论结构结论冲突时降权（#4）
    ma = cls.get("ma_alignment")
    if ma and ma["alignment"] != "纠缠":
        bull = cls["scenario"] in SC_BULL
        if (ma["alignment"] == "空头排列" and bull) or (ma["alignment"] == "多头排列" and not bull):
            c -= 10
    # 方向感知胜率校准（R158）：按当前结构方向选对应买卖点 20 日同向胜率，避免方向错配——
    # 底背驰(看多)用一类买、顶背驰(看空)用一类卖，无背驰按趋势方向选。此前固定优先"一类买"，
    # 顶背驰指数会错用看多胜率，使看空置信度被错误抬升/压低（latent：当前 5 指数均底背驰/无背驰故未触发）。
    # R492(Ⓑ): 与 classify 用**同一判据**取主背驰方向（旧实现此处底优先、classify 顶优先，
    #   两处对并存窗口给出相反方向 ⇒ 会出现"场景判见顶、胜率却按见底取"的自相矛盾）。
    _bc_main0, _ = pick_recent_bc(recent_bc)
    _bc_top0 = (_bc_main0 == "top")
    _bc_bot0 = (_bc_main0 == "bottom")
    _sc0 = cls["scenario"]
    _bull_sc = _sc0 in SC_BULL
    _bear_sc = _sc0 in SC_BEAR
    if _bc_bot0 or (_bull_sc and not _bc_top0):
        _want_kind = "一类买"
    elif _bc_top0 or _bear_sc:
        _want_kind = "一类卖"
    else:
        _want_kind = None
    wr = None
    if _want_kind is not None and _want_kind in bt and 20 in bt[_want_kind]:
        st = bt[_want_kind][20]
        # 贝叶斯收缩（R158）：小样本高/低胜率不可靠，向 50%(无信息先验)收缩，避免小样本过拟合——
        # n=5 的 100% 胜率若直接 (wr-0.5)*40=+20 会虚高置信度。8 伪样本先验，收缩系数 n/(n+8)。
        if st["n"] >= 3:
            _n = st["n"]
            wr = 0.5 + (st["win_rate"] - 0.5) * (_n / (_n + 8.0))
    if wr is not None:
        c += (wr - 0.5) * 40
    # ADX 趋势强度交叉验证（#专业度）：低 ADX(弱势震荡)→方向性信号可靠性下降，推演置信度下调；
    # 高 ADX(强趋势)→结构动能延续，方向信号更可信、置信度上调。与缠论方向判断互补。
    _adx = r.get("adx")
    if _adx and _adx.get("adx") is not None:
        if _adx["adx"] < 20:
            c -= 6
        elif _adx["adx"] >= 30:
            c += 4
    # 量能确认（缠论核心确认条件）：最近背驰若伴随量能萎缩（量价背离），
    # 方向性信号更可信——缩量背驰比放量背驰可靠性更高（放量背驰常是出货而非转折）。
    _bc_vol_confirmed = any(b.get("vol_confirm") for b in recent_bc)
    if recent_bc:
        if _bc_bot0 and _bc_vol_confirmed:
            c += 5   # 底背驰+缩量：量价背离确认底部夯实，见底可信度提升
        if _bc_top0 and _bc_vol_confirmed:
            c -= 5   # 顶背驰+缩量：量价背离确认顶部，见顶风险提升
    c += breadth_bias  # 跨指数市场宽度：全市场同向时调升/调降推演置信度（系统性环境对齐度）
    return max(0, min(100, int(c)))


def analyze(klines, min_bi_pct=MIN_BI_PCT, with_stability=True):
    if not klines:
        # R173(BUG1): 空入空出——下游多处依赖 closes[-1]/bis, 空序列必须早退, 否则 IndexError。
        # 返回最小安全骨架(与 classify 空守卫同口径), 调用方应避免传入空序列。
        return {"classify": {"scenario": "数据不足", "detail": "", "position": "无中枢",
                             "last_bi_dir": 0, "last_bi_pct": 0.0, "seg_bc_bottom": False,
                             "seg_bc_top": False, "cross_conflict": None,
                             "interval_nesting": "", "month_context": "",
                             "trend_type": "", "month_dir": 0, "week_dir": 0,
                             "week_scenario": "数据不足", "month_scenario": "数据不足",
                             "resonance": "", "ma_alignment": None},
                "bis": [], "merged": [], "zhongshu": [], "dif": [], "dea": [], "hist": [],
                "beichi": [], "signals": [], "segments": [], "seg_beichi": [],
                "seg_signals": [],
                "agreement": {"ok": 0, "total": 0, "rate": 0.0},
                "captured": [], "capture_rate": 0.0, "stability": None,
                "gaps": [], "bias": None, "adx": None, "mdd": None, "vol_trend": None}
    merged = merge_inclusion(klines)  # R173(BUG1 修复回归): 早退块误删此行, 致 happy path NameError
    bis = build_bi(merged, min_bi_pct)
    zss = build_zhongshu(bis)
    closes = [k["close"] for k in klines]
    dif, dea, hist = macd(closes)
    # 仅用「已完成笔」(排除最后一支进行中的当前笔) 做背驰与买卖点识别：
    # 未完成笔的末端价是实时临时的，参与识别会产生「未来函数」式伪信号
    # （实测每指数均出现 1 个买卖点落在未完成笔上）。缠论严格只允许已完成笔参与信号确认；
    # 回测虽用 exclude_last 兜底，但实时渲染的买卖点三角会误导。段级背驰因已有近2年+间距
    # 限制且非买卖点信号，保持全笔不参与此排除。
    bis_done = bis[:-1] if len(bis) > 1 else bis
    beichis = find_beichi(bis_done, hist, merged)
    beichis = classify_beichi_type(beichis, bis_done, zss)
    # 量能背离确认：背驰段本身应是"价创新高/低、量能却萎缩"的背离结构。
    # 取该笔覆盖 K 线的成交量之和，与前一同向笔比较：当前段量能 < 前段 → 量价背离确认。
    vols = [k["volume"] for k in klines]

    def _bi_vol(bi):
        s = merged[bi["start"]]["idx_start"]
        e = merged[bi["end"]]["idx_end"]
        if e < s:
            s, e = e, s
        return sum(vols[s:e + 1])

    # 量能背离确认：以"同方向笔成交量的中位数"为基准（比单纯取上一支同向笔更稳健，
    # 避免隔了很久的巨量笔造成误判）。当前段量能 < 中位数*0.92 才标记"量✓"。
    _vol_by_dir = {}
    for _b in bis:
        _vol_by_dir.setdefault(_b["dir"], []).append(_bi_vol(_b))
    _vol_med = {}
    for _d, _vs in _vol_by_dir.items():
        _vs_sorted = sorted(_vs)
        _vol_med[_d] = _vs_sorted[len(_vs_sorted) // 2] if _vs_sorted else 0
    for bc in beichis:
        i = bc["bi_index"]
        d = bis[i]["dir"]
        med = _vol_med.get(d, 0)
        _v = _bi_vol(bis[i])
        bc["vol_confirm"] = bool(med > 0 and _v < med * 0.92)
        # 量能量化（#预测优化·F）：背驰段量能较前段中位数萎缩百分比的倒数——量缩(比值<1)背驰更可信、
        # 量增(比值>1)提示背离可能不成立（或为中继）。反馈进概率合成的背驰强度修正。
        bc["vol_ratio"] = round(_v / med, 3) if med > 0 else None
    signals = find_signals(bis_done, zss, beichis, klines, merged)
    segments = build_segments(bis, zss)
    seg_beichi = find_beichi_segment(segments, hist, merged)
    # R478: 段级（线段级别）买卖点 —— 级别联立第二级。见 find_seg_signals 的说明。
    # 独立于 signals：笔级统计口径（回测/稳健性表）**一行不改**，段级另成一家，
    # 图上门两者并列标注、表里分列统计 ⇒ 用户既能看见，又不破坏历史可比性。
    seg_signals = find_seg_signals(bis_done, segments, seg_beichi, zss, klines, merged)
    ma = ma_alignment(closes) if len(closes) >= 260 else None
    cls = classify(bis, zss, beichis, closes[-1], None, segments, seg_beichi)
    cls["ma_alignment"] = ma
    gaps = find_gaps(klines)
    bis_strict = build_bi_strict(merged)
    ok, tot, agree = bi_agreement(bis, bis_strict)
    captured = known_pivot_capture({"merged": merged, "bis": bis})
    capture_rate = len(captured) / len(KNOWN_PIVOTS) if KNOWN_PIVOTS else 0
    stability = classification_stability(klines, min_bi_pct) if with_stability else None
    bias = bias_indicator(closes)
    adx_r = adx([k["high"] for k in klines], [k["low"] for k in klines], closes)
    mdd = max_drawdown(closes, [k["date"] for k in klines])
    vt = vol_trend([k["volume"] for k in klines])
    return {
        "merged": merged, "bis": bis, "zhongshu": zss,
        "dif": dif, "dea": dea, "hist": hist,
        "beichi": beichis, "signals": signals, "classify": cls,
        "segments": segments, "seg_beichi": seg_beichi,
        "seg_signals": seg_signals,
        "agreement": {"ok": ok, "total": tot, "rate": agree},
        "captured": captured, "capture_rate": capture_rate,
        "stability": stability, "gaps": gaps, "bias": bias,
        "adx": adx_r, "mdd": mdd, "vol_trend": vt,
    }


# ---------- 8. 信号回测 ----------
def backtest_signals(klines, result, horizons=(5, 10, 20, 60), exclude_last=False, signals=None):
    """对每个买卖点信号，统计其后 h 个交易日的收益与方向胜率。
    买点：ret>0 为胜；卖点：ret<0 为胜。返回 {kind: {h: {n, win_rate, avg_ret}}}
    exclude_last=True 时，丢弃每个信号类型的最近一次出现——避免用「当前结构自身所对应的那支信号」
    去校准「当前结构之后」的胜率（样本内泄漏，会系统性偏乐观：自身胜率高→据此预测后续也高）。
    R478: 新增 signals= 覆盖参数（默认 None ⇒ 用 result["signals"] 的笔级信号）。
    段级信号（result["seg_signals"]）走同一套统计口径但**单独成表行**，不与笔级混计 ——
    两族样本性质不同（段级样本少、周期长），混在一起会污染笔级的历史可比性。"""
    merged, bis = result["merged"], result["bis"]
    n = len(klines)
    # 按类型收集原始样本；exclude_last 时去掉每类最近一次（signals 已按 bi_index 升序）
    by_kind = {}
    for s in (result["signals"] if signals is None else signals):
        b = bis[s["bi_index"]]
        idx = merged[b["end"]]["idx_end"]
        entry = klines[idx]["close"]
        kind = s["kind"][:3]  # 一类买/一类卖/三类买/三类卖
        by_kind.setdefault(kind, []).append((idx, entry, s["dir"]))
    if exclude_last:
        for k in by_kind:
            if by_kind[k]:
                by_kind[k].pop()
    agg = {}
    for kind, samples in by_kind.items():
        for idx, entry, sdir in samples:
            for h in horizons:
                if idx + h >= n:
                    continue
                ret = klines[idx + h]["close"] / entry - 1
                win = (ret > 0) if sdir == 1 else (ret < 0)
                st = agg.setdefault(kind, {}).setdefault(h, {"n": 0, "win": 0, "sum": 0.0})
                st["n"] += 1
                st["win"] += 1 if win else 0
                st["sum"] += ret
    out = {}
    for kind, hs in agg.items():
        out[kind] = {}
        for h, st in hs.items():
            out[kind][h] = {
                "n": st["n"],
                "win_rate": st["win"] / st["n"] if st["n"] else 0,
                "avg_ret": st["sum"] / st["n"] if st["n"] else 0,
            }
    return out


# ---------- 8b. 样本外稳健性检验 ----------
def backtest_robustness(klines, result, splits=("2022-01-01", "2023-01-01", "2024-01-01"),
                        horizons=(10, 20, 60), exclude_last=True):
    """样本外稳健性检验（滚动 walk-forward）：用多个切分点分别把买卖点信号分为「早年」与
    「切分后（近年）」两段（R564：分界点固定、该段跨度随日历年份延长，非固定两年），各自统计全部六类买卖点信号（一类买/卖、二类买/卖、三类买/卖，
    按信号方向判胜负：买点 ret>0 胜 / 卖点 ret<0 胜）的胜负率与平均收益；
    R326: 每个切分点单独折算胜率后对切分点取均值（真 walk-forward 均值）——
    此前的 pooled 累计会让早年样本跨切分重复计数 2~3 次，把「近年胜率衰减」信号
    稀释成≈0（实测 sh000300 单切分 2022 decay=-0.146 vs pooled 3 切分 0.001），
    使「检测近年是否过拟合衰减」的核心功能失效。early/recent 累计结构保留供渲染。
    返回 {"early": {...}, "recent": {...}, "split": splits, "walk_forward": {splits, early_rate, recent_rate, decay}}。
    early/recent 结构与原单切分兼容（供 robustness_table 直接渲染）。"""
    merged, bis = result["merged"], result["bis"]
    n = len(klines)
    by_kind = {}
    for s in result["signals"]:
        b = bis[s["bi_index"]]
        idx = merged[b["end"]]["idx_end"]
        date = klines[idx]["date"]
        kind = s["kind"][:3]
        by_kind.setdefault(kind, []).append((idx, s["dir"], date))
    if exclude_last:
        for k in by_kind:
            if by_kind[k]:
                by_kind[k].pop()

    def calc(samples):
        agg = {}
        for kind, idx, sdir, _d in samples:
            for h in horizons:
                if idx + h >= n:
                    continue
                ret = klines[idx + h]["close"] / klines[idx]["close"] - 1
                win = (ret > 0) if sdir == 1 else (ret < 0)
                st = agg.setdefault(kind, {}).setdefault(h, {"n": 0, "win": 0, "sum": 0.0})
                st["n"] += 1
                st["win"] += 1 if win else 0
                st["sum"] += ret
        # 返回累加结构 {n, win, sum}，由 _finalize 在跨切分聚合后统一折算 win_rate/avg_ret，
        # 使多切分聚合时按样本量正确加权（而非对单 split 的胜率做简单平均）。
        return agg

    def _merge(dst, src):
        for k, hs in src.items():
            for h, st in hs.items():
                d = dst.setdefault(k, {}).setdefault(h, {"n": 0, "win": 0, "sum": 0.0})
                d["n"] += st["n"]; d["win"] += st["win"]; d["sum"] += st["sum"]

    def _finalize(acc):
        out = {}
        for k, hs in acc.items():
            out[k] = {h: {"n": st["n"],
                          "win_rate": st["win"] / st["n"] if st["n"] else 0,
                          "avg_ret": st["sum"] / st["n"] if st["n"] else 0}
                      for h, st in hs.items()}
        return out

    def _rate(d):
        rs = [st["win_rate"] for k, hs in d.items() for h, st in hs.items() if st["n"] > 0]
        return sum(rs) / len(rs) if rs else 0.0

    early_acc, recent_acc = {}, {}
    early_rates, recent_rates = [], []   # R326: per-split 胜率，跨切分取真均值
    for split in splits:
        samples_all = [(k, i, d, dt) for k in by_kind for (i, d, dt) in by_kind[k]]
        _e_i = calc([s for s in samples_all if s[3] < split])
        _r_i = calc([s for s in samples_all if s[3] >= split])
        _merge(early_acc, _e_i)
        _merge(recent_acc, _r_i)
        # R326: pooled 累计会把早年样本跨切分重复加权, 稀释「近年衰减」信号; 每切分
        # 单独折算胜率后收集, 对切分点取均值(与 docstring「聚合取均值」语义一致)。
        if any(st["n"] > 0 for hs in _e_i.values() for st in hs.values()):
            early_rates.append(_rate(_finalize(_e_i)))
        if any(st["n"] > 0 for hs in _r_i.values() for st in hs.values()):
            recent_rates.append(_rate(_finalize(_r_i)))
    early = _finalize(early_acc)
    recent = _finalize(recent_acc)

    _er = sum(early_rates) / len(early_rates) if early_rates else 0.0
    _rr = sum(recent_rates) / len(recent_rates) if recent_rates else 0.0
    wf = {"splits": list(splits), "early_rate": round(_er, 3),
          "recent_rate": round(_rr, 3), "decay": round(_rr - _er, 3)}
    return {"early": early, "recent": recent, "split": splits, "walk_forward": wf}


if __name__ == "__main__":
    _base = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(_base, "data.json"), encoding="utf-8") as f:
        data = json.load(f)
    for sym, d in data.items():
        r = analyze(d["klines"])
        print("%s %s: 合并K线%d 笔%d 中枢%d 背驰%d | %s" % (
            sym, d["name"], len(r["merged"]), len(r["bis"]),
            len(r["zhongshu"]), len(r["beichi"]), r["classify"]["scenario"]))
