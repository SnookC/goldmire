"""
The part of the Skill desk that runs TabPFN. It runs on its own, in a separate Python (.skill-venv), so nothing it
installs or does can touch the trading program. It reads prices from a file, writes scores to a file, and exits.

    python skill_worker.py prices.json spy.json sectors.json out.json

It looks at every buy signal of Wren's strategy (close below the lower Bollinger band, above the 200-day average)
on the 300 stocks over the last years, learns from the ones whose trade has already finished, and scores the
stocks that gave a signal on the newest day. Higher = it expects a better trade. The same inputs as the test of
Dec 15 2026 (strategies/EXPERIMENTS.txt).
"""
import json
import os
import sys

COST = 0.0005
HOLD_BACK = 230


def signals(data, spy, sectors):
    """Every signal: (day, symbol, finished trade's result or None, day it finished, inputs)."""
    import numpy as np
    kinds = sorted(set(sectors.values()))
    sc = np.array(spy["c"], float)
    sidx = {t[:10]: i for i, t in enumerate(spy["t"])}
    slr = np.diff(np.log(sc), prepend=np.log(sc[0]))
    found, per_day = [], {}
    for sym in sorted(data):
        d = data[sym]
        c, o, h, l, v = (np.array(d[k], float) for k in ("c", "o", "h", "l", "v"))
        n = len(c)
        if n < HOLD_BACK:
            continue
        s1, s2, s200 = np.cumsum(np.insert(c, 0, 0)), np.cumsum(np.insert(c * c, 0, 0)), None
        mid, sd, long = np.full(n, np.nan), np.full(n, np.nan), np.full(n, np.nan)
        i20, i200 = np.arange(19, n), np.arange(199, n)
        mid[i20] = (s1[i20 + 1] - s1[i20 - 19]) / 20
        sd[i20] = np.sqrt(np.maximum((s2[i20 + 1] - s2[i20 - 19]) / 20 - mid[i20] ** 2, 0))
        long[i200] = (s1[i200 + 1] - s1[i200 - 199]) / 200
        sell = c > mid
        lr = np.diff(np.log(c))
        for i in range(200, n):
            if not (c[i] < mid[i] - 2 * sd[i] and c[i] > long[i]):
                continue
            day = d["t"][i][:10]
            k = sidx.get(day)
            if k is None or k < 20:
                continue
            j = i + 1
            while j < n and not sell[j]:
                j += 1
            done = j + 1 < n
            ret = o[j + 1] * (1 - COST) / (o[i + 1] * (1 + COST)) - 1 if done else None
            r = lr[:i]
            up, dn = np.clip(r[-14:], 0, None).mean(), -np.clip(r[-14:], None, 0).mean()
            x = [(c[i] - mid[i]) / (sd[i] + 1e-12), c[i] / long[i] - 1, up / (up + dn + 1e-9), c[i] / c[i - 1] - 1, c[i] / c[i - 5] - 1,
                 c[i] / c[i - 20] - 1, c[i] / c[i - 60] - 1, c[i] / c[i - 199] - 1, r[-20:].std(), r[-5:].std() / (r[-60:].std() + 1e-9),
                 v[i] / (v[i - 20:i].mean() + 1), o[i] / c[i - 1] - 1, (c[i] - l[i]) / (h[i] - l[i] + 1e-9), c[i] / c[i - 199:i + 1].max() - 1,
                 sc[k] / sc[max(0, k - 199):k + 1].mean() - 1, sc[k] / sc[k - 5] - 1, sc[k] / sc[k - 20] - 1, slr[k - 19:k + 1].std(), 0.0,
                 float(kinds.index(sectors[sym])) if sym in sectors else -1.0]
            found.append([day, sym, ret, d["t"][j + 1][:10] if done else None, x])
            per_day[day] = per_day.get(day, 0) + 1
    for f in found:
        f[4][18] = float(per_day[f[0]])
    return found


def main(prices, spy, sectors, out):
    os.environ["TABPFN_ALLOW_CPU_LARGE_DATASET"] = "1"
    os.environ["TABPFN_DISABLE_TELEMETRY"] = "1"
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    import numpy as np
    with open(prices, encoding="utf-8") as f:
        data = json.load(f)
    with open(spy, encoding="utf-8") as f:
        market = json.load(f)["SPY"]
    with open(sectors, encoding="utf-8") as f:
        secs = json.load(f)
    day = market["t"][-1][:10]
    sig = signals(data, market, secs)
    train = [s for s in sig if s[2] is not None and s[3] <= day]
    today = [s for s in sig if s[0] == day]
    scores = {}
    if today:
        from tabpfn import TabPFNRegressor
        from tabpfn.constants import ModelVersion
        model = TabPFNRegressor.create_default_for_version(ModelVersion.V2, device="cpu", n_estimators=4, random_state=0)
        model.fit(np.array([s[4] for s in train]), np.clip(np.array([s[2] for s in train]), -0.2, 0.2))
        scores = {s[1]: round(float(p), 6) for s, p in zip(today, model.predict(np.array([s[4] for s in today])))}
    with open(out + ".tmp", "w", encoding="utf-8") as f:
        json.dump({"day": day, "trained_on": len(train), "scores": scores}, f)
    os.replace(out + ".tmp", out)


if __name__ == "__main__":
    main(*sys.argv[1:5])
