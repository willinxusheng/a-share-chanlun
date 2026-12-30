# -*- coding: utf-8 -*-
"""
audit_interval_nest.py — R556 大小级别区间套「数据链」独立门禁（审计轮专用，不挂 CI 阻断）

为什么需要：分钟产物与 R549 的情绪产物同属「CI 每班现算、不回写仓库」类型，
一旦 asof 与日线错位、某级别静默缺失或 bar 损坏，report.py 会整体降级为
「不调置信度」——页面不报错、功能悄悄失效，正是 R549 那类静默漂移。
本门禁把数据链显式钉死：对齐 / 覆盖 / OHLC 自洽 / 日期单调 / bias 边界。

降级态（产物不存在）不算故障：输出 ⚠️ 并放行（设计为可缺失），
但**产物存在却损坏**一律 ❌ 且退出码 1。

用法: python3 audit_interval_nest.py
"""
import json
import os
import re
import sys

import chanlun
import interval_nest

BASE = os.path.dirname(os.path.abspath(__file__))
SYMS = ["sh000001", "sh000300", "sz399001", "sz399006", "sh000905"]


def run():
    print("=== 大小级别区间套数据链门禁 (audit_interval_nest, R556) ===")
    dpath = os.path.join(BASE, "data.json")
    mpath = os.path.join(BASE, "minute_klines.json")
    data = json.load(open(dpath, encoding="utf-8"))
    last_date = max(v["meta"]["last_date"] for v in data.values())

    if not os.path.exists(mpath):
        print("  ⚠️ minute_klines.json 不存在（降级态：区间套不参与预测，非故障）")
        print("  OK: 降级态放行（report.py 已验证会自动显示「不调置信度」）")
        return True
    rec = json.load(open(mpath, encoding="utf-8"))
    problems = []

    if rec.get("asof") != last_date:
        problems.append("asof=%s 与日线末根 %s 不一致（错配须整体不激活）"
                        % (rec.get("asof"), last_date))
    syms = rec.get("syms") or {}
    for s in SYMS:
        if s not in syms:
            problems.append("%s: 缺整段分钟数据" % s)
            continue
        for p in interval_nest.PERIODS:
            bars = (syms[s] or {}).get(p)
            if not isinstance(bars, list) or len(bars) < 60:
                problems.append("%s.%s: 序列缺失或不足 60 根" % (s, p))
                continue
            prev = None
            for i, b in enumerate(bars):
                o, c, h, l = b["open"], b["close"], b["high"], b["low"]
                if not (h >= max(o, c) and l <= min(o, c) and h >= l and l > 0):
                    problems.append("%s.%s[%d]: OHLC 不自洽" % (s, p, i))
                if b.get("volume", 0) < 0:
                    problems.append("%s.%s[%d]: 负成交量" % (s, p, i))
                dt = b.get("date", "")
                if prev is not None and dt <= prev:
                    problems.append("%s.%s[%d]: 日期非单调 (%s<=%s)" % (s, p, i, dt, prev))
                prev = dt
            # 末根必须落在日线末根当天（防用旧分钟数据套新日线）
            if bars[-1]["date"][:10] != last_date:
                problems.append("%s.%s: 末根 %s 与日线 %s 不同日" % (s, p, bars[-1]["date"][:10], last_date))

    # 分析链与 bias 边界
    results = {s: chanlun.analyze(data[s]["klines"]) for s in SYMS}
    out = interval_nest.load_and_analyze(data, results, last_date, path=mpath)
    for s in SYMS:
        v = out.get(s) or {}
        if not isinstance(v.get("bias"), int) or abs(v["bias"]) > 6:
            problems.append("%s: bias 越界 %r（须 ∈[-6,6]）" % (s, v.get("bias")))
        if not v.get("status") or not v.get("desc"):
            problems.append("%s: status/desc 为空" % s)
        if v.get("available") and not v.get("levels"):
            problems.append("%s: 激活态却无三级明细" % s)

    # ---- R557: 证据强度单调性 / 倒挂回归合成断言 ----
    # 21 道原有门禁对「把双末笔转向抬成 L3」全部放行(rc=0)，属盲区。
    # 这里直接调用生产纯函数 convergence_grade，把判定口径与幅度表钉死。
    _seq = [(1, "—"), (2, "弱"), (2, "强"), (3, "强")]
    _mags = [interval_nest.MAG_BY.get(k, 0) for k in _seq]
    if _mags != sorted(_mags) or len(set(_mags)) != len(_mags):
        problems.append("bias 幅度表非严格单调递增: %r" % (_mags,))
    _g = {p: interval_nest.convergence_grade(*p) for p in
          [(-1, 0), (0, 0), (0, 2), (1, 1), (1, 2), (2, 0), (2, 1), (2, 2)]}
    for _p, (_lv, _st, _mag) in _g.items():
        if not (0 <= _mag <= 6):
            problems.append("convergence_grade%s mag=%d 越界" % (_p, _mag))
    if _g[(2, 0)][2] <= _g[(1, 1)][2]:
        problems.append("证据倒挂回归: 30F真背驰 bias=%d <= 双末笔转向 bias=%d"
                        % (_g[(2, 0)][2], _g[(1, 1)][2]))
    if _g[(1, 2)][0] >= 3:
        problems.append("不可跳级被破坏: (1,2) 判为 L%d" % _g[(1, 2)][0])
    if _g[(2, 2)][0] != 3:
        problems.append("L3 门槛异常: (2,2)=L%d（须 L3 双段内背驰）" % _g[(2, 2)][0])
    if _g[(2, 1)][0] >= 3:
        problems.append("L3 过度: 5F 仅末笔转向 (2,1) 被判 L%d（须 ≤L2）" % _g[(2, 1)][0])

    # ---- R559: _confirm 段锚定行为合成断言 ----
    # 上述 convergence_grade 断言只测「给定 g30/g5 → level/bias」，测不到 _confirm 是否
    #   把「段外近端背驰」误判成「段内同向背驰」（即 g5 本身是否算错）。这里直接喂合成 state。
    _anchor = ("2026-11-26 13:30", "2026-11-26 14:30")
    # 反例1：段内无同向背驰，但近端(段外)有同向背驰 → 必须 ≤ grade 1，绝不能是 2
    _s5_out = {"bcs": [{"type": "bottom", "start": "2026-12-07 13:40", "end": "2026-12-11 10:50"}],
               "bc_dir": 1, "last_bi_dir": 1, "first": "2026-12-03 10:55", "last": "2026-12-11 15:00"}
    _go, _to = interval_nest._confirm(_s5_out, 1, _anchor)
    if _go >= 2:
        problems.append("R559 回归: 5F 段外近端背驰被判 grade=%d(%s)，冒充段内收敛" % (_go, _to))
    # 正例1：段内确有同向背驰 → 必须 grade 2（证明 L3 能力没被误杀）
    _s5_in = {"bcs": [{"type": "bottom", "start": "2026-11-26 13:00", "end": "2026-11-26 14:20"}],
              "bc_dir": 1, "last_bi_dir": 1, "first": "2026-11-20 10:00", "last": "2026-12-11 15:00"}
    _gi, _ti = interval_nest._confirm(_s5_in, 1, _anchor)
    if _gi != 2:
        problems.append("R559 误杀: 5F 段内同向背驰被判 grade=%d(%s)，应 grade 2" % (_gi, _ti))
    # 反例2：无 anchor 时近端同向背驰仍回退 grade 2（兼容披露路径，不应被误改）
    _gn, _tn = interval_nest._confirm(_s5_out, 1, None)
    if _gn != 2:
        problems.append("无anchor回退异常: 近端同向背驰判 grade=%d（应保留 grade 2 兼容）" % _gn)
    # 生产实际输出与纯函数一致性（levels.confirmed 如实记录 g30/g5，可反推）
    for s in SYMS:
        v = out.get(s) or {}
        if not v.get("available") or v.get("pivot_dir", 0) == 0:
            continue
        # R563: 旧版对过期态直接 continue ⇒ 收敛级别、bias 完全不受约束。
        #   实跑注入证明：把过期态 bias 改成 +6 且同步改面板，门禁仍打「OK 全部通过」。
        #   现改为：结构自洽照常反推（level），但过期态 bias 必须严格为 0。
        _is_stale = "过期" in (v.get("status") or "")
        conf = [x.get("confirmed", 0) for x in (v.get("levels") or [])]
        if len(conf) != 3:
            problems.append("%s: 三级明细不足 3 行" % s)
            continue
        _lv, _st, _mag = interval_nest.convergence_grade(conf[1], conf[2])
        _expect = 0 if _is_stale else (_mag if (v.get("polarity", 0) != 0 and _lv >= 2) else 0)
        if _lv != v.get("level") or abs(v.get("bias", 0)) != _expect:
            problems.append("%s: 实际(L%d,bias%d) 与 convergence_grade(%d,%d)=(L%d,mag%d) 不符"
                            % (s, v.get("level", 0), v.get("bias", 0),
                               conf[1], conf[2], _lv, _mag))

    # ---- R559: 段锚定真实性（防「段外近端背驰冒充段内收敛」）----
    # 上述 convergence_grade 反推只校验 level/bias 自洽，抓不到「confirmed=2 是段内还是段外」。
    # 旧 bug（R558 同族）：_confirm 在「有 anchor 但段内无 hit」时 fall through 到近端判据，
    #   使 5F 的 12 月近端背驰冒充 11-26 的 30F 背驰段确认 → L2强+3 虚抬成 L3强+6。
    # 这里直接复算结构：confirmed=2 的级别**必须**真有「段内同向背驰」。
    for s in SYMS:
        v = out.get(s) or {}
        if not v.get("available") or v.get("pivot_dir", 0) == 0:
            continue
        # R563: 过期态的「结构曾经确认」同样是事实陈述，段锚定真实性照常校验，
        #   不能因为已过期就放任 confirmed=2 由段外近端背驰冒充。
        lv = v.get("levels") or []
        if len(lv) != 3:
            continue
        g30, g5 = lv[1].get("confirmed", 0), lv[2].get("confirmed", 0)
        pdir = v["pivot_dir"]
        ptype = "bottom" if pdir == 1 else "top"
        day_r = results[s]
        rb = chanlun.recent_beichis(day_r["bis"], day_r["beichi"])
        main_bc, _ = chanlun.pick_recent_bc(rb)
        pb = chanlun.pick_scenario_bc(rb, main_bc)
        s30 = interval_nest._level_state(rec["syms"][s]["m30"], interval_nest.MIN_BI_M30)
        s5 = interval_nest._level_state(rec["syms"][s]["m5"], interval_nest.MIN_BI_M5)
        anchor30 = None
        if pb:
            pbi = day_r["bis"][pb["bi_index"]]
            anchor30 = (pbi["date_start"], pbi["date_end"])
        hits30 = []
        if anchor30:
            hits30 = [b for b in s30["bcs"] if b["type"] == ptype
                      and anchor30[0][:10] <= b["end"][:10] <= anchor30[1][:10]]
        if g30 == 2 and not hits30:
            problems.append("%s: 30F confirmed=2 但段内无同向背驰（段外冒充）" % s)
        anchor5 = (hits30[-1]["start"], hits30[-1]["end"]) if hits30 else None
        hits5 = []
        if anchor5:
            hits5 = [b for b in s5["bcs"] if b["type"] == ptype
                     and anchor5[0][:10] <= b["end"][:10] <= anchor5[1][:10]]
        if g5 == 2 and (not anchor5 or not hits5):
            problems.append("%s: 5F confirmed=2 但段内无同向背驰（anchor5=%s hits=%d，段外近端冒充）"
                            % (s, anchor5, len(hits5)))
    # ---- R560: 盘中 asof 截断（防「盘中 CI 静默全量降级」回归）----
    # 12-16 12:59 线上实测：日线 asof=12-15、分钟末根=12-16 11:30(盘中)，
    #   analyze_nesting 末根同日校验把整份产物判错配 → 报告「激活 0/5、bias +0」，
    #   而对齐数据本应「激活 5/5、bias +14」。修法是 fetch_all 写入前按 asof 截断。
    _a = "2026-12-15"
    _bars_mix = [{"date": "2026-12-14 14:00"}, {"date": "2026-12-15 15:00"},
                 {"date": "2026-12-16 11:30"}, {"date": "2026-12-16 13:30"}]
    _cut = interval_nest.trim_to_asof(_bars_mix, _a)
    # R562: 防御性判型 —— 旧版直接 len(_cut) 时，若 trim_to_asof 被改成返回 None
    #   （故障注入实测）门禁以 TypeError 崩溃退出，虽然 rc≠0 也拦住了，但给不出
    #   任何 ❌ 诊断，与「门禁要指名道姓说清哪里坏」的纪律不符。改为显式报问题。
    if not isinstance(_cut, list):
        problems.append("R560 截断失效: trim_to_asof 返回非 list(%s)，门禁拒绝静默放行"
                        % type(_cut).__name__)
    elif len(_cut) != 2 or any(b["date"][:10] > _a for b in _cut) or _cut[-1]["date"][:10] != _a:
        problems.append("R560 截断失效: trim_to_asof 未剔除 asof 之后 bar 或末根错日: %r" % (_cut,))
    _bars_ok = [{"date": "2026-12-14 14:00"}, {"date": "2026-12-15 15:00"}]
    if interval_nest.trim_to_asof(_bars_ok, _a) != _bars_ok:
        problems.append("R560 误伤: 纯对齐序列被 trim_to_asof 改动")
    if interval_nest.trim_to_asof([], _a) != []:
        problems.append("R560 空序列异常: trim_to_asof([]) 应返回 []")
    # 生产产物不得含 asof 之后任何 bar（日期单调 + 末根同日已隐含，显式钉死）
    for s in SYMS:
        for p in interval_nest.PERIODS:
            bars = (syms.get(s) or {}).get(p)
            if not isinstance(bars, list):
                continue
            future = [b for b in bars if b.get("date", "")[:10] > last_date]
            if future:
                problems.append("%s.%s: 含 %d 根 asof(%s) 之后的未来 bar（盘中抢跑）"
                                % (s, p, len(future), last_date))
    print("  R557 单调性: %r | 倒挂断言 30F真背驰=%d > 双末笔转向=%d | 不可跳级(1,2)=L%d"
          % (_mags, _g[(2, 0)][2], _g[(1, 1)][2], _g[(1, 2)][0]))
    print("  R560 asof截断: 合成 %d→%s 根 | 误伤检查 OK | 产物未来 bar 检查 OK"
          % (len(_bars_mix), len(_cut) if isinstance(_cut, list) else "非list"))

    # ---- R561: 未激活态轻判据方向对齐 ----
    # 防「结构一致性符号」冒充「主路径支持度」。12-18 实证 深证成指 polarity=-1(看空)、
    #   日线末笔+1、30F/5F末笔(-1,-1) 向下=支持看空主路径，旧逻辑却因「与末笔反向」
    #   给 -2 下调看空置信度（应为 +2），与严格分支的 polarity 对齐纪律不一致。
    _sb_cases = [
        (1, (-1, -1), -1,  2),   # ★旧逻辑给 -2：主路径看空、小级别向下 → 支持主路径
        (1, (1, 1), -1, -2),
        (-1, (-1, -1), 1, -2),   # ★旧逻辑给 +2：主路径看多、小级别向下 → 转折预警
        (-1, (-1, -1), -1, 2),
        (1, (1, 1), 1, 2),
        (1, (-1, 1), -1, 0),     # 方向混合 → 不调
        (1, (-1, -1), 0, 0),     # 情景中性 → 不调
    ]
    for _dd, _dirs, _pol, _want in _sb_cases:
        _got = interval_nest.sync_bias(_dd, _dirs, _pol)[0]
        if _got != _want:
            problems.append("R561 sync_bias(%+d,%r,%+d)=%+d 期望 %+d"
                            % (_dd, _dirs, _pol, _got, _want))
    def _old_sync(dd, dirs):
        if dd in (1, -1) and all(x == dd for x in dirs):
            return 2
        if dd in (1, -1) and all(x == -dd for x in dirs):
            return -2
        return 0
    if interval_nest.sync_bias(1, (-1, -1), -1)[0] == _old_sync(1, (-1, -1)):
        problems.append("R561 回归: 极性相反场景 bias 与旧「结构一致性」符号相同")
    # 内部自洽：未激活态 bias 必须等于 sync_bias(dd, dirs, polarity)
    for s in SYMS:
        v = out.get(s) or {}
        if not v.get("available") or v.get("pivot_dir", 0) != 0:
            continue
        dd = results[s]["classify"].get("last_bi_dir", 0)
        pol = v.get("polarity", 0)
        _st30 = interval_nest._level_state(rec["syms"][s]["m30"], interval_nest.MIN_BI_M30)
        _st5 = interval_nest._level_state(rec["syms"][s]["m5"], interval_nest.MIN_BI_M5)
        _want = interval_nest.sync_bias(dd, (_st30["last_bi_dir"], _st5["last_bi_dir"]), pol)[0]
        if v.get("bias", 0) != _want:
            problems.append("%s: 未激活态 bias=%+d 与 sync_bias(dd=%+d,pol=%+d)=%+d 不符"
                            % (s, v.get("bias", 0), dd, pol, _want))
    # ---- R562: 生产输出「真」比对（修旧版「生产输出一致性 OK」虚假自证）----
    #   旧版只拿本门禁自己 chanlun.analyze() 的原始 classify 复算 out，再与同一份
    #   results 派生的 sync_bias 比对 ⇒ 纯内部自洽，从未读取 report.html，也没走
    #   report.py 的 R136 重算 classify（周/月线回写）。名字叫「生产输出一致性」
    #   却根本没碰生产输出：一旦 R136 重算改变 scenario/last_bi_dir，生产 bias 与
    #   门禁复算分歧时仍会打 OK ⇒ R546 同族「披露文案本身未经审计」的诚实性瑕疵。
    #   修法：① 按 R136 口径重算 classify 得 results_prod；② 解析 report.html 区间套
    #   面板「对推演置信度」列与「本日 bias 合计」逐指数 + 合计双比对；③ 报告 asof
    #   与 last_date 不一致或产物缺失时如实标注「跳过」，不假装通过。
    _prod_note = "report.html 缺失，跳过（仅内部自洽）"
    _prod_cmp = 0
    _rpath = os.path.join(BASE, "report.html")
    if os.path.exists(_rpath):
        _rh = open(_rpath, encoding="utf-8").read()
        _mi = _rh.find("大小级别区间套 · 日线")
        if _mi < 0:
            _prod_note = "report.html 无区间套面板，跳过（仅内部自洽）"
        else:
            _mseg = _rh[_mi:_mi + 30000]
            _mas = re.search(r"数据截至\s*(\d{4}-\d{2}-\d{2})", _mseg)
            if _mas and _mas.group(1) != last_date:
                _prod_note = ("report.html asof=%s ≠ %s，跳过（防陈旧报告误比对）"
                              % (_mas.group(1), last_date))
            else:
                _got = []
                for _row in re.findall(r"<tr>(.*?)</tr>", _mseg, re.S):
                    _tds = re.findall(r"<td[^>]*>(.*?)</td>", _row, re.S)
                    if len(_tds) < 6:
                        continue
                    _last = re.sub(r"<[^>]+>", "", _tds[-1]).strip()
                    _mb = re.search(r"([+-]?\d+)\s*(?:支持主路径|转折预警)", _last)
                    if _mb:
                        _got.append(int(_mb.group(1)))
                    elif "不调置信度" in _last:
                        _got.append(0)
                # R136 口径：周/月线 classify 重算日线 classify（与 report.py 同源）
                _rw = {s: chanlun.analyze(data[s]["week_klines"], chanlun.MIN_BI_PCT_WEEK)
                       for s in SYMS}
                _rm = {s: chanlun.analyze(data[s]["month_klines"], chanlun.MIN_BI_PCT_MONTH)
                       for s in SYMS}
                _rp = {s: dict(results[s]) for s in SYMS}
                for s in SYMS:
                    _r, _d = results[s], data[s]
                    _rp[s]["classify"] = chanlun.classify(
                        _r["bis"], _r["zhongshu"], _r["beichi"],
                        _d["klines"][-1]["close"], _rw[s]["classify"],
                        _r["segments"], _r["seg_beichi"], _rm[s]["classify"])
                _outp = interval_nest.load_and_analyze(data, _rp, last_date, path=mpath)
                _want = [_outp.get(s, {}).get("bias", 0) for s in SYMS]
                if len(_got) != len(SYMS):
                    problems.append("R562 生产比对: 面板解析到 %d 个 bias（期望 %d），解析契约可能已变"
                                    % (len(_got), len(SYMS)))
                else:
                    for s, g, w in zip(SYMS, _got, _want):
                        if g != w:
                            problems.append("R562 生产输出不一致: %s report.html=%+d 但生产口径复算=%+d"
                                            % (s, g, w))
                        else:
                            _prod_cmp += 1
                    _ms = re.search(r"本日 bias 合计\s*<b>([+-]?\d+)</b>", _mseg)
                    if _ms and int(_ms.group(1)) != sum(_want):
                        problems.append("R562 生产合计不一致: report.html=%s 但复算=%+d"
                                        % (_ms.group(1), sum(_want)))
                _prod_note = "report.html 逐指数比对 %d/%d" % (_prod_cmp, len(SYMS))
    print("  R561 轻判据方向对齐: %d 组真值表 | 旧逻辑回归检测 OK | 内部自洽 OK | 生产输出一致性(%s)"
          % (len(_sb_cases), _prod_note))

    # ---- R563: 区间套过期态的置信度纪律与披露诚实性 ----
    # 12-30 首次出现 STALE_DAYS 触发（日线背驰段距今 34 天）：生产报告把
    # 「区间套过期」与「L2 · 强确认」并列且沿用活跃蓝，desc 出现「过期（强确认）」
    # 的自相矛盾表述；旧门禁两处 continue 又让过期态绕过全部结构断言 ——
    # 故障注入实证：代码与面板同源地设 bias=+6/+12 时旧门禁 rc=0 并打「OK 全部通过」。
    _n_stale = 0
    for s in SYMS:
        v = out.get(s) or {}
        if not v.get("available") or "过期" not in (v.get("status") or ""):
            continue
        _n_stale += 1
        if v.get("bias", 0) != 0:
            problems.append("R563 %s: 区间套已过期却 bias=%+d，必须 0（不调置信度）"
                            % (s, v.get("bias", 0)))
        d = v.get("desc") or ""
        if re.search(r"（(?:强|弱)确认）", d):
            problems.append("R563 %s: 过期态 desc 仍含「（强/弱）确认」，与「已过期」矛盾" % s)
        if "不调置信度" not in d:
            problems.append("R563 %s: 过期态 desc 未披露「不调置信度」" % s)
        if "仅作历史展示" not in d:
            problems.append("R563 %s: 过期态 desc 未把历史结构与当前时效分开披露" % s)
        _mday = re.search(r"距今\s*(\d+)\s*天", v.get("status") or "")
        if _mday and int(_mday.group(1)) <= interval_nest.STALE_DAYS:
            problems.append("R563 %s: 判为过期但距今 %s 天 ≤ STALE_DAYS=%d（误判过期）"
                            % (s, _mday.group(1), interval_nest.STALE_DAYS))
    # 面板侧：过期行的「收敛状态」列不得再写「强确认」，且须写明已过期不调置信度
    if os.path.exists(_rpath) and _prod_cmp == len(SYMS):
        _rh2 = open(_rpath, encoding="utf-8").read()
        _mi2 = _rh2.find("大小级别区间套 · 日线")
        if _mi2 >= 0:
            for _row in re.findall(r"<tr>(.*?)</tr>", _rh2[_mi2:_mi2 + 30000], re.S):
                _tds = re.findall(r"<td[^>]*>(.*?)</td>", _row, re.S)
                if len(_tds) >= 6 and "区间套过期" in _tds[4]:
                    if "确认</div>" in _tds[4]:
                        problems.append("R563 面板: 过期行仍显示「强/弱确认」，与过期状态矛盾")
                    if "已过期不调置信度" not in _tds[4]:
                        problems.append("R563 面板: 过期行未写明「已过期不调置信度」")
        if "均不调置信度" not in _rh2[_mi2:_mi2 + 30000]:
            problems.append("R563 面板: 未披露本班过期/未激活统计（「激活 N/5」易被误读）")
    print("  R563 过期态纪律: 本班 %d 个过期 | bias 必须 0 | 历史结构与时效分离 | 面板文案一致"
          % _n_stale)

    _sum = sum(v.get("bias", 0) for v in out.values())
    print("  asof=%s | 5 指数 × 2 周期 | 激活=%d | bias 合计=%+d | 单点最大=±%d"
          % (rec.get("asof"), sum(1 for v in out.values() if v.get("available")),
             _sum, max((abs(v.get("bias", 0)) for v in out.values()), default=0)))

    if problems:
        print("  FAIL(%d 项):" % len(problems))
        for p in problems[:30]:
            print("    ❌ " + p)
        return False
    print("  OK: 分钟数据对齐/覆盖/OHLC/单调/bias 边界全部通过")
    return True


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
