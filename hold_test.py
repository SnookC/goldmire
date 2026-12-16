"""
Is Wren worth it? Her strategy against simply holding the S&P 500.   (written Dec 15 2026, before running)

    python hold_test.py

Every earlier test asked "does she make money?" or "is she better than random?". None asked the question
that matters most: would the same $1,000 have done better left alone in an S&P 500 fund?

It also uses corrected prices. Until now Goldmire asked Alpaca for prices without a correction for stock
splits, so a 10-for-1 split looked like a 90% crash. Here splits AND dividends are counted, for everyone.

Same $1,000, same days, about 5 years:
  * WREN       her 12 slots as she trades today (slots_test.py, swaps on, 2 a day), 0.05% cost each way,
               30 runs with 30 different orders for days when several stocks signal at once, averaged
  * S&P 500    bought on the first day and left alone (SPY)
  * ALL 300    the same 300 companies she picks from, bought equally on the first day and left alone
  * LUCK       200 make-believe traders with her slots who buy on the same days she gets signals, but pick
               random stocks, and hold each for as long as one of her own trades lasted

THE RULE (set before running):
  KEEP HER     only if she beats the S&P 500 over the whole test AND in the exam (the last 30% of the time)
               AND beats at least 95% of the LUCK traders.
  STOP HER     if she does worse than the S&P 500 over the whole test.
  UNPROVEN     anything else.
The test leans her way: the 300 are TODAY'S biggest companies, picked knowing they did well, and she gets
to choose from them. So failing here is strong evidence against her; passing would not be proof.
Nothing here places trades or changes any setting.
"""
import json
import os
import random
from datetime import datetime

import backtest
import lab
import slots_test as st

OUT_JSON = os.path.join(backtest.OUT_DIR, "hold_test.json")
OUT_TXT = os.path.join(backtest.OUT_DIR, "hold_test.txt")
LUCK = 200
NEED_LUCK = 0.95


def due():
    return not os.path.exists(OUT_JSON)


def _drop(curve):
    """Worst fall from a high point, as a share of the money at that high."""
    peak, worst = st.POT, 0.0
    for v in curve:
        total = st.POT + v
        peak = max(peak, total)
        worst = max(worst, 1 - total / peak)
    return worst


def _summary(curve, first, cut):
    return {"pl": round(curve[-1], 2), "exam_pl": round(curve[-1] - curve[cut], 2), "worst_drop": round(_drop(curve[first:]), 4)}


def _hold(series, dates, first, cost):
    """$1,000 split equally over `series` at the first day's close and left alone. Returns the day-by-day gain."""
    live = {}
    for sym, s in series.items():
        px = {t[:10]: c for t, c in zip(s["t"], s["c"])}
        if dates[first] in px:
            live[sym] = px
    stake = st.POT / len(live)
    buy = {s: px[dates[first]] * (1 + cost) for s, px in live.items()}
    last, out = dict(buy), []
    for k, d in enumerate(dates):
        if k < first:
            out.append(0.0)
            continue
        for s, px in live.items():
            last[s] = px.get(d, last[s])
        out.append(sum(last[s] / buy[s] - 1 for s in live) * stake)
    return out, len(live)


def _lucky(prep, buys_on, dates, holds, seed):
    """One make-believe trader: her signal days and slots, random stocks, her holding times."""
    cost, rng = backtest.COST["stock"], random.Random(10_000 + seed)
    stake, held, realized, curve, syms = st.POT / st.SLOTS, {}, 0.0, [], sorted(prep)
    for k, d in enumerate(dates):
        open_pl = 0.0
        for s, p in held.items():
            i = prep[s]["idx"].get(d)
            if i is not None:
                p["last"] = prep[s]["c"][i]
            open_pl += (p["last"] * (1 - cost) / p["px"] - 1) * stake
        curve.append(realized + open_pl)
        if k == len(dates) - 1:
            break
        for s in [s for s, p in held.items() if k >= p["until"]]:
            i = prep[s]["idx"].get(d)
            if i is None or i + 1 >= len(prep[s]["o"]):
                continue
            realized += (prep[s]["o"][i + 1] * (1 - cost) / held.pop(s)["px"] - 1) * stake
        for _ in range(min(len(buys_on.get(d, [])), st.SLOTS - len(held))):
            s = rng.choice(syms)
            i = prep[s]["idx"].get(d)
            if s in held or i is None or i < 200 or i + 1 >= len(prep[s]["o"]):
                continue
            raw = prep[s]["o"][i + 1]
            held[s] = {"px": raw * (1 + cost), "last": raw, "until": k + max(1, rng.choice(holds))}
    return curve


def decide(wren, spy, beats_luck):
    if wren["pl"] < spy["pl"]:
        return "STOP HER"
    if wren["exam_pl"] > spy["exam_pl"] and beats_luck >= NEED_LUCK:
        return "KEEP HER"
    return "UNPROVEN"


def run(log=print, data=None, spy=None, seeds=st.SEEDS, luck=LUCK):
    days = lab.BIG_YEARS * 365 + 350
    if data is None:
        data = backtest.fetch_history("stock", "1Day", log, symbols=lab.universe(), tag="300", days=days, adjust="all")
    if spy is None:
        spy = backtest.fetch_history("stock", "1Day", log, symbols=["SPY"], tag="_mkt", days=days, adjust="all")
    prep, buys_on, dates = st.prepare(data)
    first = 200                                       # she needs 200 days of history before her first trade
    cut = first + int((len(dates) - first) * (1 - backtest.EXAM_SHARE))
    log(f"Hold test: {len(prep)} stocks, {dates[first]} to {dates[-1]}; exam starts {dates[cut]}")
    runs, curves, trades, held = [], [], [], []
    for seed in range(seeds):
        det = {}
        st.simulate(prep, buys_on, dates, "smallest", None, seed, detail=det)
        curves.append(det["curve"])
        trades.append(det["trades"])
        held += det["held_days"][first:]
        runs.append(_summary(det["curve"], first, cut))
    wren = {k: round(sum(r[k] for r in runs) / len(runs), 4) for k in runs[0]}
    flat = [t for ts in trades for t in ts]
    wren.update(trades=round(len(flat) / seeds), win_rate=round(sum(t["pl"] > 0 for t in flat) / max(len(flat), 1), 3),
                avg_trade=round(sum(t["pl"] for t in flat) / max(len(flat), 1) / (st.POT / st.SLOTS), 4),
                invested=round(sum(held) / len(held) / st.SLOTS, 3))
    cost = backtest.COST["stock"]
    spy_curve, _ = _hold(spy, dates, first, cost)
    all_curve, n_all = _hold(data, dates, first, cost)
    sp, al = _summary(spy_curve, first, cut), _summary(all_curve, first, cut)
    wren["orders_beating_spy"] = round(sum(r["pl"] > sp["pl"] for r in runs) / len(runs), 2)
    holds = [t["days"] for t in flat] or [10]
    lucky = [_lucky(prep, buys_on, dates, holds, s)[-1] for s in range(luck)]
    beats = round(sum(wren["pl"] > x for x in lucky) / len(lucky), 3)
    verdict = decide(wren, sp, beats)
    out = {"run": datetime.now().isoformat(timespec="seconds"), "from": dates[first], "to": dates[-1], "exam_from": dates[cut],
           "stocks": len(prep), "wren": wren, "spy": sp, "all_300": dict(al, stocks=n_all),
           "luck": {"traders": luck, "average": round(sum(lucky) / len(lucky), 2), "wren_beats": beats}, "verdict": verdict}
    def line(n, r):
        return f"  {n:<22} ${r['pl']:>+10,.2f} {r['pl'] / st.POT:>+7.0%}   exam ${r['exam_pl']:>+9,.2f}   worst drop {r['worst_drop']:.0%}"
    text = "\n".join([
        f"Is Wren worth it? $1,000 from {dates[first]} to {dates[-1]}, splits and dividends counted", "",
        line("Wren (12 slots)", wren), line("S&P 500, left alone", sp), line(f"All {n_all}, left alone", al),
        f"  {'Luck (average)':<22} ${out['luck']['average']:>+10,.2f}", "",
        f"  Wren beats {beats:.0%} of {luck} random traders (needs {NEED_LUCK:.0%}); beats the S&P in {wren['orders_beating_spy']:.0%} of her {seeds} runs.",
        f"  {wren['trades']} trades, {wren['win_rate']:.0%} won, {wren['avg_trade']:+.1%} each, {wren['invested']:.0%} of her money working on an average day.", "",
        f"  VERDICT: {verdict}"])
    os.makedirs(backtest.OUT_DIR, exist_ok=True)
    with open(OUT_JSON, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=1)
    with open(OUT_TXT, "w", encoding="utf-8") as f:
        f.write(text + "\n")
    log(text)
    return out


if __name__ == "__main__":
    run()
