"""
Five ideas for Wren, tested before any of them goes live.   (written Dec 16 2026, before running)

    python wren_ideas_test.py

The same replay as the hold test: her 12 slots, $1,000, the 300 largest US companies, about 5 years of daily
prices with splits and dividends counted, her rule (buy a close below the lower Bollinger band while above the
200-day average; sell a close above the 20-day average), the swap rule on (2 a day), decisions at the close,
orders filled at the next open, 0.05% cost each way.

  * now                          what she does today
  * +3% take-profit              the owner's idea: a standing order to sell at 3% above what she paid. It fills
                                 the first day the price touches it (at the open if the price jumps past it).
                                 Her normal sell still applies if that comes first.
  * sell green at the close      the owner's idea: at every day's close, sell every holding that is above what
                                 she paid, filled at that close. Red ones are held as now.
  * defensive in storms          while the S&P 500 (SPY) closes below its 200-day average, she only buys
                                 consumer staples, utilities and healthcare stocks
  * smaller bets on jumpy stocks each buy's size depends on how jumpy the stock was over the last 20 days
                                 compared with the typical stock that day: down to half size for the jumpiest,
                                 up to 1.5x for the calmest, never more than the cash she has left
  * deepest dip first            when more stocks signal than she has room for, she takes the ones furthest
                                 below their lower band first (now: whatever order they come in)
  For information only (they can't win): +2% and +5% take-profit.

Claude's predictions, written before running: +3% loses (it only trims winners and does nothing about
losers); selling green at the close loses badly, with a much higher win rate and her slots filling up with
losers; defensive-in-storms loses (it cuts her out of the rebounds she is built for); smaller bets and deepest
dip have a chance, smaller bets mostly on the worst drop rather than on money made.

Every version is run with the same 30 random orders for days when several stocks signal at once.
THE RULE (set before running): a version replaces "now" only if, averaged over the 30 orders, it
  1. makes at least 5% more money than "now" over the whole test (and more in dollars), AND
  2. makes more in the exam (the most recent 30% of the time), AND
  3. beats "now" in at least 75% of the 30 orders, AND
  4. beats "now" in at least 3 of 5 equal slices of the test, so one lucky stretch can't carry it.
This is stricter than the slots test (75%, not 60%, and rule 4) because five ideas are tried at once, so one
could win by luck. If more than one qualifies, the one that makes the most is proposed to the owner.
Nothing changes by itself. Not modelled (the same for every version): news exits, Pip's limits, the
crypto-fund block.
"""
import json
import math
import os
import random
from datetime import datetime

import backtest
import lab
import slots_test as st

OUT_JSON = os.path.join(backtest.OUT_DIR, "wren_ideas_test.json")
OUT_TXT = os.path.join(backtest.OUT_DIR, "wren_ideas_test.txt")
SEEDS = st.SEEDS
MARGIN = 0.05
WIN_SHARE = 0.75
SLICES = 5
NEED_SLICES = 3
FIRST = 200                       # she needs 200 days of history before her first trade

# Defensive sectors (consumer staples, utilities, healthcare), by the usual S&P sector list, picked from the
# 300 by hand before running. Nasdaq's own labels put WMT, COST and PG under "discretionary" and
# pipelines under "utilities", so they aren't used here.
DEFENSIVE = set("""
WMT COST PG KO PEP PM MDLZ CL KMB KDP KR ADM HSY SYY EL TGT
NEE SO DUK CEG AEP D SRE ETR XEL VST EXC ED WEC PEG PCG
LLY JNJ ABBV UNH MRK AMGN GILD ABT PFE ISRG VRTX BMY MDT SYK MCK HCA ELV REGN CI MRNA BSX COR NTRA CAH BDX EW
HUM IQV IDXX ILMN RVMD BIIB RPRX RMD CNC ZTS GEHC TMO DHR A WAT CVS VEEV
""".split())

VARIANTS = [  # (name, options, counts for the decision?, prediction written before running)
    ("now", {}, True, ""),
    ("+3% take-profit", {"tp": 0.03}, True, "loses: it only trims winners"),
    ("sell green at the close", {"green_close": True}, True, "loses badly: higher win rate, slots fill with losers"),
    ("defensive in storms", {"storm": True}, True, "loses: cuts her out of rebounds"),
    ("smaller bets on jumpy stocks", {"size": True}, True, "has a chance, mostly on worst drop"),
    ("deepest dip first", {"deepest": True}, True, "has a chance"),
    ("+2% take-profit", {"tp": 0.02}, False, ""),
    ("+5% take-profit", {"tp": 0.05}, False, ""),
]


def due():
    return not os.path.exists(OUT_JSON)


def prepare(data):
    """slots_test's signals, plus each day's high, 20-day jumpiness and how deep each buy dipped."""
    prep, buys_on, dates = st.prepare(data)
    by_day = {}
    for sym, p in prep.items():
        c, n = p["c"], len(p["c"])
        p["h"] = data[sym]["h"]
        vol, depth = [None] * n, {}
        r = [0.0] + [c[i] / c[i - 1] - 1 if c[i - 1] else 0.0 for i in range(1, n)]
        s1 = s2 = 0.0
        for i in range(1, n):
            s1 += r[i]
            s2 += r[i] * r[i]
            if i > 20:
                s1 -= r[i - 20]
                s2 -= r[i - 20] * r[i - 20]
            if i >= 20:
                m = s1 / 20
                vol[i] = math.sqrt(max(s2 / 20 - m * m, 0.0))
            if p["buy"][i]:
                w = c[i - 19:i + 1]
                m = sum(w) / 20
                low = m - 2 * math.sqrt(max(sum(x * x for x in w) / 20 - m * m, 0.0))
                depth[i] = (low - c[i]) / low if low > 0 else 0.0
        p["vol"], p["depth"] = vol, depth
        for d, i in p["idx"].items():
            if vol[i]:
                by_day.setdefault(d, []).append(vol[i])
    typical = {}
    for d, v in by_day.items():
        v.sort()
        typical[d] = v[len(v) // 2]
    return prep, buys_on, dates, typical


def storm_days(spy, dates):
    """{date: True while SPY closed below its 200-day average that day}"""
    s = spy.get("SPY") or {}
    c, t = s.get("c") or [], [x[:10] for x in s.get("t") or []]
    below, run = {}, 0.0
    for i, x in enumerate(c):
        run += x
        if i >= 200:
            run -= c[i - 200]
        if i >= 199:
            below[t[i]] = x < run / 200
    out, last = {}, False
    for d in dates:
        last = below.get(d, last)
        out[d] = last
    return out


def simulate(prep, buys_on, dates, seed=0, tp=None, green_close=False, storm=None, size=None, deepest=False,
             cost=None, per_day=st.SWAPS_PER_DAY):
    """One run of her 12 slots with the swap rule on. With no options this is exactly slots_test's 'your swap'."""
    cost = backtest.COST["stock"] if cost is None else cost
    rng = random.Random(seed)
    base = st.POT / st.SLOTS
    held, trades, curve, red = {}, [], [], []
    realized, missed, swaps = [0.0], 0, 0

    def close_out(sym, price, i_exit, why):
        pos = held.pop(sym)
        pl = (price * (1 - cost) / pos["px"] - 1) * pos["stake"]
        realized[0] += pl
        trades.append({"pl": pl, "days": i_exit - pos["i"], "why": why, "stake": pos["stake"]})

    for k, d in enumerate(dates):
        # during the day: standing take-profit orders
        if tp:
            for sym in list(held):
                pos, p = held[sym], prep[sym]
                i = p["idx"].get(d)
                if i is None or i < pos["i"]:
                    continue
                target = pos["raw"] * (1 + tp)
                if p["o"][i] >= target:
                    close_out(sym, p["o"][i], i, "take-profit")       # jumped past it overnight: sold at the open
                elif p["h"][i] >= target:
                    close_out(sym, target, i, "take-profit")
        # value at today's close
        open_pl, n_red = 0.0, 0
        for sym, pos in held.items():
            i = prep[sym]["idx"].get(d)
            if i is not None and i >= pos["i"]:
                pos["last"] = prep[sym]["c"][i]
            open_pl += (pos["last"] * (1 - cost) / pos["px"] - 1) * pos["stake"]
            n_red += pos["last"] < pos["raw"]
        curve.append(realized[0] + open_pl)
        red.append(n_red)
        if k == len(dates) - 1:
            break
        # decisions at the close
        sells = {}
        for sym, pos in held.items():
            p = prep[sym]
            i = p["idx"].get(d)
            if i is None or i + 1 >= len(p["o"]):
                continue
            if green_close and p["c"][i] > pos["raw"]:
                sells[sym] = "green at close"
            elif p["sell"][i]:
                sells[sym] = "signal"
        cands = [s for s in buys_on.get(d, []) if s not in held]
        if storm is not None and storm.get(d):
            cands = [s for s in cands if s in DEFENSIVE]
        rng.shuffle(cands)
        if deepest:
            cands.sort(key=lambda s: -prep[s]["depth"].get(prep[s]["idx"][d], 0.0))
        free = st.SLOTS - (len(held) - len(sells))
        take, rest = cands[:max(free, 0)], cands[max(free, 0):]
        if rest:
            green = []
            for sym, pos in held.items():
                i = prep[sym]["idx"].get(d)
                if sym in sells or i is None or i + 1 >= len(prep[sym]["o"]):
                    continue
                price = prep[sym]["c"][i]
                if price > pos["raw"]:
                    green.append((price / pos["raw"] - 1, sym))    # smallest gain first, never one at a loss
            green.sort()
            n_sw = min(len(green), per_day, len(rest))
            for (_, out), new in zip(green[:n_sw], rest[:n_sw]):
                sells[out] = "swap"
                take.append(new)
                swaps += 1
            missed += len(rest) - n_sw
        for sym, why in sells.items():
            p = prep[sym]
            i = p["idx"][d]
            if why == "green at close":
                close_out(sym, p["c"][i], i, why)
            else:
                close_out(sym, p["o"][i + 1], i + 1, why)
        cash = st.POT - sum(pos["stake"] for pos in held.values())
        for sym in take:
            p = prep[sym]
            i = p["idx"][d]
            if i + 1 >= len(p["o"]):
                continue
            stake = base
            if size is not None:
                v, m = p["vol"][i], size.get(d)
                if v and m:
                    stake = base * min(1.5, max(0.5, m / v))
            stake = min(stake, cash)
            if stake < 0.25 * base:
                missed += 1
                continue
            cash -= stake
            raw = p["o"][i + 1]
            held[sym] = {"i": i + 1, "raw": raw, "px": raw * (1 + cost), "last": raw, "stake": stake}
    return curve, trades, red, missed, swaps


def _drop(curve):
    """Worst fall from a high point, as a share of the money at that high."""
    peak, worst = st.POT, 0.0
    for v in curve:
        total = st.POT + v
        peak = max(peak, total)
        worst = max(worst, 1 - total / peak)
    return worst


def summarize(curve, trades, red, missed, swaps, first, cut, bounds):
    wins = [t for t in trades if t["pl"] > 0]
    loss = [t for t in trades if t["pl"] <= 0]
    pct = lambda ts: sum(t["pl"] / t["stake"] for t in ts) / len(ts) if ts else 0.0
    return {"pl": curve[-1], "exam_pl": curve[-1] - curve[cut], "worst_drop": _drop(curve[first:]),
            "slices": [curve[b] - curve[a] for a, b in zip(bounds, bounds[1:])],
            "trades": len(trades), "win_rate": len(wins) / len(trades) if trades else 0.0,
            "avg_win": pct(wins), "avg_loss": pct(loss),
            "avg_days": sum(t["days"] for t in trades) / len(trades) if trades else 0.0,
            "red_slots": sum(red[first:]) / max(len(red) - first, 1), "missed": missed, "swaps": swaps,
            "take_profit_sales": sum(t["why"] == "take-profit" for t in trades),
            "green_close_sales": sum(t["why"] == "green at close" for t in trades)}


def decide(res):
    base = res["now"]
    ok = []
    for name, _, counts, _ in VARIANTS[1:]:
        r = res[name]
        r["beats_now_share"] = round(sum(a > b for a, b in zip(r["runs_pl"], base["runs_pl"])) / len(base["runs_pl"]), 2)
        r["slices_won"] = sum(a > b for a, b in zip(r["slices"], base["slices"]))
        r["checks"] = {"5% more money": r["pl"] > base["pl"] and r["pl"] >= base["pl"] + abs(base["pl"]) * MARGIN,
                       "more in the exam": r["exam_pl"] > base["exam_pl"],
                       f"wins {WIN_SHARE:.0%} of orders": r["beats_now_share"] >= WIN_SHARE,
                       f"wins {NEED_SLICES} of {SLICES} slices": r["slices_won"] >= NEED_SLICES}
        r["qualified"] = counts and all(r["checks"].values())
        if r["qualified"]:
            ok.append(name)
    best = max(ok, key=lambda n: res[n]["pl"]) if ok else None
    return best, ok


def run(log=print, data=None, spy=None, seeds=SEEDS):
    days = lab.BIG_YEARS * 365 + 350
    if data is None:
        log(f"Wren ideas test: downloading 300 stocks x {lab.BIG_YEARS} years")
        data = backtest.fetch_history("stock", "1Day", log, symbols=lab.universe(), tag="300", days=days, adjust="all")
    if spy is None:
        spy = backtest.fetch_history("stock", "1Day", log, symbols=["SPY"], tag="_mkt", days=days, adjust="all")
    prep, buys_on, dates, typical = prepare(data)
    storm = storm_days(spy, dates)
    first = FIRST
    cut = first + int((len(dates) - first) * (1 - backtest.EXAM_SHARE))
    bounds = [first + round(j * (len(dates) - 1 - first) / SLICES) for j in range(SLICES + 1)]
    stormy = sum(storm[d] for d in dates[first:]) / max(len(dates) - first, 1)
    log(f"Wren ideas test: {len(prep)} stocks, {dates[first]} to {dates[-1]} (exam from {dates[cut]}), "
        f"stormy {stormy:.0%} of days; {len(VARIANTS)} versions x {seeds} orders")
    res = {}
    for name, opt, counts, guess in VARIANTS:
        kw = {"tp": opt.get("tp"), "green_close": opt.get("green_close", False), "deepest": opt.get("deepest", False),
              "storm": storm if opt.get("storm") else None, "size": typical if opt.get("size") else None}
        runs = [summarize(*simulate(prep, buys_on, dates, seed, **kw), first, cut, bounds) for seed in range(seeds)]
        avg = {k: sum(r[k] for r in runs) / len(runs) for k in runs[0] if k != "slices"}
        avg["slices"] = [sum(r["slices"][j] for r in runs) / len(runs) for j in range(SLICES)]
        avg = {k: [round(x, 2) for x in v] if isinstance(v, list) else round(v, 4) for k, v in avg.items()}
        avg["runs_pl"] = [round(r["pl"], 2) for r in runs]
        avg["counts"], avg["predicted"] = counts, guess
        res[name] = avg
        log(f"    {name}: ${avg['pl']:+,.2f} (exam ${avg['exam_pl']:+,.2f}), {avg['trades']:.0f} trades, {avg['win_rate']:.0%} won "
            f"(wins {avg['avg_win']:+.1%}, losses {avg['avg_loss']:+.1%}), worst drop {avg['worst_drop']:.0%}, "
            f"{avg['red_slots']:.1f} of 12 slots red on an average day")
    best, ok = decide(res)
    base = res["now"]
    verdict = f"TRY: {best.upper()}" if best else "KEEP WHAT WREN DOES NOW"
    why = (f"{best} made ${res[best]['pl']:+,.2f} vs ${base['pl']:+,.2f} now (exam ${res[best]['exam_pl']:+,.2f} vs "
           f"${base['exam_pl']:+,.2f}), better in {res[best]['beats_now_share']:.0%} of the orders and "
           f"{res[best]['slices_won']} of {SLICES} slices" if best else
           f"no idea beat 'now' (${base['pl']:+,.2f}, exam ${base['exam_pl']:+,.2f}) on all four checks")
    out = {"run": datetime.now().isoformat(timespec="seconds"), "from": dates[first], "to": dates[-1], "exam_from": dates[cut],
           "slice_dates": [dates[b] for b in bounds], "stocks": len(prep), "seeds": seeds, "stormy_share": round(stormy, 3),
           "results": res, "verdict": verdict, "why": why, "qualified": ok}

    def line(n, r):
        mark = "" if n == "now" else ("  <- passes" if r.get("qualified") else "  (info only)" if not r["counts"] else "")
        extra = "" if n == "now" else f"  beats now {r['beats_now_share']:.0%} of orders, {r['slices_won']}/{SLICES} slices"
        return (f"  {n:<30} ${r['pl']:>+9,.2f}  exam ${r['exam_pl']:>+8,.2f}  {r['trades']:>5.0f} trades  {r['win_rate']:>4.0%} won  "
                f"drop {r['worst_drop']:>4.0%}  red slots {r['red_slots']:>4.1f}{extra}{mark}")
    text = "\n".join([f"Five ideas for Wren: $1,000 from {dates[first]} to {dates[-1]}, splits and dividends counted, "
                      f"the swap rule on, {seeds} orders each", ""] + [line(n, res[n]) for n, *_ in VARIANTS] +
                     ["", f"  VERDICT: {verdict}", f"  {why}"])
    os.makedirs(backtest.OUT_DIR, exist_ok=True)
    with open(OUT_JSON, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=1)
    with open(OUT_TXT, "w", encoding="utf-8") as f:
        f.write(text + "\n")
    log(text)
    return out


if __name__ == "__main__":
    run()
