"""
Goldmire trading bots  --  PAPER TRADING ONLY (fake money)

Your bots live in bots.json (add more with add_bot.bat). Each bot:
  * has a watchlist of stocks or coins, kept fresh by the stock researcher or the
    crypto researcher (research.py) unless you set "research": false
    (penny bots find their own),
  * can hold several of them at once (max_positions),
  * splits its pot into equal slots, one slot per position,
  * reinvests profits; pot limits, savings and promotions live in bank.py.

Every few minutes each bot checks what it holds (sell?) and then its
watchlist (buy?). Everything is written to bot_log.txt.

These are learning bots, not money-makers.
"""

import os
import sys
import json
import re
import time
import logging
import threading
import webbrowser
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv

import game
import bank
import research
import guards
import updater
import news
import exits
import report
import risk
import execution
import validator
import watchdog
import calendar_desk
import scorecard
import finbert
import news_replay
import news_exit_test
import lab
import volume_bars_test
import stop_test
import slots_test
import hold_test
import wren_ideas_test
import skill_shadow

# ---------------------------------------------------------------------------
# SETTINGS  (bots themselves are in bots.json)
# ---------------------------------------------------------------------------
BAR_MINUTES = 15              # size of each price bar
CHECK_EVERY_SECONDS = 300     # how often the bots wake up (5 minutes)

# Penny bots: what counts as a penny stock worth trading
PENNY_MIN_PRICE = 1.00        # skip stocks under $1 (delisting risk, wild spreads)
PENNY_MAX_PRICE = 5.00        # "penny stock" = under $5
PENNY_MIN_VOLUME = 1_000_000  # shares traded today, so it is easy to get in and out
PENNY_SCAN_SIZE = 15          # how many candidates to check each round
# ---------------------------------------------------------------------------

WORLD_PORT = 8777             # the world opens at http://localhost:8777/world.html

HERE = os.path.dirname(os.path.abspath(__file__))
BOTS_FILE = os.path.join(HERE, "bots.json")
LOG_FILE = os.path.join(HERE, "bot_log.txt")
STATE_FILE = os.path.join(HERE, "bot_state.json")     # pots, savings, levels, what each bot holds
WORLD_DIR = os.path.join(HERE, "world")               # only this folder is shown in the browser
STATUS_FILE = os.path.join(WORLD_DIR, "status.json")

STRATEGY_NAMES = {"ma_cross": "trend follower", "rsi": "dip buyer", "breakout": "breakout hunter"}
KINDS = ("stock", "crypto", "penny")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[logging.FileHandler(LOG_FILE, encoding="utf-8"),
              logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("bot")

STOP = threading.Event()        # set by the tray icon's "Stop Goldmire"
RESTART = threading.Event()     # set after an update is installed: start Goldmire again
BOTS_LIVE = []                  # the running heroes (same dicts the main loop uses)
RECONCILED = []                 # Ysolde has done her start-up check
DESK = []                       # the Calendar Desk (earnings + economic calendar)
LAST_OPEN = [False]             # was the market open last round (a close triggers her daily check)
BENCH_LOCK = threading.Lock()
BENCH_EVENTS = []               # (hero, benched) from the town's bench buttons, for the chronicle
TRADING_LIVE = []               # the Alpaca trading client, so the town's suggestion box can check symbols
SUGGEST_EVENTS = []             # (hero, symbol, added) from the town's suggestion box
UPDATE_EVERY_HOURS = 6
LOCK_PORT = 8779                # held while Goldmire runs, so only one copy can trade at a time
PID_FILE = os.path.join(HERE, "goldmire.pid")
_lock = None


def single_instance():
    """True if this is the only Goldmire running. Two copies would place every trade twice."""
    global _lock
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", LOCK_PORT))
    except OSError:
        s.close()
        return False
    _lock = s
    try:
        with open(PID_FILE, "w") as f:
            f.write(str(os.getpid()))
    except OSError:
        pass
    return True


def release_instance():
    global _lock
    if _lock:
        _lock.close()
        _lock = None
        try:
            os.remove(PID_FILE)
        except OSError:
            pass


def norm(symbol):
    """Alpaca shows crypto positions as BTCUSD; orders use BTC/USD. Compare without the slash."""
    return symbol.replace("/", "").upper()


# ---------------------------------------------------------------------------
# BOTS FILE
# ---------------------------------------------------------------------------
DEFAULT_BOTS = [
    {"name": "Stock-1", "hero": "Gareth the Steadfast", "class": "Knight", "kind": "stock", "strategy": "ma_cross",
     "dollars": 100, "max_positions": 3, "watchlist": ["SPY", "AAPL", "MSFT", "JPM"]},
    {"name": "Stock-2", "hero": "Wren of the Thicket", "class": "Ranger", "kind": "stock", "strategy": "rsi",
     "dollars": 100, "max_positions": 3, "watchlist": ["QQQ", "NVDA", "AMD", "AMZN"]},
    {"name": "Penny", "hero": "Pip Quickfingers", "class": "Rogue", "kind": "penny", "strategy": "breakout",
     "dollars": 100, "max_positions": 3, "watchlist": [], "stop_loss": 0.08, "take_profit": 0.15},
    {"name": "Crypto-1", "hero": "Old Bram", "class": "Alchemist", "kind": "crypto", "strategy": "ma_cross",
     "dollars": 100, "max_positions": 2, "watchlist": ["BTC/USD", "SOL/USD", "LTC/USD"]},
    {"name": "Crypto-2", "hero": "Ysolde the Hexweaver", "class": "Mage", "kind": "crypto", "strategy": "rsi",
     "dollars": 100, "max_positions": 2, "watchlist": ["ETH/USD", "DOGE/USD", "AVAX/USD"]},
]


# One-time changes to your heroes' settings, delivered with an update. Each is applied once,
# after backing up bots.json (bots.json.before-<id>.bak), and only to heroes with these names.
UNTESTED_STRATEGIES = {"ichimoku_hourly", "parabolic_sar_hourly"}   # given by order, not yet proven in the Proving Grounds

SETTINGS_UPDATES = [
    ("2026-10-07-proving-grounds", "changes from the first Proving Grounds report", {
        "Stock-2": {"strategy": "bollinger_bounce"},                     # the strategy that passed
        "Stock-1": {"stop_loss": "smart", "exit": "build"},              # let winners build
        "Penny": {"exit": "build", "take_profit": None},                 # no +15% cap; trail instead
        "Crypto-1": {"strategy": "parabolic_sar"},                       # slower, daily: far fewer fees
        "Crypto-2": {"strategy": "ichimoku_cloud"},
    }),
    ("2026-10-07-bench-pip", "Pip benched after the penny test (no new buys; holdings sold by his rules)", {
        "Penny": {"benched": True},
    }),
    ("2026-10-08-wider-nets", "more slots, trades sized by risk, Wren scans the 300 busiest stocks", {
        "Stock-1": {"max_positions": 12, "sizing": "risk"},
        "Stock-2": {"max_positions": 15, "sizing": "risk", "scan": 300},
        "Penny": {"max_positions": 10, "sizing": "risk"},
        "Crypto-1": {"max_positions": 10, "sizing": "risk"},
        "Crypto-2": {"max_positions": 10, "sizing": "risk"},
    }),
    ("2026-10-09-pip-back", "Pip back to work (trades sized by risk, so losses stay small)", {
        "Penny": {"benched": False},
    }),
    ("2026-10-09-crypto-scan", "Old Bram and Ysolde watch every coin Alpaca trades", {
        "Crypto-1": {"scan": 100},
        "Crypto-2": {"scan": 100},
    }),
    ("2026-10-09-ysolde-hourly", "Ysolde trades crypto through the day (hourly Ichimoku); Old Bram stays daily for comparison", {
        "Crypto-2": {"strategy": "ichimoku_hourly"},
    }),
    ("2026-10-13-stocks-only", "no more crypto: Old Bram and Ysolde move to stocks (Hero Trials picks); pots raised to $300 (Pip stays $100)", {
        "Stock-1": {"dollars": 300},
        "Stock-2": {"dollars": 300},
        "Crypto-1": {"kind": "stock", "strategy": "turtle_55_20", "watchlist": [], "research": True, "scan": 300, "dollars": 300},
        "Crypto-2": {"kind": "stock", "strategy": "ichimoku_cloud", "watchlist": [], "research": True, "scan": 300, "dollars": 300},
    }),
    ("2026-10-23-two-traders", "back to the original two stock traders: Gareth and Wren get $500 pots; Old Bram and Ysolde benched (no new buys; what they hold is sold by their rules)", {
        "Stock-1": {"dollars": 500},
        "Stock-2": {"dollars": 500},
        "Crypto-1": {"benched": True},
        "Crypto-2": {"benched": True},
    }),
    ("2026-10-19-guardian-roles", "Pip, Old Bram and Ysolde take their guardian jobs (risk, validation, execution)", {
        "Penny": {"role": "risk"},
        "Crypto-1": {"role": "validator"},
        "Crypto-2": {"role": "execution"},
    }),
    ("2026-10-22-xrp-hold", "you asked Gareth to buy $100 of XRP and hold it until you say sell", {
        "Stock-1": {"owner_holds": {"XRP/USD": 100}},
    }),
    ("2026-10-22-xrp-300", "you asked for $200 more XRP: Gareth's XRP hold goes to $300 in all", {
        "Stock-1": {"owner_holds": {"XRP/USD": 300}},
    }),
    ("2026-10-22-xrpn", "you asked to move the $300 from XRP into XRPN (Evernorth): Gareth buys XRPN, then sells the XRP", {
        "Stock-1": {"owner_holds": {"XRPN": 300}},
    }),
    ("2026-10-27-wren-rules-only", "Wren trades only the rules that were tested: no selling (or skipping buys) on headlines, "
     "no good-news hold; and fewer, bigger trades (8 at once, each risking 1.5% of her pot instead of 0.75%)", {
        "Stock-2": {"news_exit": False, "news_hold": False, "max_positions": 8, "risk": 0.015},
    }),
    ("2026-10-27-gareth-retires", "Gareth retires once your XRPN is sold: his pot then goes to Wren", {
        "Stock-1": {"retire_to": "Stock-2"},
    }),
    ("2026-10-28-fed-days", "one-time deal for the Fed decision: Wren may hold up to 16 stocks through Fri Oct 30, then back to 8 "
     "(and Gareth's spare cash moves to her now)", {
        "Stock-2": {"slots_boost": {"max": 16, "until": "2026-10-30"}},
    }),
    ("2026-10-29-sell-xrpn", "you said sell the XRPN: Gareth sells it at the next open, then retires and hands his pot to Wren", {
        "Stock-1": {"owner_holds": {}},
    }),
    ("2026-10-30-wren-12", "Wren holds up to 12 stocks from now on (the Fed-days 16 ends today; 8 would leave freed cash idle)", {
        "Stock-2": {"max_positions": 12},
    }),
    ("2026-11-18-wren-swaps-on", "your swap rule, after it won the slots test: when Wren's 12 slots are full and a new stock gives a "
                                 "buy signal, she sells the smallest gain among those in the green and switches (2 a day, the test's pick)", {
        "Stock-2": {"swap_green": True, "swaps_per_day": 2},
    }),
    ("2026-12-15-wren-keeps-testing", "Bram now judges on corrected prices, where Wren's strategy isn't proven; you said she keeps trading on "
                                      "paper anyway (this covers her Bollinger bounce only)", {
        "Stock-2": {"owner_approved": "bollinger_bounce"},
    }),
]
# Raising a hero's "dollars" doesn't change a pot that already exists, so a raise also tops the pot up once.
POT_TOPUPS = [
    ("2026-10-13-stocks-only", {"Stock-1": 200, "Stock-2": 200, "Crypto-1": 200, "Crypto-2": 200}),
    ("2026-10-23-two-traders", {"Stock-1": 200, "Stock-2": 200}),
]


# One-time moves of a hero's spare money (pot minus what its holdings cost) to another hero.
POT_MOVES = [
    ("2026-10-28-gareth-spare", "Stock-1", "Stock-2"),     # Gareth's spare cash to Wren before the Fed decision
]


def apply_pot_moves(memory, bots):
    done = set(memory.setdefault("applied_moves", []))
    names = {b["name"]: b for b in bots}
    for uid, frm, to in POT_MOVES:
        if uid in done or frm not in names or to not in names:
            continue
        src, dst = bank._acct(memory, names[frm]), bank._acct(memory, names[to])
        committed = sum(float(h.get("cost") or 0) for h in held_by(memory, names[frm]).values())
        amount = round(max(0.0, src["pot"] - committed), 2)
        src["pot"] = round(src["pot"] - amount, 2)
        scorecard.shift(memory, frm, -amount)
        scorecard.shift(memory, to, amount)
        limit = bank.TIERS[dst["tier"]]["limit"]
        dst["pot"] = round(dst["pot"] + amount, 2)
        extra = round(max(0.0, dst["pot"] - limit), 2)
        if extra:
            dst["pot"], dst["savings"] = float(limit), round(dst["savings"] + extra, 2)
        done.add(uid)
        log.info(f"[{frm}] moved ${amount:,.2f} of spare money to {names[to].get('hero', to)} "
                 f"(her pot ${dst['pot']:,.2f}; {names[frm].get('hero', frm)} keeps ${src['pot']:,.2f} for what he holds)")
    memory["applied_moves"] = sorted(done)
    save_memory(memory)


def max_positions(bot, day=None):
    """The most positions a hero may hold today: "slots_boost": {"max": 16, "until": "2026-10-30"}
    in bots.json raises it for a few days (inclusive, New York date)."""
    boost = bot.get("slots_boost") or {}
    day = day or report.ny().strftime("%Y-%m-%d")
    if boost.get("max") and day <= str(boost.get("until", "")):
        return max(int(bot["max_positions"]), int(boost["max"]))
    return int(bot["max_positions"])


def apply_pot_topups(memory, bots):
    done = set(memory.setdefault("applied_topups", []))
    names = {b["name"]: b for b in bots}
    for uid, adds in POT_TOPUPS:
        if uid in done or uid not in JUST_APPLIED:
            continue
        for name, amount in adds.items():
            if name in names:
                a = bank._acct(memory, names[name])
                a["pot"] = round(a["pot"] + amount, 2)
                log.info(f"[{name}] pot topped up by ${amount:,.2f} to ${a['pot']:,.2f}")
        done.add(uid)
        if any(n in names for n in adds):
            # a hero that moved off crypto starts its research list fresh (no coins on a stock hero's list)
            lists = memory.setdefault("research", {}).setdefault("lists", {})
            for name in adds:
                b = names.get(name)
                if b and b.get("kind") != "crypto" and any("/" in x for x in lists.get(name, [])):
                    lists.pop(name, None)
    memory["applied_topups"] = sorted(done)
    save_memory(memory)
TRAINING = []      # what the latest settings update changed, for the town chronicle
JUST_APPLIED = set()   # settings updates applied in this start-up (pot top-ups follow only these)


def apply_settings_updates():
    import shutil
    try:
        with open(BOTS_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return
    done = set(data.get("applied_updates", []))
    pending = [u for u in SETTINGS_UPDATES if u[0] not in done]
    if not pending:
        return
    for uid, title, changes in pending:
        shutil.copy2(BOTS_FILE, BOTS_FILE + f".before-{uid}.bak")
        for b in data.get("bots", []):
            for k, v in changes.get(b.get("name"), {}).items():
                if k == "strategy" and v not in STRATEGIES and v not in LEARNED:
                    log.error(f"Settings update: [{b['name']}] strategy '{v}' isn't installed; left as {b.get('strategy')}")
                    continue
                old = b.get(k, "(default)")
                if v is None:
                    b[k] = None
                else:
                    b[k] = v
                log.info(f"Settings update ({title}): [{b['name']}] {k}: {old} -> {v}")
                TRAINING.append((b, k, v))
        done.add(uid)
        JUST_APPLIED.add(uid)
    data["applied_updates"] = sorted(done)
    tmp = BOTS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, BOTS_FILE)


def load_bots():
    if not os.path.exists(BOTS_FILE):
        with open(BOTS_FILE, "w", encoding="utf-8") as f:
            json.dump({"bots": DEFAULT_BOTS, "applied_updates": [u[0] for u in SETTINGS_UPDATES]}, f, indent=2)
    apply_settings_updates()
    with open(BOTS_FILE, encoding="utf-8") as f:
        bots = json.load(f)["bots"]
    for b in bots:
        b.setdefault("watchlist", [])
        b.setdefault("max_positions", 1)
        b["watchlist"] = [s.strip().upper() for s in b["watchlist"] if s.strip()]
    return bots


def check_config(bots):
    problems = []
    names = [b.get("name") for b in bots]
    if len(set(names)) != len(names):
        problems.append("two bots have the same name")
    for b in bots:
        n = b.get("name", "?")
        if b.get("kind") not in KINDS:
            problems.append(f"[{n}] kind must be one of {', '.join(KINDS)}")
        if b.get("strategy") not in STRATEGIES and b.get("strategy") not in LEARNED:
            problems.append(f"[{n}] strategy must be one of {', '.join(list(STRATEGIES) + list(LEARNED))}")
        if not isinstance(b.get("dollars"), (int, float)) or b["dollars"] <= 0:
            problems.append(f"[{n}] dollars must be a number above 0")
        if not isinstance(b.get("max_positions"), int) or b["max_positions"] < 1:
            problems.append(f"[{n}] max_positions must be 1 or more")
        if b.get("sizing", "split") not in ("split", "risk"):
            problems.append(f"[{n}] sizing must be \"split\" or \"risk\"")
        if b.get("scan") and (b.get("kind") not in ("stock", "crypto") or not isinstance(b["scan"], int) or not 10 <= b["scan"] <= 1000):
            problems.append(f"[{n}] scan is for stock and crypto heroes: a number from 10 to 1000")
        if b.get("kind") in ("stock", "crypto") and not b["watchlist"] and not b.get("research", True):
            problems.append(f"[{n}] needs at least one symbol in its watchlist (or turn research on)")
        if b.get("kind") == "crypto" and any("/" not in s for s in b["watchlist"]):
            problems.append(f"[{n}] crypto symbols look like BTC/USD")
        oh = b.get("owner_holds") or {}
        if not isinstance(oh, dict) or any(not isinstance(v, (int, float)) or v < 1 for v in oh.values()):
            problems.append(f"[{n}] owner_holds looks like {{\"XRP/USD\": 100}} (symbol: dollars)")
    if problems:
        for p in problems:
            log.error("SETTINGS PROBLEM in bots.json: " + p)
        sys.exit(1)


def load_keys():
    """Read keys from the .env file next to this script. Stops if anything is wrong."""
    load_dotenv(os.path.join(HERE, ".env"))
    key = os.getenv("ALPACA_API_KEY", "").strip()
    secret = os.getenv("ALPACA_SECRET_KEY", "").strip()
    paper = os.getenv("ALPACA_PAPER", "true").strip().lower()

    if not key or not secret or "PASTE" in key or "PASTE" in secret:
        log.error("Your keys are not filled in yet. Double-click open_keys_file.bat, paste them in, save, and try again.")
        sys.exit(1)

    # Safety lock: this kit refuses to touch real money.
    if paper != "true":
        log.error("SAFETY LOCK: ALPACA_PAPER must be 'true'. These bots only run on paper trading.")
        sys.exit(1)
    if not key.startswith("PK"):
        log.error("SAFETY LOCK: that key does not look like a PAPER key (paper keys start with 'PK'). "
                  "Make the keys from the Paper Trading dashboard.")
        sys.exit(1)
    return key, secret


# ---------------------------------------------------------------------------
# STRATEGIES  -- each takes a list of closing prices, returns "buy", "sell" or None
# ---------------------------------------------------------------------------
def _avg(values, n):
    return sum(values[-n:]) / n


def ma_cross(closes, fast=10, slow=30):
    """Trend follower: buy when the 10-bar average crosses above the 30-bar average, sell on the reverse."""
    if len(closes) < slow + 1:
        return None
    fast_now, slow_now = _avg(closes, fast), _avg(closes, slow)
    fast_prev, slow_prev = _avg(closes[:-1], fast), _avg(closes[:-1], slow)
    if fast_prev <= slow_prev and fast_now > slow_now:
        return "buy"
    if fast_prev >= slow_prev and fast_now < slow_now:
        return "sell"
    return None


def rsi_value(closes, period=14):
    gains = losses = 0.0
    for a, b in zip(closes[-period - 1:-1], closes[-period:]):
        change = b - a
        if change > 0:
            gains += change
        else:
            losses -= change
    if losses == 0:
        return 100.0
    rs = (gains / period) / (losses / period)
    return 100 - 100 / (1 + rs)


def rsi(closes, period=14, low=30, high=70):
    """Dip buyer: buy when RSI drops below 30 (oversold), sell when it rises above 70 (overbought)."""
    if len(closes) < period + 1:
        return None
    value = rsi_value(closes, period)
    if value < low:
        return "buy"
    if value > high:
        return "sell"
    return None


def breakout(closes, entry=20, exit_=10):
    """Breakout: buy when price beats the highest close of the last 20 bars, sell when it falls below the lowest of the last 10."""
    if len(closes) < entry + 1:
        return None
    price = closes[-1]
    if price > max(closes[-entry - 1:-1]):
        return "buy"
    if price < min(closes[-exit_ - 1:-1]):
        return "sell"
    return None


STRATEGIES = {"ma_cross": ma_cross, "rsi": rsi, "breakout": breakout}

# Strategies learned from books and websites (the strategies folder). A hero uses one by
# setting "strategy" to its file name in bots.json (promote.py does that for you), ideally
# only after it PASSES in the Proving Grounds (backtest.py).
try:
    import backtest as _bt
    LEARNED = _bt.file_strategies(lambda msg: log.error(f"Strategies folder: {msg}"))
except Exception as _e:  # noqa: BLE001 - a broken strategies folder must never stop the heroes
    log.error(f"Strategies folder couldn't be read ({_e}); heroes use the built-in styles only.")
    LEARNED = {}
for _k, _st in LEARNED.items():
    STRATEGY_NAMES.setdefault(_k, _st.name)
    research.STYLES[_k] = _st.style
TIMEFRAME_SECONDS = {"15Min": 900, "1Hour": 3600, "1Day": 86400}
HISTORY_FOR = {"15Min": 20, "1Hour": 70, "1Day": 460}     # calendar days of bars to fetch (~300 bars)
_DAILY_BARS = {}           # (kind, symbol, timeframe) -> (day or hour, finished bars), shared by every round in it


def _bar_stamp(kind, timeframe):
    """Which day (or hour) the latest finished bar belongs to; None = don't keep bars between rounds."""
    if timeframe == "1Day":
        return _day_stamp(kind)
    if timeframe == "1Hour":
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H")
    return None


def _day_stamp(kind):
    """The day a daily bar belongs to: crypto's day ends at midnight UTC, stocks' in New York."""
    if kind == "crypto":
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return report.ny().strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------
# ONE ROUND OF MARKET DATA (fetched once, shared by every bot)
# ---------------------------------------------------------------------------
class Round:
    def __init__(self, trading, stock_data, crypto_data, screener, market_open):
        from alpaca.trading.requests import GetOrdersRequest
        from alpaca.trading.enums import QueryOrderStatus
        self.trading, self.stock_data, self.crypto_data, self.screener = trading, stock_data, crypto_data, screener
        self.market_open = market_open
        self.positions = {norm(p.symbol): p for p in trading.get_all_positions()}
        orders = list(trading.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN)))
        # buys still waiting to fill (a symbol here isn't "gone" yet) - protective stops don't count
        self.open_orders = {norm(o.symbol) for o in orders if not guards.is_sell(o)}
        self.guard_orders = {}                    # open protective stop orders, by symbol
        for o in orders:
            if guards.is_sell(o) and guards.is_stop(o):
                self.guard_orders.setdefault(norm(o.symbol), []).append(o)

    def closes(self, symbols, kind):
        """Price history for several symbols in one request: {symbol: [closes]}."""
        from alpaca.data.requests import StockBarsRequest, CryptoBarsRequest
        from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
        from alpaca.data.enums import Adjustment, DataFeed
        if not symbols:
            return {}
        tf = TimeFrame(BAR_MINUTES, TimeFrameUnit.Minute)
        start = datetime.now(timezone.utc) - timedelta(days=5)
        if kind == "crypto":
            bars = self.crypto_data.get_crypto_bars(CryptoBarsRequest(symbol_or_symbols=list(symbols), timeframe=tf, start=start))
        else:
            bars = self.stock_data.get_stock_bars(StockBarsRequest(symbol_or_symbols=list(symbols), timeframe=tf, start=start, feed=DataFeed.IEX, adjustment=Adjustment.SPLIT))
        return {s: [b.close for b in bars.data.get(s, [])] for s in symbols}

    def bars(self, symbols, kind, timeframe):
        """Finished bars (open/high/low/close/volume/time) at a learned strategy's timeframe.
        The bar still in progress is left out, exactly like the Proving Grounds."""
        from alpaca.data.requests import StockBarsRequest, CryptoBarsRequest
        from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
        from alpaca.data.enums import Adjustment, DataFeed
        symbols = [s for s in symbols if s]
        cache = self.__dict__.setdefault("_bars", {})
        stamp = _bar_stamp(kind, timeframe)
        if stamp:                                 # finished daily/hourly bars only change once a day/hour: reuse them
            for s in symbols:
                kept = _DAILY_BARS.get((kind, s, timeframe))
                if kept and kept[0] == stamp:
                    cache.setdefault((s, timeframe), kept[1])
        need = [s for s in symbols if (s, timeframe) not in cache]
        if need:
            tf = {"15Min": TimeFrame(15, TimeFrameUnit.Minute), "1Hour": TimeFrame.Hour, "1Day": TimeFrame.Day}[timeframe]
            start = datetime.now(timezone.utc) - timedelta(days=HISTORY_FOR[timeframe])
            for i in range(0, len(need), 100):    # 100 symbols per request
                part = need[i:i + 100]
                if kind == "crypto":
                    got = self.crypto_data.get_crypto_bars(CryptoBarsRequest(symbol_or_symbols=part, timeframe=tf, start=start))
                else:
                    got = self.stock_data.get_stock_bars(StockBarsRequest(symbol_or_symbols=part, timeframe=tf, start=start, feed=DataFeed.IEX, adjustment=Adjustment.SPLIT))
                now = datetime.now(timezone.utc)
                for s in part:
                    rows = [r for r in got.data.get(s, []) if (now - r.timestamp).total_seconds() >= TIMEFRAME_SECONDS[timeframe]]
                    cache[(s, timeframe)] = {"o": [float(r.open) for r in rows], "h": [float(r.high) for r in rows],
                                             "l": [float(r.low) for r in rows], "c": [float(r.close) for r in rows],
                                             "v": [float(r.volume or 0) for r in rows], "t": [r.timestamp for r in rows]}
                    if stamp:
                        _DAILY_BARS[(kind, s, timeframe)] = (stamp, cache[(s, timeframe)])
        return {s: cache.get((s, timeframe), {"o": [], "h": [], "l": [], "c": [], "v": [], "t": []}) for s in symbols}


# ---------------------------------------------------------------------------
# PENNY STOCK SCANNER
# ---------------------------------------------------------------------------
_asset_cache = {}


def penny_ok_asset(trading, symbol):
    """Only plain, active, tradable stocks on major US exchanges (no OTC, warrants, units, or leveraged/inverse funds)."""
    if not symbol.isalpha() or len(symbol) > 5:
        return False
    if len(symbol) == 5 and symbol[-1] in "WRU":   # warrants, rights, units
        return False
    if symbol not in _asset_cache:
        try:
            a = trading.get_asset(symbol)
            exch = str(getattr(a.exchange, "value", a.exchange)).upper()
            status = str(getattr(a.status, "value", a.status)).lower()
            _asset_cache[symbol] = bool(a.tradable) and status == "active" and exch in (
                "NYSE", "NASDAQ", "AMEX", "ARCA", "NYSEARCA", "BATS") and not research.is_leveraged_name(getattr(a, "name", ""))
        except Exception:
            _asset_cache[symbol] = False
    return _asset_cache[symbol]


def find_penny_candidates(trading, stock_data, screener, skip=()):
    """Most-traded stocks today, filtered to $1-$5 with real volume. Busiest first."""
    from alpaca.data.requests import MostActivesRequest, StockLatestTradeRequest
    from alpaca.data.enums import MostActivesBy
    from alpaca.data.enums import DataFeed
    actives = screener.get_most_actives(MostActivesRequest(top=100, by=MostActivesBy.VOLUME)).most_actives
    busy = {a.symbol: a.volume for a in actives if a.volume >= PENNY_MIN_VOLUME and norm(a.symbol) not in skip}
    if not busy:
        return []
    trades = stock_data.get_stock_latest_trade(StockLatestTradeRequest(symbol_or_symbols=list(busy), feed=DataFeed.IEX))
    picks = []
    for sym, vol in sorted(busy.items(), key=lambda kv: -kv[1]):
        t = trades.get(sym)
        if t and PENNY_MIN_PRICE <= float(t.price) <= PENNY_MAX_PRICE and penny_ok_asset(trading, sym):
            picks.append((sym, float(t.price)))
    return picks[:PENNY_SCAN_SIZE]


# ---------------------------------------------------------------------------
# BUY / SELL
# ---------------------------------------------------------------------------
def held_by(memory, bot):
    return memory.setdefault("held", {}).setdefault(bot["name"], {})


def taken_by_others(memory, bot, rnd):
    """Symbols this bot must not buy: held by another bot, or a position you opened by hand."""
    mine = {norm(s) for s in held_by(memory, bot)}
    ours = {norm(s) for name, h in memory.get("held", {}).items() for s in h}
    return (ours - mine) | (set(rnd.positions) - ours)


def place_buy(rnd, bot, memory, symbol, dollars, price=None):
    from alpaca.trading.requests import MarketOrderRequest
    from alpaca.trading.enums import OrderSide, TimeInForce
    tif = TimeInForce.GTC if bot["kind"] == "crypto" else TimeInForce.DAY
    order, cost, how = None, dollars, f"${dollars:,.2f}"
    if bot["kind"] != "penny":
        cid = execution.new_id(bot["name"], symbol, "buy")
        try:
            order = execution.submit(rnd.trading, MarketOrderRequest(symbol=symbol, notional=round(dollars, 2), side=OrderSide.BUY,
                                                                     time_in_force=tif, client_order_id=cid), cid, log.info, f"[{bot['name']}]")
        except Exception as e:
            if not price:
                raise
            log.info(f"[{bot['name']}] {symbol}: dollar order refused ({e}); buying whole shares instead")
    if order is None:   # penny stocks, or stocks that can't be bought in fractions
        qty = int(dollars // price) if price else 0
        if qty < 1:
            log.info(f"[{bot['name']}] {symbol}: ${dollars:,.2f} is not enough for one share at ${price:,.2f}")
            return False
        cid = execution.new_id(bot["name"], symbol, "buy")
        order = execution.submit(rnd.trading, MarketOrderRequest(symbol=symbol, qty=qty, side=OrderSide.BUY, time_in_force=tif,
                                                                 client_order_id=cid), cid, log.info, f"[{bot['name']}]")
        cost, how = qty * price, f"{qty} shares at about ${price:,.2f}"
    held_by(memory, bot)[symbol] = {"cost": round(cost, 2), "opened": datetime.now().isoformat(timespec="seconds"),
                                    "order_id": getattr(order, "client_order_id", None) or cid}
    report.note(memory, side="buy", bot=bot["name"], symbol=symbol, dollars=round(cost, 2), price=price)
    rnd.open_orders.add(norm(symbol))
    game.record_buy(memory, bot, symbol)
    save_memory(memory)
    log.info(f"[{bot['name']}] BUY  {symbol}  {how}  (order {order.id})")
    return True


SWAPS_PER_DAY = 2


def swap_candidate(bot, memory, rnd, held):
    """Your rule (Nov 18 2026), for heroes with "swap_green": true in bots.json. When every slot is full
    and a new stock gives a buy signal, sell the stock with the SMALLEST GAIN among the ones in the green
    and buy the new one. Never sells one at a loss, one bought today, or one of your own holds; at most
    SWAPS_PER_DAY switches a day, one per round. Returns (symbol, gain in $) or None."""
    if not bot.get("swap_green"):
        return None
    today = report.ny().strftime("%Y-%m-%d")
    if memory.get("swaps", {}).get(bot["name"], {}).get(today, 0) >= int(bot.get("swaps_per_day", SWAPS_PER_DAY)):
        return None
    local_today = datetime.now().strftime("%Y-%m-%d")
    green = []
    for sym, h in held.items():
        if h.get("hold") or str(h.get("opened", ""))[:10] == local_today:
            continue
        pos = rnd.positions.get(norm(sym))
        try:
            pl = float(pos.unrealized_pl) if pos is not None else 0.0
        except (TypeError, ValueError, AttributeError):
            continue
        if pl > 0:
            green.append((pl, sym))
    if not green:
        return None
    pl, sym = min(green)
    return sym, round(pl, 2)


def place_sell(trading, bot, memory, symbol, position=None, reason=""):
    try:
        position = position or trading.get_open_position(norm(symbol))
        locked_in = float(position.unrealized_pl)
    except Exception:
        locked_in = 0.0
    if guards.cancel_for(trading, symbol, log.info):      # its protective stop holds the shares: free them first
        time.sleep(1.0)
    try:
        trading.close_position(norm(symbol))
    except Exception:  # noqa: BLE001 - the cancel can take a moment to land; try once more
        time.sleep(2.0)
        still = None
        try:
            still = trading.get_open_position(norm(symbol))
        except Exception:  # noqa: BLE001 - no position left: the first close did go through
            log.info(f"[{bot['name']}] Ysolde: {symbol} is already closed at Alpaca: not sending the sale again")
        if still is not None:
            trading.close_position(norm(symbol))
    h = held_by(memory, bot).pop(symbol, None) or {}
    _book_sale(bot, memory, symbol, locked_in, reason, h, getattr(position, "avg_entry_price", None), getattr(position, "current_price", None))


def _book_sale(bot, memory, symbol, locked_in, reason, h, paid, price):
    """Record a finished trade everywhere: journal, chronicle, purse, log."""
    report.note(memory, side="sell", bot=bot["name"], symbol=symbol, pl=round(locked_in, 2), reason=reason, cost=h.get("cost"),
                paid=paid, price=price)
    memory["realized"][bot["name"]] = memory["realized"].get(bot["name"], 0.0) + locked_in
    memory["trades"] = memory.get("trades", 0) + 1
    game.record_sell(memory, bot, symbol, locked_in, reason)
    events = bank.apply_result(memory, bot, locked_in)
    game.record_bank(memory, bot, events)
    save_memory(memory)
    log.info(f"[{bot['name']}] SELL {symbol}  closed  (about ${locked_in:+.2f}){'  ' + reason if reason else ''}")
    for kind, amount in events:
        if kind == "saved":
            log.info(f"[{bot['name']}] SAVINGS  ${amount:,.2f} moved to savings (pot is at its limit)")
        elif kind == "promoted":
            log.info(f"[{bot['name']}] PROMOTED  pot limit raised to ${amount:,}")
        elif kind == "benched":
            log.info(f"[{bot['name']}] BENCHED  pot is down to ${amount:,.2f}, too small to trade")


# ---------------------------------------------------------------------------
# ONE BOT, ONE ROUND
# ---------------------------------------------------------------------------
def _learned_signal(st, bars, position=None, market=None):
    view = {k: bars[k][-st.lookback:] for k in ("o", "h", "l", "c", "v")}
    view["t"] = bars.get("t", [])[-st.lookback:]
    if getattr(st, "needs_market", False):
        view["m"] = market or []            # S&P 500 daily closes (market weather)
    try:
        return st.signal(view, position) if st.wants_position else st.signal(view)
    except Exception as e:  # noqa: BLE001 - a strategy hiccup skips this symbol, it doesn't stop the hero
        log.error(f"strategy {st.key}: {type(e).__name__}: {e}")
        return None


def learned_strategy(bot, rnd, memory):
    """Turns a learned strategy (open/high/low/close bars, knows the entry price) into the
    closes-in, buy/sell-out shape run_bot uses, for the symbols it will look at this round."""
    st = LEARNED[bot["strategy"]]
    kind = "crypto" if bot["kind"] == "crypto" else "stock"
    held = held_by(memory, bot)

    def fetch(symbols):
        return rnd.bars(symbols, kind, st.timeframe)

    market = None
    if getattr(st, "needs_market", False):
        try:
            market = rnd.bars(["SPY"], "stock", "1Day")["SPY"]["c"][-300:]
        except Exception as e:  # noqa: BLE001 - no market prices: weather strategies make no new buys
            log.error(f"[{bot['name']}] market weather unavailable -> {e}")
            market = []

    def decide(sym, bars):
        if norm(sym) in rnd.positions and sym in held:
            pos = rnd.positions[norm(sym)]
            opened = held[sym].get("opened", "")
            try:
                since = datetime.fromisoformat(opened).astimezone(timezone.utc)
                bars_held = sum(1 for t in bars["t"] if t >= since)
            except (TypeError, ValueError):
                bars_held = 0
            return _learned_signal(st, bars, {"entry": float(pos.avg_entry_price), "bars_held": bars_held}, market)
        return _learned_signal(st, bars, None, market)
    return st, fetch, decide


def retire_coins(bot, rnd, memory):
    """A hero that moved from crypto to stocks sells the coins it still holds, once, by itself."""
    held = held_by(memory, bot)
    for sym in [s for s in held if "/" in s and not held[s].get("hold")]:
        if norm(sym) in rnd.positions:
            try:
                place_sell(rnd.trading, bot, memory, sym, rnd.positions[norm(sym)], "(retired from crypto: now trades stocks)")
            except Exception as e:  # noqa: BLE001 - try again next round
                log.error(f"[{bot['name']}] couldn't sell {sym} yet -> {e}")
        else:                                    # a coin buy that never filled: cancel it and forget it
            try:
                from alpaca.trading.requests import GetOrdersRequest
                from alpaca.trading.enums import QueryOrderStatus
                for o in rnd.trading.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[sym])):
                    rnd.trading.cancel_order_by_id(o.id)
                    log.info(f"[{bot['name']}] canceled the unfilled {sym} order (retired from crypto)")
            except Exception as e:  # noqa: BLE001 - try again next round
                log.error(f"[{bot['name']}] couldn't cancel the {sym} order yet -> {e}")
                continue
            held.pop(sym, None)
            save_memory(memory)


def owner_holds(rnd, bots, memory):
    """Your own orders, carried out by a hero: "owner_holds": {"XRP/USD": 100} in bots.json.

    The hero buys each one once, for that many dollars, and then leaves it alone: no strategy
    sells, no stop-loss, no guard order, no bad-news exit, and Bram and Pip don't stop the buy.
    Take a symbol out of owner_holds (or tell Claude "sell the XRP") and the hero sells it."""
    tries = memory.setdefault("owner_holds_tries", {})
    for b in bots:
        want = b.get("owner_holds") or {}
        held = held_by(memory, b)
        done = memory.setdefault("owner_holds_done", {}).setdefault(b["name"], [])
        who = f"[{b['name']}]"
        waiting = set()                                # a wanted buy still to happen: hold off on sales
        for sym, dollars in want.items():
            sym, dollars = sym.upper(), float(dollars)
            h = held.get(sym)
            if h is not None and not h.get("hold"):
                continue                               # the hero's own trade in it; leave it be
            have = float(h.get("cost", 0)) if h else 0.0
            if h is None and sym in done:
                continue                               # bought once and since sold or gone: not again
            extra = round(dollars - have, 2)
            if extra < 1:
                continue                               # already holds what you asked for
            key = f"{b['name']}:{sym}:{dollars:g}"
            waiting.add(sym)
            if tries.get(key, 0) >= 3:
                continue                               # said so already; fix it, then restart
            if h is None and (norm(sym) in rnd.positions or norm(sym) in rnd.open_orders):
                log.info(f"{who} owner hold {sym}: the account already holds it outside this hero; not buying it twice")
                done.append(sym)
                save_memory(memory)
                continue
            if "/" not in sym and not rnd.market_open:
                continue                               # a stock waits for the market to open
            try:
                kind = "crypto" if "/" in sym else "stock"
                price = None
                if kind == "stock":                    # in case it can't be bought in fractions
                    try:
                        from alpaca.data.requests import StockLatestTradeRequest
                        from alpaca.data.enums import DataFeed
                        price = float(rnd.stock_data.get_stock_latest_trade(
                            StockLatestTradeRequest(symbol_or_symbols=sym, feed=DataFeed.IEX))[sym].price)
                    except Exception as e:  # noqa: BLE001
                        log.info(f"{who} owner hold {sym}: couldn't read its price ({e})")
                if place_buy(rnd, {**b, "kind": kind}, memory, sym, extra, price):
                    nh = held[sym]
                    if h:                              # adding to the hold: one entry, total cost
                        nh.update({"cost": round(have + nh["cost"], 2), "opened": h.get("opened", nh["opened"])})
                    nh["hold"] = True
                    if sym not in done:
                        done.append(sym)
                    save_memory(memory)
                    waiting.discard(sym)
                    log.info(f"{who} OWNER HOLD {sym}: bought ${nh['cost'] - have:,.2f} for you"
                             + (f" (now ${nh['cost']:,.2f} in all)" if h else "") + "; held until you say sell")
            except Exception as e:  # noqa: BLE001
                tries[key] = tries.get(key, 0) + 1
                save_memory(memory)
                log.error(f"{who} owner hold {sym}: the buy didn't go through ({e})"
                          + ("; giving up until Goldmire restarts" if tries[key] >= 3 else "; trying again next round"))
        if waiting:                                    # e.g. swapping XRP for XRPN: sell only once the buy is done
            continue
        for sym, h in list(held.items()):
            if not h.get("hold") or sym in {k.upper() for k in want}:
                continue
            if "/" not in sym and not rnd.market_open:
                continue
            try:
                if norm(sym) in rnd.positions:
                    place_sell(rnd.trading, b, memory, sym, rnd.positions[norm(sym)], "(owner hold: you said sell)")
                else:
                    held.pop(sym, None)
                    log.info(f"{who} owner hold {sym}: no longer in the account; forgotten")
                    save_memory(memory)
                done[:] = [x for x in done if x != sym]
                save_memory(memory)
            except Exception as e:  # noqa: BLE001
                log.error(f"{who} owner hold {sym}: couldn't sell yet ({e})")


def retire_heroes(bots, memory):
    """"retire_to": "Stock-2" in bots.json: once this hero holds nothing (and has no holds of
    yours left), its whole pot moves to that hero and it retires for good (benched, hidden from
    the town's hero list). Pot rules still apply: anything over the receiver's limit goes to savings."""
    names = {b["name"]: b for b in bots}
    for b in bots:
        to = names.get(b.get("retire_to") or "")
        if not to or b.get("retired") or held_by(memory, b) or b.get("owner_holds"):
            continue
        src, dst = bank._acct(memory, b), bank._acct(memory, to)
        amount = round(src["pot"], 2)
        limit = bank.TIERS[dst["tier"]]["limit"]
        dst["pot"] = round(dst["pot"] + amount, 2)
        extra = round(max(0.0, dst["pot"] - limit), 2)
        if extra:
            dst["pot"] = float(limit)
            dst["savings"] = round(dst["savings"] + extra, 2)
        src["pot"] = 0.0
        scorecard.shift(memory, b["name"], -amount)
        scorecard.shift(memory, to["name"], amount)              # pot + savings both count on the Scorecard
        b["retired"], b["benched"] = True, True
        for k, v in (("retired", True), ("benched", True)):
            _save_bot_field(b["name"], k, v)
        save_memory(memory)
        log.info(f"[{b['name']}] RETIRED: {b.get('hero', b['name'])} hands his ${amount:,.2f} pot to "
                 f"{to.get('hero', to['name'])} (her pot is now ${dst['pot']:,.2f}"
                 + (f"; ${extra:,.2f} over her ${limit:,} limit went to savings" if extra else "") + ")")


def run_bot(bot, rnd, memory):
    name, kind = bot["name"], bot["kind"]
    if kind != "crypto" and any("/" in s and not h.get("hold") for s, h in held_by(memory, bot).items()):
        retire_coins(bot, rnd, memory)
    if kind != "crypto" and not rnd.market_open:
        log.info(f"[{name}] market closed, waiting")
        return
    if bot["strategy"] in LEARNED:
        st, fetch_bars, decide = learned_strategy(bot, rnd, memory)
        bot = {**bot, "stop_loss": bot.get("stop_loss", st.stop_loss), "take_profit": bot.get("take_profit", st.take_profit)}
        strategy = None
    else:
        strategy = STRATEGIES[bot["strategy"]]
    held = held_by(memory, bot)

    # 1) Tidy up: forget buys that never filled (or positions you closed by hand)
    for sym in list(held):
        if held[sym].get("hold"):
            continue                                   # your hold: looked after by owner_holds()
        if norm(sym) not in rnd.positions and norm(sym) not in rnd.open_orders:
            fill = guards.filled(rnd.trading, held[sym])
            if fill:                                   # its protective stop sold it at Alpaca
                qty, px = fill
                h = held.pop(sym)
                entry = float(h.get("entry") or 0) or (h.get("cost", 0) / qty if qty else 0)
                pl = round(qty * (px - entry), 2) if entry else 0.0
                move = (px / entry - 1) if entry else 0.0
                why = (f"(let it build: trailing stop held by Alpaca, trade at {move:+.1%})" if h.get("guard_trailing")
                       else f"(stop-loss at {move:+.1%}, held by Alpaca)")
                _book_sale(bot, memory, sym, pl, why, h, entry or None, px)
                if "stop-loss" in why:                 # no buying it straight back
                    until = datetime.now(timezone.utc) + timedelta(hours=exits.COOLDOWN_HOURS)
                    memory.setdefault("cooldown", {}).setdefault(name, {})[sym] = until.isoformat(timespec="seconds")
                save_memory(memory)
                continue
            log.info(f"[{name}] {sym}: no longer held (order didn't fill or was closed by hand)")
            report.note(memory, side="gone", bot=name, symbol=sym, note="the buy didn't fill, or it was closed outside Goldmire")
            held.pop(sym)
            save_memory(memory)

    # 2) Watch what we hold: bad news, stop-loss, "let it build" trailing stop, take-profit,
    #    or the style saying sell (see exits.py)
    holding = [s for s in held if norm(s) in rnd.positions and not held[s].get("hold")]
    closes = fetch_bars(holding) if strategy is None else rnd.closes(holding, kind)
    stop_setting = bot.get("stop_loss", exits.DEFAULT_STOP)
    exit_mode = bot.get("exit", exits.DEFAULT_EXIT)
    tf = LEARNED[bot["strategy"]].timeframe if strategy is None else "15Min"
    market = "crypto" if kind == "crypto" else "stock"
    for sym in holding:
        pos = rnd.positions[norm(sym)]
        change = float(pos.unrealized_plpc)
        recent = closes[sym]["c"] if strategy is None else closes.get(sym, [])
        signal = decide(sym, closes[sym]) if strategy is None else strategy(recent)
        h = held[sym]
        if "stop" not in h:                       # bought before stops existed: size one now
            h["stop"] = exits.stop_fraction(stop_setting, recent, market, tf)
        stop = h["stop"]
        entry = float(getattr(pos, "avg_entry_price", 0) or 0)
        price = float(getattr(pos, "current_price", 0) or 0) or (entry * (1 + change) if entry else 0)
        if price:
            h["peak"] = max(h.get("peak") or price, price)
        boost = news.boost_for(memory, sym) if bot.get("news_hold", True) else None
        trail = stop or 0.08
        building = exits.trailing_active(exit_mode, stop, entry, h.get("peak") or 0) or bool(boost and h.get("peak"))
        log.info(f"[{name}] holding {sym}: {change:+.1%}  signal={signal}"
                 + (f"  stop {stop:.1%}" if stop else "")
                 + (f'  (riding good news: "{boost["headline"]}")' if boost else "  (letting it build)" if building else ""))
        reason = None
        alarm = news.alarm_for(memory, sym)
        if alarm and bot.get("news_exit", True):
            reason = f'(bad news: "{alarm["headline"]}")'
        elif building and price and price <= h["peak"] * (1 - trail):
            reason = (f"(good-news run over: trailing stop, {price / h['peak'] - 1:+.1%} from its best, trade at {change:+.1%})" if boost else
                      f"(let it build: trailing stop, {price / h['peak'] - 1:+.1%} from its best, trade at {change:+.1%})")
        elif not building and stop and change <= -stop:
            reason = f"(stop-loss at {change:+.1%})"
        elif bot.get("take_profit") and change >= bot["take_profit"]:
            reason = f"(take-profit at {change:+.1%})"
        elif signal == "sell" and not building:
            reason = f"({STRATEGY_NAMES[bot['strategy']]} says sell)"
        if not reason and bot.get("guards", True):
            h["entry"] = entry or h.get("entry")
            h["guard_trailing"] = bool(building)
            gp = guards.wanted_price(h, entry, stop, building, trail)
            if gp and price and gp < price:          # (a guard above the price would sell at once)
                guards.keep(rnd, h, sym, norm(sym), pos, gp, kind == "crypto", log.info, f"[{name}]")
                save_memory(memory)
        if reason:
            place_sell(rnd.trading, bot, memory, sym, pos, reason)
            if "stop-loss" in reason or "bad news" in reason:      # no buying it straight back
                until = datetime.now(timezone.utc) + timedelta(hours=exits.COOLDOWN_HOURS)
                memory.setdefault("cooldown", {}).setdefault(name, {})[sym] = until.isoformat(timespec="seconds")
                save_memory(memory)

    # 3) Look for new buys if there are free slots (not while you've benched this hero)
    if bot.get("role"):                      # a guardian: only finishes the trades it already had
        return
    if bot.get("benched"):
        if not held:
            log.info(f"[{name}] on the bench (you benched this hero): no new buys")
        return
    stopped, verdict = validator.blocks(memory, bot)
    if stopped:
        said = memory.setdefault("bram_said", {})
        today = report.ny().strftime("%Y-%m-%d")
        if said.get(name) != today:            # once a day is enough
            said[name] = today
            log.info(f"[{name}] Bram: strategy is {verdict}: no new buys today (see the start-up log, or set \"owner_approved\": true)")
        return
    if risk.daily_stop_hit(memory, rnd.positions, report.ny().strftime("%Y-%m-%d"), report.day_of, norm, log.info):
        log.info(f"[{name}] Pip's daily stop is on: no new buys today")
        return
    free_slots = max_positions(bot) - len(held)
    swap_out = None
    if free_slots <= 0:
        swap_out = swap_candidate(bot, memory, rnd, held)   # full: switch the smallest green gain for a new buy?
        if not swap_out:
            return
        free_slots = 1
    committed = sum(h["cost"] for h in held.values())
    if swap_out:
        committed -= held[swap_out[0]].get("cost", 0)        # its money comes back when it's sold
    size = bank.slot_size(memory, bot, committed)
    if bot.get("sizing") == "risk":           # sized per trade below; here just: is there money left?
        size = round(bank.trade_size(memory, bot) - committed, 2)
    if size < bank.MIN_TRADE:
        if not held:
            log.info(f"[{name}] benched: pot too small to trade")
        return
    skip = taken_by_others(memory, bot, rnd) | {norm(s) for s in held}
    cool = memory.get("cooldown", {}).get(name, {})
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for s_, until in list(cool.items()):
        if until <= now_iso:
            cool.pop(s_)                      # cool-down over
        else:
            skip.add(norm(s_))
    if kind == "penny":
        picks = find_penny_candidates(rnd.trading, rnd.stock_data, rnd.screener, skip=skip)
        prices = dict(picks)
        candidates = [s for s, _ in picks]
    else:
        candidates = [s for s in research.watchlist(bot, memory) if norm(s) not in skip and ("/" in s) == (kind == "crypto")]
        prices = {}
    blocked = [s for s in candidates if news.alarm_for(memory, s)] if bot.get("news_exit", True) else []
    if blocked:
        log.info(f"[{name}] skipping {', '.join(blocked)}: fresh bad news")
        candidates = [s for s in candidates if s not in blocked]
    if kind != "crypto" and not bot.get("allow_crypto_funds"):
        # no crypto since Oct 13, and that includes funds that hold Bitcoin/Ether (IBIT, BITO...): 1.7.2
        cf = [s for s in candidates if risk.is_crypto_fund(norm(s))]
        if cf:
            candidates = [s for s in candidates if s not in cf]
            seen = memory.setdefault("risk", {}).setdefault("crypto_fund_skip", {})
            today = report.ny().strftime("%Y-%m-%d")
            new = [s for s in cf if seen.get(f"{name}|{s}") != today]
            for s in new:
                seen[f"{name}|{s}"] = today
            if new:
                log.info(f"[{name}] skipping {', '.join(new)}: Bitcoin/Ether funds (no crypto since Oct 13; held ones are sold by the hero's normal rules)")
    if not candidates:
        log.info(f"[{name}] nothing new to look at this round")
        return
    closes = fetch_bars(candidates) if strategy is None else rnd.closes(candidates, kind)
    team = BOTS_LIVE or [bot]
    pots = {b["name"]: bank._acct(memory, b)["pot"] for b in team}
    benched = {b["name"] for b in team if b.get("benched")}
    bought = 0
    for sym in candidates:
        if strategy is None:
            c = closes[sym]["c"]
            if decide(sym, closes[sym]) != "buy":
                continue
        else:
            c = closes.get(sym, [])
            if strategy(c) != "buy":
                continue
        mk, tf = "crypto" if kind == "crypto" else "stock", LEARNED[bot["strategy"]].timeframe if strategy is None else "15Min"
        stop = exits.stop_fraction(bot.get("stop_loss", exits.DEFAULT_STOP), c, mk, tf)
        # risk sizing measures risk by the stop, or (a technique without a stop) by how jumpy the stock is
        risk_pct = stop or exits.stop_fraction("smart", c, mk, tf)
        size = bank.slot_size(memory, bot, committed, risk_pct)
        if size < bank.MIN_TRADE:
            break                                 # the pot is spent
        if bot.get("sizing") == "risk" and risk_pct:
            log.info(f"[{name}] {sym}: {'stop' if stop else 'a typical bad move'} is {risk_pct:.1%}, so ${size:,.2f} risks about ${size * risk_pct:,.2f} of the pot")
        size = risk.cap_buy(bot, memory, rnd.positions, sym, size, pots, benched, norm, log.info)
        if size < bank.MIN_TRADE:
            continue                              # Pip: no room for this one
        if swap_out:                              # every slot is full: make room first (your swap rule)
            out, gain = swap_out
            swap_out = None
            log.info(f"[{name}] SWAP: {sym} gives a buy signal and every slot is full, so {out} "
                     f"(+${gain:,.2f}, the smallest gain of the stocks in the green) makes way")
            place_sell(rnd.trading, bot, memory, out, rnd.positions.get(norm(out)), f"(swapped out for {sym}: smallest green gain)")
            today = report.ny().strftime("%Y-%m-%d")
            sw = memory.setdefault("swaps", {})          # (1.8.5: this line used to fail before the buy)
            sw[name] = {today: sw.get(name, {}).get(today, 0) + 1}
            save_memory(memory)
        if place_buy(rnd, bot, memory, sym, size, prices.get(sym) or (c[-1] if c else None)):
            h = held_by(memory, bot)[sym]
            h["stop"] = stop
            h["peak"] = c[-1] if c else None
            save_memory(memory)
            bought += 1
            committed += h.get("cost", size)
            if bought >= free_slots:
                break
    if not bought:
        shown = ", ".join(candidates[:6]) + ("..." if len(candidates) > 6 else "")
        log.info(f"[{name}] checked {shown}: no buy signals")


# ---------------------------------------------------------------------------
# MEMORY + LIVING WORLD
# ---------------------------------------------------------------------------
def load_memory():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            m = json.load(f)
    except Exception:
        m = {}
    m.setdefault("realized", {})
    m.setdefault("trades", 0)
    m.setdefault("held", {})
    if "penny" in m:   # older single-stock penny format
        old = m.pop("penny")
        if old.get("symbol"):
            m["held"].setdefault("Penny", {})[old["symbol"]] = {"cost": old.get("bought_at", 0) * old.get("qty", 0), "opened": ""}
    return m


def save_memory(memory):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(memory, f, indent=2)
    os.replace(tmp, STATE_FILE)


def build_status(positions, memory, market_open, bots):
    """positions: {SYMBOL (no slash): alpaca position}. Returns the dict the world reads."""
    out = []
    rs = memory.get("research", {})
    for b in bots:
        held = held_by(memory, b)
        wl = research.watchlist(b, memory)
        pos_list = []
        for sym, h in held.items():
            p = positions.get(norm(sym))
            e = DESK[0].earnings_for(sym) if DESK else None
            pos_list.append({"symbol": sym, "cost": h["cost"], "pl": round(float(p.unrealized_pl), 2) if p else 0.0,
                             "pending": p is None, "earnings": e and {"date": e["date"], "when": e["when"]},
                             "hold": bool(h.get("hold"))})
        realized = round(memory["realized"].get(b["name"], 0.0), 2)
        unrealized = round(sum(p["pl"] for p in pos_list), 2)
        out.append({
            "name": b["name"], "kind": b["kind"], "strategy": b["strategy"], "benched": bool(b.get("benched")),
            "role": b.get("role"), "retired": bool(b.get("retired")), "verdict": memory.get("validation", {}).get(b["name"], {}).get("verdict"),
            "strategy_name": STRATEGY_NAMES[b["strategy"]], "watchlist": [] if research.scan_size(b) else wl,
            "scan": research.scan_size(b), "scanning": len(wl) if research.scan_size(b) else 0,
            "pinned": list(b.get("pinned", [])),
            "researched": research.is_researched(b),
            "reasons": {} if research.scan_size(b) else rs.get("reasons", {}).get(b["name"], {}),
            "max_positions": max_positions(b), "positions": pos_list, "holding": bool(pos_list),
            "symbol": ", ".join(p["symbol"] for p in pos_list) or ("penny stocks" if b["kind"] == "penny" else (f"all {len(wl)} coins" if b["kind"] == "crypto" else f"the {len(wl)} busiest stocks") if research.scan_size(b) else ", ".join(wl[:3])),
            "realized_pl": realized, "unrealized_pl": unrealized, "pl": round(realized + unrealized, 2),
            "hero": game.hero_block(memory, b), "bank": bank.status(memory, b), "dollars": bank.trade_size(memory, b),
        })
    return {
        "updated": datetime.now(timezone.utc).isoformat(),
        "market_open": bool(market_open),
        "budget": max(500, round(sum(b["dollars"] for b in out))),
        "savings_total": round(sum(b["bank"]["savings"] for b in out), 2),
        "total_pl": round(sum(b["pl"] for b in out), 2),
        "trades": memory.get("trades", 0),
        "research": {m: {"name": game.RESEARCHERS[m], "last_run": rs.get(m, {}).get("last_run"),
                         "every_minutes": research.EVERY_MINUTES[m],
                         "leads_studied": rs.get(m, {}).get("leads_studied", 0),
                         "news_seen": rs.get(m, {}).get("news_seen", 0),
                         "good_news": rs.get(m, {}).get("good_news", 0),
                         "bad_news": rs.get(m, {}).get("bad_news", 0)} for m in research.MARKETS},
        "news": {"crier": memory.get("news", {}).get("crier", [])[:8],
                 "alarms": [{"symbol": a["symbol"], "headline": a["headline"], "time": a["time"]}
                            for a in memory.get("news", {}).get("alarms", {}).values()]},
        "bots": out,
    }


def market_weather(rnd, memory):
    """Today's market weather (S&P 500 trend + jumpiness), kept in memory for the town. Never raises."""
    try:
        sys.path.insert(0, os.path.join(HERE, "strategies"))
        import _weather
        c = rnd.bars(["SPY"], "stock", "1Day")["SPY"]["c"]
        w = _weather.weather(c)
        if w:
            old = (memory.get("weather") or {}).get("state")
            memory["weather"] = {**w, "at": datetime.now().isoformat(timespec="seconds")}
            if old != w["state"]:
                log.info(f"Market weather: {w['state']} (S&P 500 {'above' if w['trend_up'] else 'below'} its 200-day average, "
                         f"jumpier than {w['vol_rank']:.0%} of the last year)")
    except Exception as e:  # noqa: BLE001
        log.error(f"Market weather: couldn't read the S&P 500 -> {e}")


def guardians_status(memory, positions, bots):
    """What Pip, Old Bram and Ysolde are watching right now, for their cards in the town."""
    today = report.ny().strftime("%Y-%m-%d")
    total, closed, open_today = risk.heroes_day_pl(memory, positions, today, report.day_of, norm)
    working = [b for b in bots if not b.get("benched") and not b.get("role")]
    combined = sum(bank._acct(memory, b)["pot"] for b in working)
    by_ind = {}
    for hero, held in memory.get("held", {}).items():
        for s, h in held.items():
            if "/" in s:
                continue
            p = positions.get(norm(s))
            v = float(getattr(p, "market_value", 0) or 0) if p else float(h.get("cost") or 0)
            ind = risk.industry(norm(s), lambda *_: None)
            by_ind[ind] = by_ind.get(ind, 0.0) + v
    top = sorted(by_ind.items(), key=lambda kv: -kv[1])[:4]
    rec = memory.get("reconcile", {})
    last = rec.get(today) or (rec[max(rec)] if rec else None)
    return {
        "risk": {"day_pl": total, "day_closed": closed, "day_open": open_today, "daily_stop": risk.DAILY_STOP_DOLLARS,
                 "stopped": total <= -risk.DAILY_STOP_DOLLARS, "stock_share": risk.MAX_STOCK_SHARE,
                 "industry_share": risk.MAX_INDUSTRY_SHARE, "industry_limit": round(combined * risk.MAX_INDUSTRY_SHARE, 2),
                 "industries": [{"name": k, "value": round(v, 2)} for k, v in top]},
        "weather": memory.get("weather"),
        "validator": [{"name": b["name"], "hero": b.get("hero", b["name"]),
                       "verdict": memory.get("validation", {}).get(b["name"], {}).get("verdict") or "not judged yet",
                       "approved": validator.approved(b)} for b in working],
        "execution": last,
    }


def tests_summary():
    """The latest results of the background tests, for the dashboard's Reports page."""
    pg = os.path.join(HERE, "proving_grounds")

    def rd(name):
        try:
            with open(os.path.join(pg, name), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None
    out = {}
    big, lab_ = rd("lab_state_300.json"), rd("lab_state.json")
    if big:
        out["big"] = {"run": big.get("run"), "stocks": big.get("stocks"), "years": big.get("years"),
                      "rows": [{k: r.get(k) for k in ("name", "verdict", "trades", "pl", "exam_pl", "beats_random")} for r in big.get("summary", [])]}
    if lab_:
        out["lab"] = {"run": lab_.get("run"), "rows": lab_.get("summary", []), "reference": lab_.get("reference")}
    for key, name in (("headlines", "news_exit_test.json"), ("headlines_300", "news_exit_test_300.json")):
        r = rd(name)
        if r:
            out[key] = {k: r.get(k) for k in ("run", "days", "stocks", "verdict", "why", "rules_only", "with_headlines")}
    v = rd("volume_bars.json")
    if v:
        out["volume"] = {"run": v.get("run"), "verdict": v.get("verdict"), "years": v.get("years"), "stocks": v.get("stocks"),
                         "rows": [{"name": r["name"], "time": r["time"], "volume": r["volume"]} for r in (v.get("results") or {}).values()]}
    st = rd("stop_test.json")
    if st:
        out["stops"] = {"run": st.get("run"), "verdict": st.get("verdict"), "why": st.get("why"),
                        "rows": [{"name": nm, **{lb: (st["results"].get(lb) or {}).get(nm) for lb in ("12 stocks", "60 stocks", "300 stocks")}}
                                 for nm in ("no stop", "smart stop", "8% stop", "10% stop", "15% stop")]}
    try:
        out["skill"] = skill_shadow.status()
    except Exception as e:  # noqa: BLE001 - a note that can't be read must never stop the dashboard
        log.info(f"Skill desk: status not available ({e})")
    h = rd("hold_test.json")
    if h:
        out["hold"] = h
    for key, name in (("ideas", "wren_ideas_test.json"), ("ideas2", "wren_ideas_test_2.json")):
        w = rd(name)
        if w:
            out[key] = {k: w.get(k) for k in ("run", "title", "from", "to", "verdict", "why", "qualified")}
            out[key]["rows"] = [{"name": nm, **{k: r.get(k) for k in ("pl", "exam_pl", "trades", "win_rate", "worst_drop", "red_slots",
                                                                        "beats_now_share", "slices_won", "qualified", "counts", "predicted")}}
                                for nm, r in (w.get("results") or {}).items()]
    n = rd("news_replay.json")
    if n:
        out["news"] = {k: n.get(k) for k in ("run", "verdict", "why", "about_verdict", "about_why")}
    return out


def write_status(status):
    os.makedirs(WORLD_DIR, exist_ok=True)
    tmp = STATUS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(status, f, indent=2)
    os.replace(tmp, STATUS_FILE)


def update_world(trading, memory, market_open, bots):
    try:
        positions = {norm(p.symbol): p for p in trading.get_all_positions()}
    except Exception as e:
        log.error(f"World: could not read positions -> {e}")
        return
    status = build_status(positions, memory, market_open, bots)
    status["game"] = game.tick(memory, status["bots"], status["total_pl"], status["budget"])
    try:
        account = trading.get_account()
    except Exception:  # noqa: BLE001
        account = None
    try:
        report.maybe_archive(memory, bots, positions, account, log.info)
        status["today"] = report.build(memory, bots, positions, account, norm=norm)
        status["today"]["archive"] = report.index_days()
    except Exception as e:  # noqa: BLE001 - the ledger is a bonus; never stop the heroes over it
        log.error(f"Day's Ledger: couldn't build today's report -> {e}")
    if watchdog.DOG:
        watchdog.DOG.tidy()
        status["alerts"] = watchdog.DOG.active()
    try:
        status["scorecard"] = scorecard.update(memory, bots, positions, (memory.get("weather") or {}).get("spy"),
                                               report.ny().strftime("%Y-%m-%d"), norm, lambda b: bank._acct(memory, b)["pot"], log.info)
    except Exception as e:  # noqa: BLE001
        log.error(f"Scorecard: couldn't update -> {e}")
    if DESK:
        held = {s: game.hero_of(b)[0] for b in bots for s in held_by(memory, b)}
        status["calendar"] = DESK[0].summary(held)
    try:
        status["guardians"] = guardians_status(memory, positions, bots)
        status["tests"] = tests_summary()
    except Exception as e:  # noqa: BLE001 - a bonus panel; never stop the heroes over it
        log.error(f"World: couldn't build the guardians' panel -> {e}")
    save_memory(memory)
    write_status(status)
    log.info(f"World: total bot profit/loss ${status['total_pl']:+.2f}")


def set_bench(name, benched):
    """Bench a hero (no new buys; what they hold is still sold by their rules) or send them back
    to work. Takes effect at once, is saved in bots.json, and the town's status file is updated."""
    benched = bool(benched)
    with BENCH_LOCK:
        bot = next((b for b in BOTS_LIVE if b.get("name") == name), None)
        if bot is None:
            return False, "No hero by that name."
        hero = game.hero_of(bot)[0]
        if bool(bot.get("benched")) == benched:
            return True, f"{hero} is already {'on the bench' if benched else 'at work'}."
        try:
            with open(BOTS_FILE, encoding="utf-8") as f:
                data = json.load(f)
            for b in data.get("bots", []):
                if b.get("name") == name:
                    b["benched"] = benched
            tmp = BOTS_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp, BOTS_FILE)
        except (OSError, ValueError) as e:
            return False, f"Couldn't save bots.json ({e})."
        bot["benched"] = benched
        BENCH_EVENTS.append((hero, benched))
        try:                                   # show it in the town right away, before the next round
            sp = os.path.join(WORLD_DIR, "status.json")
            with open(sp, encoding="utf-8") as f:
                st = json.load(f)
            for b in st.get("bots", []):
                if b.get("name") == name:
                    b["benched"] = benched
            with open(sp + ".tmp", "w", encoding="utf-8") as f:
                json.dump(st, f)
            os.replace(sp + ".tmp", sp)
        except (OSError, ValueError):
            pass
    log.info(f"[{name}] {'benched from the town (no new buys; holdings sold by its rules)' if benched else 'sent back to work from the town'}")
    return True, f"{hero} {'takes a seat on the bench' if benched else 'is back to work'}."


def _patch_status(name, key, value):
    """Change one field of one hero in the town's status file right away (before the next round)."""
    try:
        sp = os.path.join(WORLD_DIR, "status.json")
        with open(sp, encoding="utf-8") as f:
            st = json.load(f)
        for b in st.get("bots", []):
            if b.get("name") == name:
                b[key] = value
        with open(sp + ".tmp", "w", encoding="utf-8") as f:
            json.dump(st, f)
        os.replace(sp + ".tmp", sp)
    except (OSError, ValueError):
        pass


def _save_bot_field(name, key, value):
    with open(BOTS_FILE, encoding="utf-8") as f:
        data = json.load(f)
    for b in data.get("bots", []):
        if b.get("name") == name:
            b[key] = value
    tmp = BOTS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, BOTS_FILE)


def suggest_any(symbol, remove=False):
    """'Any hero': give the suggestion to every hero who trades that kind of thing (stocks or crypto)."""
    sym = (symbol or "").strip().upper().replace(" ", "")
    if remove:
        names = [b["name"] for b in BOTS_LIVE if sym in b.get("pinned", []) or sym + "/USD" in b.get("pinned", [])]
        if not names:
            return True, f"{sym} isn't on anyone's list."
        for n in names:
            suggest(n, sym, True)
        return True, f"{sym} is off everyone's list."
    market = "crypto" if "/" in sym else None
    if market is None and TRADING_LIVE:
        try:
            a = TRADING_LIVE[0].get_asset(sym)
            market = "crypto" if "CRYPTO" in str(getattr(a, "asset_class", "")).upper() else "stock"
        except Exception:  # noqa: BLE001 - not a stock: maybe a coin
            try:
                TRADING_LIVE[0].get_asset(sym + "/USD")
                market = "crypto"
            except Exception:  # noqa: BLE001
                return False, f"Alpaca doesn't know {sym}. Check the spelling."
    market = market or "stock"
    heroes = [b for b in BOTS_LIVE if b.get("kind") == market and not b.get("benched")] or [b for b in BOTS_LIVE if b.get("kind") == market]
    if not heroes:
        return False, f"No hero trades {market}."
    done, last = [], ""
    for b in heroes:
        ok, msg = suggest(b["name"], sym)
        last = msg
        if ok:
            done.append(game.hero_of(b)[0])
    if not done:
        return False, last
    shown = sym if market == "stock" or "/" in sym else sym + "/USD"
    return True, f"{' and '.join(done)} will look into {shown}. Whoever's technique signals first buys it."


def suggest(name, symbol, remove=False):
    """Add (or remove) a symbol you'd like a hero to look into. It joins the hero's watchlist and
    stays there until you remove it; the hero still buys only when its technique says so."""
    symbol = (symbol or "").strip().upper().replace(" ", "")
    with BENCH_LOCK:
        bot = next((b for b in BOTS_LIVE if b.get("name") == name), None)
        if bot is None:
            return False, "No hero by that name."
        hero = game.hero_of(bot)[0]
        kind = bot.get("kind")
        if kind == "penny":
            return False, f"{hero} finds his own penny stocks; suggest it to another hero."
        if kind == "crypto" and symbol and "/" not in symbol and not remove and TRADING_LIVE:
            try:                                   # a stock symbol typed for a crypto hero?
                a = TRADING_LIVE[0].get_asset(symbol)
                if "CRYPTO" not in str(getattr(a, "asset_class", "")).upper():
                    return False, f"{hero} trades crypto, and {symbol} is a stock. Pick Gareth, Wren or Any hero."
            except Exception:  # noqa: BLE001 - not a stock: carry on and treat it as a coin
                pass
        if kind == "crypto" and symbol and "/" not in symbol:
            symbol = symbol.replace("USD", "") + "/USD" if symbol.endswith("USD") and len(symbol) > 3 else symbol + "/USD"
        pins = list(bot.get("pinned", []))
        if remove:
            if symbol not in pins:
                return True, f"{symbol} isn't on {hero}'s list."
            pins.remove(symbol)
        else:
            if not re.fullmatch(r"[A-Z]{1,5}(\.[A-Z])?|[A-Z0-9]{2,10}/USD", symbol or ""):
                return False, "That doesn't look like a stock (e.g. AAPL) or a coin (e.g. BTC)."
            if (kind == "crypto") != ("/" in symbol):
                return False, f"{hero} trades {'crypto' if kind == 'crypto' else 'stocks'}; that's not one."
            if symbol in pins:
                return True, f"{symbol} is already on {hero}'s list."
            if len(pins) >= 12:
                return False, f"{hero} already has 12 suggestions; remove one first."
            if TRADING_LIVE:
                try:
                    a = TRADING_LIVE[0].get_asset(symbol)
                except Exception:  # noqa: BLE001
                    return False, f"Alpaca doesn't know {symbol}. Check the spelling."
                if not getattr(a, "tradable", False) or str(getattr(getattr(a, "status", ""), "value", getattr(a, "status", ""))).lower() != "active":
                    return False, f"{symbol} can't be traded on Alpaca right now."
                if kind == "stock" and research.is_leveraged_name(getattr(a, "name", "")):
                    return False, f"{symbol} is a leveraged or inverse fund; the guild doesn't trade those."
            pins.append(symbol)
        try:
            _save_bot_field(name, "pinned", pins)
        except (OSError, ValueError) as e:
            return False, f"Couldn't save bots.json ({e})."
        bot["pinned"] = pins
        _patch_status(name, "pinned", pins)
        SUGGEST_EVENTS.append((hero, symbol, not remove))
    log.info(f"[{name}] {'suggestion added' if not remove else 'suggestion removed'} from the town: {symbol}")
    return True, (f"{hero} will look into {symbol}. They buy only when their technique says so." if not remove
                  else f"{symbol} is off {hero}'s list.")


class _QuietHandler(SimpleHTTPRequestHandler):
    extensions_map = {**SimpleHTTPRequestHandler.extensions_map,
                      ".html": "text/html; charset=utf-8", ".json": "application/json; charset=utf-8",
                      ".js": "text/javascript; charset=utf-8", ".webmanifest": "application/manifest+json"}

    def __init__(self, *a, **k):
        super().__init__(*a, directory=WORLD_DIR, **k)

    def _json(self, code, data):
        body = json.dumps(data).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path.split("?")[0] == "/api/suggest":
            if self.headers.get("X-Goldmire") != "suggest":
                self.send_error(403)
                return
            try:
                n = int(self.headers.get("Content-Length") or 0)
                req = json.loads(self.rfile.read(min(n, 2000)) or b"{}")
                who = str(req.get("bot", ""))
                ok, msg = (suggest_any if who == "any" else lambda sym, rm: suggest(who, sym, rm))(str(req.get("symbol", "")), bool(req.get("remove")))
            except (ValueError, TypeError):
                ok, msg = False, "Bad request."
            self._json(200 if ok else 400, {"ok": ok, "message": msg})
            return
        if self.path.split("?")[0] == "/api/bench":
            if self.headers.get("X-Goldmire") != "bench":
                self.send_error(403)
                return
            try:
                n = int(self.headers.get("Content-Length") or 0)
                req = json.loads(self.rfile.read(min(n, 2000)) or b"{}")
                ok, msg = set_bench(str(req.get("bot", "")), req.get("benched"))
            except (ValueError, TypeError):
                ok, msg = False, "Bad request."
            self._json(200 if ok else 400, {"ok": ok, "message": msg})
            return
        if self.path.split("?")[0] != "/api/update":
            self.send_error(404)
            return
        # Only the Goldmire page sends this header; other websites can't (the browser blocks them).
        if self.headers.get("X-Goldmire") != "update":
            self.send_error(403)
            return
        ok, msg = start_update()
        self._json(202 if ok else 409, {**update_report(), "message": msg})

    def do_GET(self):
        if self.path.split("?")[0] == "/api/update":
            if "check=1" in self.path:
                check_for_update(quiet=True)
            self._json(200, update_report())
            return
        if self.path.split("?")[0] in ("/", "/index.html"):   # the phone app's home is the town page
            self.send_response(302)
            self.send_header("Location", "/world.html")
            self.end_headers()
            return
        super().do_GET()

    def list_directory(self, path):   # never show a file listing
        self.send_error(404)
        return None

    def end_headers(self):
        self.send_header("Cache-Control", "no-cache")   # phones always get the latest numbers and page
        super().end_headers()

    def log_message(self, *a):
        pass


def start_world_server(open_browser=True):
    os.makedirs(WORLD_DIR, exist_ok=True)
    try:
        server = ThreadingHTTPServer(("127.0.0.1", WORLD_PORT), _QuietHandler)  # this PC only
    except OSError:
        log.error(f"World: port {WORLD_PORT} is busy (is another bot window open?). Bots keep running without it.")
        return None
    threading.Thread(target=server.serve_forever, daemon=True).start()
    _servers.append(server)
    url = f"http://localhost:{WORLD_PORT}/world.html"
    log.info(f"World is live at {url}")
    link = os.path.join(HERE, "phone_link.txt")
    if os.path.exists(link):
        with open(link, encoding="utf-8") as f:
            log.info(f"On your phone (via Tailscale): {f.read().strip()}")
    if open_browser:
        webbrowser.open(url)
    return server


# ---------------------------------------------------------------------------
# UPDATES  (see updater.py)
# ---------------------------------------------------------------------------
_servers = []
UPDATE = {"state": "idle", "available": None, "error": "", "checked": None, "log": []}
_update_lock = threading.Lock()


def update_report():
    return {"version": updater.current_version(), "enabled": updater.source() is not None,
            "available": UPDATE["available"], "state": UPDATE["state"], "error": UPDATE["error"],
            "checked": UPDATE["checked"], "steps": UPDATE["log"][-6:]}


def check_for_update(quiet=False):
    """Looks for a newer version (at most once a minute). Returns the update found, or None."""
    last = UPDATE.get("_t", 0)
    if quiet and time.time() - last < 60:
        return UPDATE["available"]
    UPDATE["_t"] = time.time()
    try:
        found = updater.check()
    except updater.UpdateError as e:
        if not quiet:
            log.info(f"Updates: {e}")
        return UPDATE["available"]
    UPDATE["checked"] = datetime.now(timezone.utc).isoformat()
    if found and found != UPDATE["available"]:
        log.info(f"Updates: Goldmire {found['version']} is out. Press 'Update' in the town or the tray icon's menu.")
    UPDATE["available"] = found
    return found


def _update_watch():
    if STOP.wait(30):
        return
    while True:
        if updater.source():
            check_for_update()
        if STOP.wait(UPDATE_EVERY_HOURS * 3600):
            return


def start_update():
    """Installs the waiting update in the background, then restarts Goldmire. Returns (started, message)."""
    with _update_lock:
        if UPDATE["state"] in ("installing", "restarting"):
            return False, "An update is already being installed."
        if not UPDATE["available"]:
            check_for_update()
        if not UPDATE["available"]:
            return False, "You already have the latest version."
        UPDATE.update(state="installing", error="", log=[])
    target = UPDATE["available"]["version"]

    def say(msg):
        UPDATE["log"].append(msg)
        log.info(f"Updates: {msg}")

    def work():
        try:
            updater.install(target, say=say)
        except updater.UpdateError as e:
            UPDATE.update(state="failed", error=str(e))
            log.error(f"Updates: {e}")
            return
        except Exception as e:  # noqa: BLE001
            UPDATE.update(state="failed", error=f"{type(e).__name__}: {e}")
            log.exception("Updates: unexpected problem")
            return
        UPDATE.update(state="restarting")
        say("Restarting Goldmire...")
        RESTART.set()
        STOP.set()

    threading.Thread(target=work, name="goldmire-update", daemon=True).start()
    return True, f"Installing Goldmire {target}..."


def watch_news(news_client, bots, memory):
    """Every round: read the newest stories. Big good news sends a researcher out now;
    big bad news raises an alarm (no buys, and bots holding it sell)."""
    try:
        found = news.watch(news_client, memory, lambda msg: log.info(f"Town Crier: {msg}"),
                           reader=finbert.score if finbert.ready() else None)
    except Exception as e:  # noqa: BLE001 - news is a bonus; never stop the bots over it
        log.error(f"Town Crier: couldn't read the news this round -> {e}")
        return
    researched = {research.market_of(b) for b in bots if research.is_researched(b)}
    for market, tips in found["tips"].items():
        if not tips:
            continue
        sym, story = tips[0]
        game.record_news(memory, True, sym, news.short(story["headline"], 90), market)
        log.info(f"Town Crier: good news on {', '.join(dict.fromkeys(s for s, _ in tips))}: \"{news.short(story['headline'])}\"")
        if market in researched:
            research._research_memory(memory)[market]["rush"] = True
            log.info(f"Town Crier: {game.RESEARCHER_SHORT[market]} heads out early to look into it.")
    held = {research.newsdesk.to_trade_symbol(s).replace("/", "") for h in memory.get("held", {}).values() for s in h}
    told = set()
    for sym, story in found["alarms"]:
        if sym in told:
            continue
        told.add(sym)
        game.record_news(memory, False, sym, news.short(story["headline"], 90), "crypto" if "/" in sym else "stock")
        log.info(f"Town Crier: bad news on {sym}: \"{news.short(story['headline'])}\""
                 + (" - heroes holding it get out this round." if sym.replace("/", "") in held else " - no hero will buy it for now."))
    news_shadow(found.get("fresh", []), held, memory)
    save_memory(memory)


BRAM_RECHECK = []      # the big test has a new result: Bram judges again in the next round
REPLAY = []    # [news client, stock data client, running?, trading client]
NEWS_EXIT_300 = os.path.join(HERE, "proving_grounds", "news_exit_test_300.json")


def maybe_news_replay(memory):
    """Once FinBERT is ready: the replay test, in the background, now and then once a week."""
    replay_due = finbert.ready() and news_replay.due()
    if not REPLAY or REPLAY[2] or not (replay_due or news_exit_test.due() or lab.due() or lab.due(big=True)
                                       or news_exit_test.due(NEWS_EXIT_300) or volume_bars_test.due() or stop_test.due()
                                       or slots_test.due() or hold_test.due() or skill_shadow.due() or wren_ideas_test.due()):
        return
    if memory.get("news_replay_failed", "") > (datetime.now(timezone.utc) - timedelta(hours=6)).isoformat():
        return                                  # failed recently: wait a while before trying again
    REPLAY[2] = True
    extra = [s for h in memory.get("held", {}).values() for s in h]

    def work():
        failed = False
        steps = [("Hold test (Wren vs the S&P 500)", lambda: hold_test.run(lambda m: log.info(m)), hold_test.due()),
                 ("Wren ideas test", lambda: wren_ideas_test.run_all(lambda m: log.info(m)), wren_ideas_test.due()),
                 ("Skill desk", lambda: skill_shadow.run(lambda m: log.info(m)), skill_shadow.due()),
                 ("News replay", lambda: news_replay.run(REPLAY[0], REPLAY[1], lambda m: log.info(m), extra=extra,
                                                         names={a.symbol: a.name for a in research.us_equities(REPLAY[3])}), replay_due),
                 ("Headline-selling test", lambda: news_exit_test.run(REPLAY[0], lambda m: log.info(m)), news_exit_test.due()),
                 ("Lab", lambda: lab.run(lambda m: log.info(m)), lab.due()),
                 ("Lab (300 stocks)", lambda: (lab.run_big(lambda m: log.info(m)), BRAM_RECHECK.append(True)), lab.due(big=True)),
                 ("Slots test", lambda: slots_test.run_all(lambda m: log.info(m)), slots_test.due()),
                 ("Stop-loss test", lambda: stop_test.run(lambda m: log.info(m)), stop_test.due()),
                 ("Volume candles test", lambda: volume_bars_test.run(REPLAY[4], lambda m: log.info(m)), volume_bars_test.due()),
                 ("Headline-selling test (300 stocks)", lambda: news_exit_test.run(
                     REPLAY[0], lambda m: log.info(m), days=lab.BIG_YEARS * 365, symbols=lab.universe(), out=NEWS_EXIT_300,
                     label=f"300 stocks, {lab.BIG_YEARS} years"), news_exit_test.due(NEWS_EXIT_300))]
        try:
            for name, go, due in steps:            # each test on its own: one failing doesn't stop the others
                if not due:
                    continue
                try:
                    go()
                except Exception as e:  # noqa: BLE001
                    failed = True
                    log.info(f"{name}: didn't finish ({e}); trying again in 6 hours")
            if failed:
                memory["news_replay_failed"] = datetime.now(timezone.utc).isoformat()
        finally:
            REPLAY[2] = False
    threading.Thread(target=work, daemon=True, name="news-replay").start()


SHADOW_FILE = os.path.join(HERE, "news_shadow.jsonl")
SHADOW_KEEP = 3000


def news_shadow(stories, held, memory):
    """FinBERT's shadow notes: every story where it and the word list disagree on bad news.
    Disagreements on a stock a hero holds are also written to the log."""
    rows = []
    for st in stories:
        sc = st.get("fb")
        if sc is None or st.get("roundup"):
            continue
        w, f = news.word_alarm(st), finbert.is_alarm(sc)
        c = memory.setdefault("news_shadow", {"stories": 0, "word": 0, "finbert": 0, "both": 0})
        c["stories"] += 1
        c["word"] += w
        c["finbert"] += f
        c["both"] += w and f
        if w == f:
            continue
        syms = [news.to_trade_symbol(x) for x in st["symbols"]]
        rows.append({"time": st["time"], "symbols": syms, "headline": st["headline"], "word_tone": st["tone"],
                     "word_alarm": w, "finbert": sc, "finbert_alarm": f})
        mine = [x for x in syms if x.replace("/", "") in held]
        if mine:
            log.info(f"FinBERT (shadow): {'word list says sell' if w else 'word list says fine'}, "
                     f"FinBERT says {finbert.label(sc)} on {', '.join(mine)}: \"{news.short(st['headline'])}\"")
    if not rows:
        return
    try:
        old = []
        if os.path.exists(SHADOW_FILE):
            with open(SHADOW_FILE, encoding="utf-8") as fh:
                old = fh.readlines()[-(SHADOW_KEEP - len(rows)):]
        with open(SHADOW_FILE + ".tmp", "w", encoding="utf-8") as fh:
            fh.writelines(old + [json.dumps(r) + "\n" for r in rows])
        os.replace(SHADOW_FILE + ".tmp", SHADOW_FILE)
    except OSError:
        pass


def run_research(market, trading, stock_data, crypto_data, screener, news_client, bots, memory):
    who = game.RESEARCHER_SHORT[market]
    log.info(f"{who}: researching new {market} leads...")
    picks = research.run(market, trading, stock_data, crypto_data, screener, news_client, bots, memory,
                         lambda msg: log.info(f"{who}: {msg}"))
    for b in bots:
        p = picks.get(b["name"])
        if not p:
            continue
        if p.get("scan"):                         # a 300-stock list: a summary, not every name
            log.info(f"{who}: [{b['name']}] scanning {len(p['watchlist'])} {'coins' if b['kind'] == 'crypto' else 'busiest stocks'} "
                     f"({', '.join(p['watchlist'][:8])}...), {len(p['added'])} new today, {len(p['dropped'])} dropped")
            continue                              # the town only hears about what she actually buys
        log.info(f"{who}: [{b['name']}] watchlist -> {', '.join(p['watchlist']) or '(nothing fits today)'}")
        for sym in p["added"]:
            log.info(f"    + {sym}: {p['reasons'].get(sym, '')}")
        if p["dropped"]:
            log.info(f"    - dropped {', '.join(p['dropped'])}")
        game.record_research(memory, b, p["added"], p["dropped"])
    info = memory.get("research", {}).get(market, {})
    when = (f"Next {market} research in {research.EVERY_MINUTES[market]} min"
            + (" of market hours." if market == "stock" else "."))
    log.info(f"{who}: studied {info.get('leads_studied', 0)} leads and {info.get('news_seen', 0)} news mentions. {when}")
    save_memory(memory)


def main():
    from alpaca.trading.client import TradingClient
    from alpaca.data.historical import StockHistoricalDataClient, CryptoHistoricalDataClient
    from alpaca.data.historical.screener import ScreenerClient
    from alpaca.data.historical.news import NewsClient

    if not single_instance():
        log.error("Goldmire is already running (look for its icon by the clock, or another Goldmire window). "
                  "Only one copy can run at a time.")
        sys.exit(2)
    try:
        _run(TradingClient, StockHistoricalDataClient, CryptoHistoricalDataClient, ScreenerClient, NewsClient)
    finally:
        for server in _servers:          # free the town's port, so a restarted Goldmire can use it
            try:
                server.shutdown()
                server.server_close()
            except Exception:
                pass
        _servers.clear()
        release_instance()
        log.info("Goldmire is restarting with the new version." if RESTART.is_set() else "Goldmire stopped.")


def _run(TradingClient, StockHistoricalDataClient, CryptoHistoricalDataClient, ScreenerClient, NewsClient):
    bots = load_bots()
    check_config(bots)
    BOTS_LIVE[:] = bots
    key, secret = load_keys()
    trading = TradingClient(key, secret, paper=True)   # paper=True is hard-coded on purpose
    TRADING_LIVE[:] = [trading]
    stock_data = StockHistoricalDataClient(key, secret)
    crypto_data = CryptoHistoricalDataClient(key, secret)
    screener = ScreenerClient(key, secret)
    news_client = NewsClient(key, secret)

    watchdog.start(WORLD_DIR)                  # alerts in the town when a problem keeps repeating
    REPLAY[:] = [news_client, stock_data, False, trading, StockHistoricalDataClient(key, secret, raw_data=True)]
    finbert.start(lambda m: log.info(m))       # second news reader, in shadow (installs itself the first time)
    DESK[:] = [calendar_desk.Desk()]
    memory = load_memory()
    apply_pot_topups(memory, bots)
    apply_pot_moves(memory, bots)
    scorecard.apply_fixes(memory)
    execution.apply_fixes(memory)
    validator.review(bots, memory, log.info)
    taught = {}
    for b, k, v in TRAINING:
        h = game.hero_of(b)[0]
        what = (f"the {STRATEGY_NAMES.get(v, v)} technique" if k == "strategy" else "letting winners build" if (k, v) == ("exit", "build")
                else "a smart stop" if (k, v) == ("stop_loss", "smart")
                else f"juggling up to {v} trades at once" if k == "max_positions"
                else "sizing each trade by its risk" if (k, v) == ("sizing", "risk")
                else "trading stocks instead of coins" if (k, v) == ("kind", "stock")
                else f"a bigger purse (${v:,})" if k == "dollars"
                else (("watching every coin Alpaca trades" if b.get("kind") == "crypto" else f"scanning the {v} busiest stocks") if k == "scan" else None))
        if (k, v) == ("benched", True):
            game.record_bench(memory, h)
            continue
        if k == "benched" and not v:
            game.record_unbench(memory, h)
            continue
        if what:
            untested = k == "strategy" and v in UNTESTED_STRATEGIES
            taught.setdefault((h, k in ("max_positions", "sizing", "scan", "kind", "dollars") or untested), []).append(what)
    for (h, orders), whats in taught.items():
        joined = ", ".join(whats[:-1]) + (" and " if len(whats) > 1 else "") + whats[-1]
        (game.record_orders if orders else game.record_training)(memory, h, joined)
    TRAINING.clear()
    acct = trading.get_account()
    log.info(f"Connected to PAPER account. Cash: ${float(acct.cash):,.2f}")
    for b in bots:
        st = bank.status(memory, b)
        what = ("penny stocks it finds itself" if b["kind"] == "penny" else
                f"{game.RESEARCHER_SHORT[research.market_of(b)]}'s picks" if research.is_researched(b) else ", ".join(b["watchlist"]))
        log.info(f"  {b['name']:10} {STRATEGY_NAMES[b['strategy']]:15} up to {b['max_positions']} at once from {what}"
                 f"  | pot ${st['pot']:,.2f} of ${st['limit']:,}  savings ${st['savings']:,.2f}")
    log.info(f"Checking every {CHECK_EVERY_SECONDS // 60} min. Close this window to stop.")
    log.info(f"Goldmire version {updater.current_version()}"
             + ("" if updater.source() else " (automatic updates are switched off in update.json)"))
    threading.Thread(target=_update_watch, name="goldmire-update-check", daemon=True).start()

    once = "--once" in sys.argv
    start_world_server(open_browser=not once and "--no-browser" not in sys.argv)   # --no-browser: started at sign-in
    while not STOP.is_set():
        with BENCH_LOCK:
            events, BENCH_EVENTS[:] = list(BENCH_EVENTS), []
        for hero, benched in events:
            (game.record_bench_manual if benched else game.record_unbench)(memory, hero)
        with BENCH_LOCK:
            tips, SUGGEST_EVENTS[:] = list(SUGGEST_EVENTS), []
        for hero, sym, added in tips:
            b = next((x for x in bots if game.hero_of(x)[0] == hero), None)
            lists = memory.setdefault("research", {}).setdefault("lists", {})
            reasons = memory["research"].setdefault("reasons", {})
            if b is not None and added:
                lst = lists.setdefault(b["name"], list(b.get("watchlist", [])))
                if sym not in lst:
                    lst.insert(0, sym)
                reasons.setdefault(b["name"], {})[sym] = "suggested by you"
                game.record_suggestion(memory, hero, sym)
            elif b is not None and sym in lists.get(b["name"], []) and sym not in held_by(memory, b):
                lists[b["name"]].remove(sym)
        if events or tips:
            save_memory(memory)
        try:
            market_open = trading.get_clock().is_open
            rnd = Round(trading, stock_data, crypto_data, screener, market_open)
        except Exception as e:
            log.error(f"Could not reach Alpaca this round -> {e}")
            rnd = None
        if rnd:
            watch_news(news_client, bots, memory)
        for market in research.MARKETS:     # stock researcher, then crypto researcher
            if not rnd or not any(research.market_of(b) == market and research.is_researched(b) for b in bots):
                continue
            if research.due(memory, market, rnd.market_open):
                try:
                    run_research(market, trading, stock_data, crypto_data, screener, news_client, bots, memory)
                except Exception as e:
                    log.error(f"{game.RESEARCHER_SHORT[market]}: {market} research failed this time -> {e}")
                    research.mark_tried(memory, market)
        if rnd and (not RECONCILED or (LAST_OPEN[0] and not rnd.market_open)):
            try:                                   # Ysolde: at start-up and after each close
                execution.reconcile(trading, memory, rnd.positions, report.ny().strftime("%Y-%m-%d"), report.day_of, norm,
                                    rnd.market_open, log.info)
                save_memory(memory)
            except Exception as e:  # noqa: BLE001
                log.error(f"Ysolde: daily check failed -> {e}")
            RECONCILED.append(True)
        if rnd:
            LAST_OPEN[0] = rnd.market_open
        if rnd:
            market_weather(rnd, memory)
            DESK[0].refresh(report.ny().date(), log.info)
        if BRAM_RECHECK:
            BRAM_RECHECK.clear()
            validator.review(bots, memory, log.info)
            save_memory(memory)
        if rnd:
            maybe_news_replay(memory)
        if rnd:
            game.MARKET_OPEN = rnd.market_open
            try:
                owner_holds(rnd, bots, memory)
                retire_heroes(bots, memory)
            except Exception as e:  # noqa: BLE001
                log.error(f"owner holds: problem this round -> {e}")
            for bot in bots:
                try:
                    run_bot(bot, rnd, memory)
                except Exception as e:
                    log.error(f"[{bot['name']}] problem this round -> {e}")
            update_world(trading, memory, rnd.market_open, bots)
        if once:
            break
        if STOP.wait(CHECK_EVERY_SECONDS):   # wakes early when "Stop Goldmire" is chosen
            break


if __name__ == "__main__":
    main()
    sys.exit(3 if RESTART.is_set() else 0)   # 3 tells 3_run_bot.bat to start Goldmire again
