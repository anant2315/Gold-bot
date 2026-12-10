"""
Gold (XAUUSD) Telegram Signal Bot
- 4 strategies: Breakout, Sweep, Pullback, Crossover
- Signal milte hi Telegram par message bhejta hai
- Khud trade NAHI karta. Trade aap MT5 me khud lete ho.
- Sab time UTC me hain. (Broker server time = UTC+2 maana gaya hai)
"""
import os
import sys
import json
import time
import subprocess
import requests
import pandas as pd

# ===================== SETTINGS =====================
SYMBOLS = ["XAUUSD=X", "GC=F"]     # pehle spot gold, fail ho to futures
LOT = 0.02                         # sirf risk $ dikhane ke liye
OZ_PER_LOT = 100                   # 1 lot gold = 100 oz
SL_ATR_MULT = 1.5
RR = 2.0
MIN_ATR = 1.5                      # bahut sust market me signal nahi
SESSION_START, SESSION_END = 5, 19         # UTC (broker 7-21)
LONDON_START, LONDON_END = 6, 10           # UTC (broker 8-12)
ASIAN_BEFORE_MIDNIGHT_H = 2                # Asian range 22:00 UTC se
ASIAN_END_H = 5                            # ... 05:00 UTC tak
BREAK_BUFFER = 0.2
SWEEP_LOOKBACK = 20
NEWS_BLOCKS = [("13:25", "13:50")]         # UTC (broker 15:25-15:50)
MIN_GAP_MIN = 60                           # 2 signals ke beech gap (minute)
HEARTBEAT_UTC_HOUR = 3                     # roz ek "bot zinda hai" msg
STATE_FILE = "state.json"
IST = "Asia/Kolkata"
# ====================================================


def fetch(symbol, interval, rng):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
    r = requests.get(url, params={"interval": interval, "range": rng},
                     headers={"User-Agent": "Mozilla/5.0"}, timeout=25)
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    df = pd.DataFrame(
        {"open": q["open"], "high": q["high"], "low": q["low"], "close": q["close"]},
        index=pd.to_datetime(res["timestamp"], unit="s", utc=True),
    )
    return df.dropna()


def closed_only(df, minutes, now):
    """Aakhri adhuri candle hata do."""
    if len(df) and df.index[-1] + pd.Timedelta(minutes=minutes) > now:
        return df.iloc[:-1]
    return df


def ema(s, n):
    return s.ewm(span=n, adjust=False).mean()


def rsi(s, n=14):
    d = s.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    rs = up / dn.replace(0, 1e-9)
    return 100 - 100 / (1 + rs)


def atr(df, n=14):
    pc = df["close"].shift(1)
    tr = pd.concat([df["high"] - df["low"],
                    (df["high"] - pc).abs(),
                    (df["low"] - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False).mean()


def default_sltp(d, a, entry):
    dist = a * SL_ATR_MULT
    if d > 0:
        return entry - dist, entry + dist * RR
    return entry + dist, entry - dist * RR


# ---------------- Strategies ----------------
def sig_cross(m15, a, entry):
    c = m15["close"]
    f, s, t, r = ema(c, 20), ema(c, 50), ema(c, 200), rsi(c)
    f1, f2, s1, s2 = f.iloc[-1], f.iloc[-2], s.iloc[-1], s.iloc[-2]
    c1, t1, r1 = c.iloc[-1], t.iloc[-1], r.iloc[-1]
    if f2 <= s2 and f1 > s1 and c1 > t1 and 50 < r1 < 75:
        return (1, *default_sltp(1, a, entry))
    if f2 >= s2 and f1 < s1 and c1 < t1 and 25 < r1 < 50:
        return (-1, *default_sltp(-1, a, entry))
    return (0, 0, 0)


def sig_breakout(m15, a, entry, now, state):
    if not (LONDON_START <= now.hour < LONDON_END):
        return (0, 0, 0)
    if state.get("breakout_day") == str(now.date()):
        return (0, 0, 0)
    day0 = now.normalize()
    a_start = day0 - pd.Timedelta(hours=ASIAN_BEFORE_MIDNIGHT_H)
    a_end = day0 + pd.Timedelta(hours=ASIAN_END_H)
    rng = m15[(m15.index >= a_start) & (m15.index < a_end)]
    if rng.empty:
        return (0, 0, 0)
    hi, lo = rng["high"].max(), rng["low"].min()
    if hi - lo < a:
        return (0, 0, 0)
    c1, c2 = m15["close"].iloc[-1], m15["close"].iloc[-2]
    if c1 > hi + BREAK_BUFFER and c2 <= hi + BREAK_BUFFER:
        sl = lo
        if entry - sl > a * 3:
            sl = entry - a * 3
        return (1, sl, entry + (entry - sl) * RR)
    if c1 < lo - BREAK_BUFFER and c2 >= lo - BREAK_BUFFER:
        sl = hi
        if sl - entry > a * 3:
            sl = entry + a * 3
        return (-1, sl, entry - (sl - entry) * RR)
    return (0, 0, 0)


def sig_pullback(m15, h1, a, entry):
    if len(h1) < 50:
        return (0, 0, 0)
    f, s = ema(h1["close"], 50).iloc[-1], ema(h1["close"], 200).iloc[-1]
    hc = h1["close"].iloc[-1]
    tr = 1 if (f > s and hc > s) else -1 if (f < s and hc < s) else 0
    if tr == 0:
        return (0, 0, 0)
    pb = ema(m15["close"], 21).iloc[-1]
    o, c = m15["open"].iloc[-1], m15["close"].iloc[-1]
    h, l = m15["high"].iloc[-1], m15["low"].iloc[-1]
    if tr > 0 and l <= pb and c > pb and c > o:
        return (1, *default_sltp(1, a, entry))
    if tr < 0 and h >= pb and c < pb and c < o:
        return (-1, *default_sltp(-1, a, entry))
    return (0, 0, 0)


def sig_sweep(m15, a, entry):
    win = m15.iloc[-(SWEEP_LOOKBACK + 1):-1]
    if len(win) < SWEEP_LOOKBACK:
        return (0, 0, 0)
    hh, ll = win["high"].max(), win["low"].min()
    o, c = m15["open"].iloc[-1], m15["close"].iloc[-1]
    h, l = m15["high"].iloc[-1], m15["low"].iloc[-1]
    if l < ll and c > ll and c > o:
        sl = l - a * 0.2
        return (1, sl, entry + (entry - sl) * RR)
    if h > hh and c < hh and c < o:
        sl = h + a * 0.2
        return (-1, sl, entry - (sl - entry) * RR)
    return (0, 0, 0)


def htf_trend(h4):
    if len(h4) < 5:
        return 0
    m = ema(h4["close"], 200).iloc[-1]
    return 1 if h4["close"].iloc[-1] > m else -1


def in_news(now):
    cur = now.hour * 60 + now.minute
    for s, e in NEWS_BLOCKS:
        sh, sm = map(int, s.split(":"))
        eh, em = map(int, e.split(":"))
        if sh * 60 + sm <= cur <= eh * 60 + em:
            return True
    return False


def compute(m15, h1, h4, entry, now, state):
    """Return dict ya None."""
    a = atr(m15).iloc[-1]
    if pd.isna(a) or a < MIN_ATR:
        return None
    order = [
        ("London Breakout", lambda: sig_breakout(m15, a, entry, now, state)),
        ("Liquidity Sweep", lambda: sig_sweep(m15, a, entry)),
        ("EMA Pullback", lambda: sig_pullback(m15, h1, a, entry)),
        ("EMA Crossover", lambda: sig_cross(m15, a, entry)),
    ]
    for name, fn in order:
        d, sl, tp = fn()
        if d == 0:
            continue
        if name != "Liquidity Sweep":
            h = htf_trend(h4)
            if h != 0 and h != d:
                continue
        return {"dir": d, "name": name, "sl": sl, "tp": tp, "atr": a}
    return None


# ---------------- Telegram ----------------
def tg(text):
    token = os.environ.get("TELEGRAM_TOKEN", "")
    chat = os.environ.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat:
        print("TELEGRAM secrets missing:\n", text)
        return False
    r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                      data={"chat_id": chat, "text": text}, timeout=25)
    print("Telegram:", r.status_code, r.text[:200])
    return r.ok


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(st):
    with open(STATE_FILE, "w") as f:
        json.dump(st, f)


def build_msg(sig, entry, candle_time):
    side = "BUY" if sig["dir"] > 0 else "SELL"
    icon = "🟢" if sig["dir"] > 0 else "🔴"
    sl, tp = sig["sl"], sig["tp"]
    risk = abs(entry - sl) * OZ_PER_LOT * LOT
    reward = abs(tp - entry) * OZ_PER_LOT * LOT
    ist = candle_time.tz_convert(IST).strftime("%d %b %H:%M")
    return (
        f"{icon} GOLD {side}  ({sig['name']})\n"
        f"Entry: {entry:.2f}\n"
        f"SL: {sl:.2f}  ({abs(entry - sl):.1f} $ door)\n"
        f"TP: {tp:.2f}  ({abs(tp - entry):.1f} $ door)\n"
        f"Lot {LOT} | Risk ~${risk:.1f} | Reward ~${reward:.1f}\n"
        f"Candle: {ist} IST\n\n"
        f"Entry se pehle MT5 ka live price dekho. Price entry se bahut aage "
        f"nikal gaya ho to trade SKIP karo. SL aur TP ko price ke hisaab se "
        f"entry se utni hi doori par lagao."
    )


def run_once():
    now = pd.Timestamp.now(tz="UTC")

    state = load_state()

    # roz ek heartbeat
    today = str(now.date())
    if now.hour >= HEARTBEAT_UTC_HOUR and state.get("heartbeat_day") != today:
        if tg("✅ Gold bot chalu hai. Signal aate hi yahan message milega."):
            state["heartbeat_day"] = today

    # data
    m15 = h1 = None
    last_err = None
    for sym in SYMBOLS:
        try:
            m15_raw = fetch(sym, "15m", "15d")
            h1_raw = fetch(sym, "1h", "3mo")
            m15, h1 = m15_raw, h1_raw
            break
        except Exception as e:  # noqa
            last_err = e
            print("Fetch fail", sym, e)
    if m15 is None:
        save_state(state)
        raise SystemExit(f"Data nahi mila: {last_err}")

    entry = float(m15["close"].iloc[-1])           # abhi ka price
    m15c = closed_only(m15, 15, now)
    h1c = closed_only(h1, 60, now)
    h4 = h1c.resample("4h").agg({"open": "first", "high": "max",
                                 "low": "min", "close": "last"}).dropna().iloc[:-1]

    if len(m15c) < 60:
        save_state(state)
        return
    candle_open = m15c.index[-1]
    candle_close = candle_open + pd.Timedelta(minutes=15)

    # market band / purana data
    if now - candle_close > pd.Timedelta(minutes=45):
        print("Market band lag raha hai.")
        save_state(state)
        return
    if not (SESSION_START <= now.hour < SESSION_END) or in_news(now):
        print("Session ya news filter.")
        save_state(state)
        return
    if state.get("last_signal_candle") == candle_open.isoformat():
        save_state(state)
        return
    ls = state.get("last_signal_time")
    if ls and now - pd.Timestamp(ls) < pd.Timedelta(minutes=MIN_GAP_MIN):
        save_state(state)
        return

    sig = compute(m15c, h1c, h4, entry, now, state)
    if sig:
        msg = build_msg(sig, entry, candle_open)
        print(msg)
        if tg(msg):
            state["last_signal_candle"] = candle_open.isoformat()
            state["last_signal_time"] = now.isoformat()
            if sig["name"] == "London Breakout":
                state["breakout_day"] = today
    else:
        print("Koi signal nahi.")
    save_state(state)


_last_saved = None


def persist_state():
    """GitHub par state.json commit karo (sirf Actions ke andar)."""
    global _last_saved
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    try:
        with open(STATE_FILE) as f:
            cur = f.read()
    except Exception:
        return
    if cur == _last_saved:
        return
    try:
        subprocess.run(["git", "config", "user.name", "gold-bot"], check=True)
        subprocess.run(["git", "config", "user.email",
                        "gold-bot@users.noreply.github.com"], check=True)
        subprocess.run(["git", "add", STATE_FILE], check=True)
        if subprocess.run(["git", "diff", "--staged", "--quiet"]).returncode != 0:
            subprocess.run(["git", "commit", "-m", "state"], check=True)
            subprocess.run(["git", "push"], check=True)
        _last_saved = cur
    except Exception as e:  # noqa
        print("State push fail:", e)


def main():
    if os.environ.get("TEST_MODE", "").lower() == "true":
        ok = tg("✅ Test message: Gold bot Telegram se connected hai.")
        sys.exit(0 if ok else 1)

    loop_min = float(os.environ.get("LOOP_MINUTES", "0") or 0)
    if loop_min <= 0:
        run_once()
        return

    end = time.time() + loop_min * 60
    while True:
        try:
            run_once()
        except (Exception, SystemExit) as e:  # noqa
            print("Round error:", e)
        persist_state()
        # agla check: har 5 min ke slot ke 1 minute baad (candle band hone ke baad)
        nxt = (int(time.time() // 300) + 1) * 300 + 60
        if nxt >= end:
            break
        time.sleep(max(5, nxt - time.time()))


if __name__ == "__main__":
    main()
