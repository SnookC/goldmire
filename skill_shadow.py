"""
The Skill desk: TabPFN, an AI that tries to tell Wren's good dips from her bad ones. SHADOW ONLY.

It decides NOTHING. Once each trading day, after the close, it scores every stock on the fixed 300-stock list that
gave Wren's buy signal that day, and writes the scores down BEFORE anyone knows how those trades turn out
(skill_shadow.jsonl). Nothing in Goldmire reads those scores to trade.

Why shadow: in the test of Dec 15 2026 (Jul 2023 to Dec 2026, $1,000) taking its top-scored stocks first made +$808
against +$635 for Wren, and beat 99% of random orders. But it made less than Wren in the last 18 months ($269 vs $287),
so it failed the rule set beforehand. Six ideas were tried that night, so it could also be luck. New days will tell.

THE RULE (written Dec 15 2026, before the first score): one look, after JUDGE_DAYS scored trading days (about 6 months).
Her 12 slots are replayed over those days only, 300 times with stocks picked in random order, once per order with the
top score first. TabPFN is worth asking you about only if
  1. it makes more than the random orders do on average, AND
  2. it beats at least 95% of them, AND
  3. it makes more than the S&P 500 over the same days.
Otherwise: DROP IT. Even a pass changes nothing by itself: you decide.
A day Goldmire was off, or scored too late (after the next open), doesn't count and isn't filled in afterwards.

TabPFN (Prior Labs, huggingface.co/Prior-Labs/TabPFN-v2-reg) is free, and runs on this PC. It gets its own separate
Python in .skill-venv (about 1.5 GB), so it can't disturb the trading program. If anything fails, it says so and
trading carries on.
"""
import json
import os
import random
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import backtest
import lab
import slots_test as st

HERE = os.path.dirname(os.path.abspath(__file__))
VENV = os.path.join(HERE, ".skill-venv")
WORK = os.path.join(backtest.OUT_DIR, "skill")
NOTES = os.path.join(HERE, "skill_shadow.jsonl")
VERDICT = os.path.join(backtest.OUT_DIR, "skill_verdict.json")
PACKAGES = ["tabpfn==10.4.0", "scikit-learn==1.7.2"]      # this pair is tested; newer scikit-learn breaks this tabpfn
JUDGE_DAYS = 120
RANDOM_ORDERS = 300
NEED = 0.95
RETRY_HOURS = 6
_state = {"error": "", "failed_at": None}


def _ny(now=None):
    from zoneinfo import ZoneInfo
    return (now or datetime.now(timezone.utc)).astimezone(ZoneInfo("America/New_York"))


def _python():
    win = os.path.join(VENV, "Scripts", "python.exe")
    return win if os.name == "nt" else os.path.join(VENV, "bin", "python")


def notes():
    out = {}
    try:
        with open(NOTES, encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                    out[r["day"]] = r
                except (ValueError, KeyError):
                    continue
    except OSError:
        pass
    return out


def _target_day(now=None):
    """The trading day whose close can still be scored before the next open (weekends and nights), or None."""
    ny = _ny(now)
    minutes = ny.hour * 60 + ny.minute
    if ny.weekday() < 5 and 9 * 60 + 15 <= minutes < 16 * 60 + 30:
        return None                                        # the market is open, or the day's prices aren't final yet
    d = ny.date() if minutes >= 16 * 60 + 30 else ny.date() - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d.isoformat()


def due(now=None):
    if os.path.exists(VERDICT):
        return False
    if _state["failed_at"] and datetime.now(timezone.utc) - _state["failed_at"] < timedelta(hours=RETRY_HOURS):
        return False
    day = _target_day(now)
    return bool(day) and day not in notes()


def _call(cmd, minutes):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=minutes * 60, cwd=HERE,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if r.returncode != 0:
        tail = " / ".join((r.stderr or r.stdout or "").strip().splitlines()[-2:])
        raise RuntimeError(tail[:300] or f"exit code {r.returncode}")


def _install(log):
    ready = os.path.join(VENV, "ready.txt")
    want = " ".join(PACKAGES)
    try:
        with open(ready, encoding="utf-8") as f:
            if f.read().strip() == want:
                return
    except OSError:
        pass
    log("Skill desk: setting up TabPFN in its own folder (one time, about 1.5 GB, a few minutes; trading carries on)")
    _call([sys.executable, "-m", "venv", VENV], 10)
    _call([_python(), "-m", "pip", "install", "--disable-pip-version-check", "-q"] + PACKAGES, 60)
    with open(ready, "w", encoding="utf-8") as f:
        f.write(want)


def _write(path, obj):
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(obj, f)
    os.replace(path + ".tmp", path)


def run(log=print, data=None, spy=None, score=None, now=None):
    """Score the newest day's signals, if that can still be done before the next open."""
    try:
        want = _target_day(now)
        if not want:
            return None
        days = lab.BIG_YEARS * 365 + 350
        if data is None:
            data = backtest.fetch_history("stock", "1Day", log, symbols=lab.universe(), tag="300s", days=days, max_age=1)
            spy = backtest.fetch_history("stock", "1Day", log, symbols=["SPY"], tag="_mkts", days=days, max_age=1)
        day = spy["SPY"]["t"][-1][:10]
        have = notes()
        if day != want:
            if _ny(now).date().isoformat() == want and _ny(now).hour < 20:
                return None                                # maybe the day's prices are just late: look again later
            # a holiday: nothing new to score
            _add({"day": want, "holiday": True, "made": datetime.now(timezone.utc).isoformat(timespec="seconds")})
            return None
        if day in have:
            return None
        if score is None:
            _install(log)
            os.makedirs(WORK, exist_ok=True)
            p = [os.path.join(WORK, f) for f in ("prices.json", "spy.json", "sectors.json", "out.json")]
            _write(p[0], {s: {k: v for k, v in d.items() if not k.startswith("_")} for s, d in data.items()})
            _write(p[1], spy)
            with open(lab.UNIVERSE, encoding="utf-8") as f:
                _write(p[2], {s["symbol"]: s["sector"] for s in json.load(f)["stocks"]})
            if os.path.exists(p[3]):
                os.remove(p[3])
            _call([_python(), os.path.join(HERE, "skill_worker.py")] + p, 60)
            with open(p[3], encoding="utf-8") as f:
                out = json.load(f)
        else:
            out = score(day)
        if out["day"] != day or _target_day(now) != want:
            log("Skill desk: today's scores came too late to count; nothing written down")
            return None
        note = {"day": day, "made": datetime.now(timezone.utc).isoformat(timespec="seconds"), "trained_on": out["trained_on"],
                "scores": out["scores"]}
        _add(note)
        top = sorted(out["scores"], key=out["scores"].get, reverse=True)[:5]
        log(f"Skill desk (shadow, decides nothing): {len(out['scores'])} dip signal(s) on {day}"
            + (f"; TabPFN would take {', '.join(top)} first" if top else "") + f". Day {scored_days()} of {JUDGE_DAYS}.")
        _state["error"], _state["failed_at"] = "", None
        if scored_days() >= JUDGE_DAYS:
            judge(log, data, spy)
        return note
    except Exception as e:  # noqa: BLE001
        _state["error"], _state["failed_at"] = str(e)[:300], datetime.now(timezone.utc)
        log(f"Skill desk: no scores this time ({_state['error']}); trying again in {RETRY_HOURS} hours. Trading isn't affected.")
        return None


def _add(note):
    with open(NOTES, "a", encoding="utf-8") as f:
        f.write(json.dumps(note) + "\n")


def scored_days():
    return sum(1 for r in notes().values() if not r.get("holiday"))


def judge(log, data, spy):
    """The one look, after JUDGE_DAYS scored days."""
    have = {d: r for d, r in notes().items() if not r.get("holiday")}
    prep, buys_on, dates = st.prepare(data)
    first = min(have)
    span = [d for d in dates if d >= first]
    buys = {d: v for d, v in buys_on.items() if d in have}          # only days scored in time
    score = {(s, d): x for d, r in have.items() for s, x in r["scores"].items()}
    plain = [st.simulate(prep, buys, span, "smallest", None, seed)["pl"] for seed in range(RANDOM_ORDERS)]
    ranked = [st.simulate(prep, buys, span, "smallest", None, seed, score=score)["pl"] for seed in range(30)]
    px = {t[:10]: c for t, c in zip(spy["SPY"]["t"], spy["SPY"]["c"])}
    sp = st.POT * (px[span[-1]] / px[span[0]] - 1)
    mine, avg = sum(ranked) / len(ranked), sum(plain) / len(plain)
    beats = sum(mine > x for x in plain) / len(plain)
    ok = mine > avg and beats >= NEED and mine > sp
    out = {"run": datetime.now().isoformat(timespec="seconds"), "from": span[0], "to": span[-1], "days": len(have),
           "verdict": "WORTH ASKING ABOUT" if ok else "DROP IT", "tabpfn": round(mine, 2), "random_average": round(avg, 2),
           "beats_random": round(beats, 3), "spy": round(sp, 2)}
    out["why"] = (f"top scores first made ${mine:+,.2f} vs ${avg:+,.2f} in random order and ${sp:+,.2f} for the S&P 500; "
                  f"it beat {beats:.0%} of random orders (needs {NEED:.0%})")
    _write(VERDICT, out)
    log(f"Skill desk verdict: {out['verdict']}. {out['why']}. Nothing changes unless you say so.")
    return out


def status():
    """For the Reports page."""
    if os.path.exists(VERDICT):
        with open(VERDICT, encoding="utf-8") as f:
            return json.load(f)
    last = max((r for r in notes().values() if not r.get("holiday")), key=lambda r: r["day"], default=None)
    if not last and not _state["error"]:
        return {"verdict": "STARTING", "why": "TabPFN scores its first day after the next market close"}
    top = sorted(last["scores"], key=last["scores"].get, reverse=True)[:5] if last else []
    why = f"{scored_days()} of {JUDGE_DAYS} trading days written down; it decides nothing."
    if last:
        why += f" On {last['day']}: " + (f"{len(last['scores'])} dip signals, it would take {', '.join(top)} first." if top else "no dip signals.")
    if _state["error"]:
        why += f" Last try failed: {_state['error'][:120]}"
    return {"verdict": "WATCHING", "why": why, "days": scored_days(), "need": JUDGE_DAYS}


if __name__ == "__main__":
    run()
