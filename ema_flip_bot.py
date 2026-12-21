#!/usr/bin/env python3
"""
EMA 20/50 flip (1h) bot for Propr - same frozen rules as the backtest.

Rules (per coin): on a CLOSED 1h candle, EMA20 crosses EMA50 -> market entry in that direction
(reversing any opposite position). Stop = 2 x ATR(14, 1h) from the fill, placed on Propr as a
stop_market order. No take profit: exit at the stop or the next opposite cross.

Runs ONE pass and exits. Schedule it every hour at minute 1 (cron / Task Scheduler, see README).
Only dependency: requests.   Status: unproven strategy (t ~ 1). Forward / demo testing only.

Usage:
  python ema_flip_bot.py --list-accounts     # connection test + find your accountId
  python ema_flip_bot.py --dry-run           # does everything except sending orders
  python ema_flip_bot.py                     # live pass (on whatever PROPR_API_URL points to)
"""
import argparse
import csv
import json
import math
import os
import secrets
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

HERE = Path(__file__).resolve().parent
HL_URL = "https://api.hyperliquid.xyz/info"
BETA_URL = "https://api.beta.propr.xyz/v1"

# frozen strategy parameters (same as the backtest, do not tune)
FAST, SLOW, ATR_LEN, ATR_MULT = 20, 50, 14, 2.0

# Propr minimum quantity = quantity step (from Propr docs). Add coins here only with their step.
QTY_STEP = {"BTC": 0.001, "ETH": 0.01, "SOL": 0.1, "XRP": 1, "DOGE": 1, "AVAX": 0.1, "LINK": 0.1}
# Hyperliquid size decimals, used for the price precision rule (max 6 - szDecimals decimals)
SZ_DECIMALS = {"BTC": 5, "ETH": 4, "SOL": 2, "XRP": 0, "DOGE": 0, "AVAX": 2, "LINK": 1}


# ---------------------------------------------------------------- config
def load_env(path):
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def cfg(name, default=None, cast=str):
    v = os.getenv(name) or default  # empty env var (e.g. unset GitHub variable) -> default
    if v is None or v == "":
        sys.exit(f"Missing setting {name} in .env")
    return cast(v)


# ---------------------------------------------------------------- utils
def now_ms():
    return int(time.time() * 1000)


def utc_now():
    return f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S}"


def log(msg):
    print(f"{utc_now()}Z  {msg}", flush=True)


_CROCK = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def ulid():
    n = (now_ms() << 80) | int.from_bytes(secrets.token_bytes(10), "big")
    return "".join(_CROCK[(n >> (5 * i)) & 31] for i in reversed(range(26)))


def fmt_qty(qty, coin):
    step = QTY_STEP[coin]
    q = math.floor(qty / step + 1e-9) * step
    dec = max(0, -int(math.floor(math.log10(step))))
    return f"{q:.{dec}f}", q


def fmt_price(p, coin):
    """Hyperliquid rule: max 5 significant figures and max (6 - szDecimals) decimals."""
    mag = int(math.floor(math.log10(abs(p))))
    dec = min(4 - mag, 6 - SZ_DECIMALS.get(coin, 2))
    if dec <= 0:
        return str(int(round(p, dec)))
    return f"{round(p, dec):.{dec}f}"


# ---------------------------------------------------------------- market data (Hyperliquid = Propr's price source)
def candles_1h(coin, hours=1000):
    end = now_ms()
    r = requests.post(HL_URL, json={"type": "candleSnapshot", "req": {
        "coin": coin, "interval": "1h", "startTime": end - hours * 3_600_000, "endTime": end}}, timeout=20)
    r.raise_for_status()
    rows = [dict(t=int(c["t"]), T=int(c["T"]), o=float(c["o"]), h=float(c["h"]), l=float(c["l"]),
                 c=float(c["c"])) for c in r.json()]
    rows = [x for x in rows if x["T"] < end]  # closed candles only
    rows.sort(key=lambda x: x["t"])
    return rows


def last_cross(rows):
    """Most recent EMA20/50 cross on closed candles -> dict(time_ms, dir, atr, close) or None."""
    if len(rows) < SLOW + ATR_LEN + 2:
        return None
    aF, aS = 2 / (FAST + 1), 2 / (SLOW + 1)
    ef, es, atr, trs = [], [], [], []
    for i, x in enumerate(rows):
        c = x["c"]
        ef.append(c if i == 0 else aF * c + (1 - aF) * ef[-1])
        es.append(c if i == 0 else aS * c + (1 - aS) * es[-1])
        pc = rows[i - 1]["c"] if i else c
        trs.append(max(x["h"] - x["l"], abs(x["h"] - pc), abs(x["l"] - pc)))
        atr.append(sum(trs[-ATR_LEN:]) / ATR_LEN if len(trs) >= ATR_LEN else None)
    for i in range(len(rows) - 1, SLOW, -1):
        up = ef[i] > es[i] and ef[i - 1] <= es[i - 1]
        dn = ef[i] < es[i] and ef[i - 1] >= es[i - 1]
        if (up or dn) and atr[i]:
            return dict(time_ms=rows[i]["T"] + 1, dir=1 if up else -1, atr=atr[i], close=rows[i]["c"])
    return None


# ---------------------------------------------------------------- Propr API
class ProprError(Exception):
    def __init__(self, status, text):
        super().__init__(f"HTTP {status}: {text}")
        self.status = status


class Propr:
    def __init__(self, key, url, account, dry):
        self.url, self.account, self.dry = url.rstrip("/"), account, dry
        self.s = requests.Session()
        self.s.headers.update({"X-API-Key": key, "Content-Type": "application/json"})

    def req(self, method, path, params=None, body=None):
        r = self.s.request(method, self.url + path, params=params, json=body, timeout=20)
        if r.status_code == 429:
            time.sleep(2)
            r = self.s.request(method, self.url + path, params=params, json=body, timeout=20)
        if r.status_code >= 400:
            raise ProprError(r.status_code, r.text[:300])
        return r.json() if r.text else {}

    def acct(self, suffix=""):
        return f"/accounts/{self.account}{suffix}"

    def attempts(self, status=None):
        p = {"limit": 50, **({"status": status} if status else {})}
        return self.req("GET", "/challenge-attempts", params=p).get("data", [])

    def equity(self):
        a = self.req("GET", self.acct())
        a = a.get("data", a)
        return float(a["balance"]) + float(a.get("totalUnrealizedPnl") or 0) + float(a.get("isolatedPositionMargin") or 0)

    def positions(self, coin):
        d = self.req("GET", self.acct("/positions"), params={"base": coin, "status": "open", "limit": 20}).get("data", [])
        return [p for p in d if float(p.get("quantity") or 0) > 0]

    def position_orders(self, position_id):
        """Every still-active order attached to a position. No status filter: a stop waiting to trigger
        isn't reported as status 'open', so we drop only the finished states instead."""
        if not position_id:
            return []
        d = self.req("GET", self.acct("/orders"), params={"positionId": position_id, "limit": 50}).get("data", [])
        return [o for o in d if o.get("positionId") == position_id
                and o.get("status") not in ("filled", "cancelled", "rejected", "expired")]

    def cancel(self, order_id):
        if self.dry:
            return log(f"    [dry-run] cancel {order_id}")
        try:
            self.req("POST", self.acct(f"/orders/{order_id}/cancel"))
        except ProprError as e:
            if e.status != 400:  # 400 = already filled / cancelled
                raise

    def place(self, coin, typ, side, pos_side, qty, trigger=None, reduce=False, close=False, position_id=None):
        o = {"accountId": self.account, "intentId": ulid(), "exchange": "hyperliquid", "type": typ,
             "side": side, "positionSide": pos_side, "productType": "perp",
             "timeInForce": "IOC" if typ == "market" else "GTC", "asset": coin, "base": coin,
             "quote": "USDC", "quantity": qty, "reduceOnly": reduce, "closePosition": close}
        if trigger is not None:
            o["triggerPrice"] = trigger
        if position_id:
            o["positionId"] = position_id
        if self.dry:
            log(f"    [dry-run] {typ} {side} {pos_side} {coin} qty {qty}" + (f" trigger {trigger}" if trigger else ""))
            return [{"orderId": "dry", "status": "dry"}]
        return self.req("POST", self.acct("/orders"), body={"orders": [o]}).get("data", [])

    def max_leverage(self, coin):
        lim = self.req("GET", "/leverage-limits/effective")
        return int(lim.get("overrides", {}).get(coin, lim.get("defaultMax", 1)))

    def set_leverage(self, coin, lev):
        if self.dry:
            return log(f"    [dry-run] set {coin} leverage {lev}x cross")
        mc = self.req("GET", self.acct(f"/margin-config/{coin}"))
        mc = mc.get("data", mc)
        self.req("PUT", self.acct(f"/margin-config/{mc['configId']}"),
                 body={"exchange": "hyperliquid", "asset": coin, "marginMode": "cross", "leverage": lev})


# ---------------------------------------------------------------- bot
class Bot:
    def __init__(self, api, coins, risk_pct, init_bal, day_pct, total_pct, target_pct, max_age_h, dry):
        self.api, self.coins, self.dry = api, coins, dry
        self.risk_pct, self.init = risk_pct, init_bal
        self.day_pct, self.total_pct, self.target_pct = day_pct, total_pct, target_pct
        self.max_age_ms = max_age_h * 3_600_000
        tag = "_dry" if dry else ""
        self.state_path = HERE / f"state{tag}.json"
        self.journal = HERE / f"journal{tag}.csv"
        self.equity_log = HERE / f"equity{tag}.csv"
        self.st = json.loads(self.state_path.read_text()) if self.state_path.exists() else \
            {"coins": {}, "day": None, "day_start": None, "halted": None, "day_blocked": False, "leverage": {}}

    def save(self):
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.st, indent=2))
        tmp.replace(self.state_path)

    def append_csv(self, path, header, row):
        new = not path.exists()
        with path.open("a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(header)
            w.writerow(row)

    def note(self, coin, action, side="", qty="", price="", stop="", eq=""):
        self.append_csv(self.journal, ["utc", "coin", "action", "side", "qty", "price", "stop", "equity"],
                        [utc_now(), coin, action, side, qty, price, stop, eq])

    def wait_position(self, coin, want_side, tries=10):
        for _ in range(tries):
            ps = self.api.positions(coin)
            side = {"long": 1, "short": -1}
            if want_side == 0 and not ps:
                return None
            for p in ps:
                if side[p["positionSide"]] == want_side:
                    return p
            time.sleep(1)
        return "timeout"

    def close(self, coin, reason):
        for p in self.api.positions(coin):
            for o in self.api.position_orders(p["positionId"]):
                self.api.cancel(o["orderId"])
            close_side = "sell" if p["positionSide"] == "long" else "buy"
            self.api.place(coin, "market", close_side, p["positionSide"], p["quantity"], reduce=True, close=True)
            log(f"  {coin}: closed {p['positionSide']} {p['quantity']} ({reason})")
            self.note(coin, f"close ({reason})", p["positionSide"], p["quantity"], p.get("markPrice", ""))
        if not self.dry and self.wait_position(coin, 0) == "timeout":
            log(f"  {coin}: WARNING position still open after close, check Propr manually")
        self.st["coins"].setdefault(coin, {})["side"] = 0
        self.save()

    def close_all(self, reason):
        for coin in self.coins:
            if self.st["coins"].get(coin, {}).get("side"):
                self.close(coin, reason)

    def guards(self, eq):
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self.st["day"] != today:
            self.st.update(day=today, day_start=eq, day_blocked=False)
        if self.st["halted"]:
            log(f"HALTED ({self.st['halted']}). Delete the state file only if you really want to restart.")
            return False
        if eq >= self.init * (1 + self.target_pct / 100):
            self.close_all("target reached")
            self.st["halted"] = "target reached"
        elif eq <= self.init * (1 - self.total_pct / 100):
            self.close_all("total guard")
            self.st["halted"] = "total guard"
        elif eq <= self.st["day_start"] - self.init * self.day_pct / 100 and not self.st["day_blocked"]:
            self.close_all("daily guard")
            self.st["day_blocked"] = True
        self.save()
        if self.st["halted"]:
            log(f"HALTED: {self.st['halted']} (equity {eq:.2f})")
            return False
        return True

    def ensure_stop(self, coin, cs, pos):
        stops = [o for o in self.api.position_orders(pos["positionId"]) if o.get("type") == "stop_market"]
        if len(stops) > 1 and not self.dry:
            for o in stops[1:]:
                self.api.cancel(o["orderId"])
            log(f"  {coin}: removed {len(stops) - 1} duplicate stop order(s), kept one (status {stops[0].get('status')})")
        if stops or self.dry:
            return
        close_side = "sell" if cs["side"] == 1 else "buy"
        log(f"  {coin}: stop order missing, placing it again at {cs['stop']}")
        self.api.place(coin, "stop_market", close_side, pos["positionSide"], pos["quantity"],
                       trigger=cs["stop"], reduce=True, position_id=pos["positionId"])

    def open(self, coin, cs, d, sig, eq):
        sd = ATR_MULT * sig["atr"]
        price = sig["close"]
        lev = self.st["leverage"].get(coin)
        if not lev:
            lev = self.api.max_leverage(coin)
            self.api.set_leverage(coin, lev)
            if not self.dry:
                self.st["leverage"][coin] = lev
        qty = min(eq * self.risk_pct / 100 / sd, eq * lev * 0.9 / price)
        qty_s, qty_f = fmt_qty(qty, coin)
        if qty_f <= 0:
            log(f"  {coin}: size {qty:.6f} below Propr minimum {QTY_STEP[coin]}, skipping")
            return
        side, pside = ("buy", "long") if d == 1 else ("sell", "short")
        self.api.place(coin, "market", side, pside, qty_s)
        if self.dry:
            stop = fmt_price(price - d * sd, coin)
            log(f"  {coin}: would open {pside} {qty_s} near {price}, stop {stop}, risk ~${qty_f * sd:.2f}")
            self.note(coin, "would open (dry)", pside, qty_s, price, stop, f"{eq:.2f}")
            return
        pos = self.wait_position(coin, d)
        if pos in (None, "timeout"):
            log(f"  {coin}: ERROR entry not visible on Propr after 10s, check manually")
            return
        entry = float(pos["entryPrice"])
        stop = fmt_price(entry - d * sd, coin)
        try:
            self.api.place(coin, "stop_market", "sell" if d == 1 else "buy", pside, pos["quantity"],
                           trigger=stop, reduce=True, position_id=pos["positionId"])
        except Exception as e:
            log(f"  {coin}: STOP ORDER FAILED ({e}), closing the position to stay protected")
            self.close(coin, "stop order failed")
            return
        cs.update(side=d, stop=stop, entry=entry, qty=pos["quantity"], position_id=pos["positionId"])
        self.save()
        log(f"  {coin}: OPENED {pside} {pos['quantity']} @ {entry}, stop {stop}, risk ~${float(pos['quantity']) * sd:.2f}")
        self.note(coin, "open", pside, pos["quantity"], entry, stop, f"{eq:.2f}")

    def run_coin(self, coin, can_enter, eq):
        cs = self.st["coins"].setdefault(coin, {"side": 0, "last_signal": 0})
        side_map = {"long": 1, "short": -1}
        ps = self.api.positions(coin)
        if len(ps) > 1:
            log(f"  {coin}: more than one open position, not touching this coin. Fix it manually.")
            return
        real = side_map[ps[0]["positionSide"]] if ps else 0

        # reconcile what we think with what Propr says
        if cs["side"] and not real:
            log(f"  {coin}: position gone (stop hit or closed by hand). Now flat until the next cross.")
            # exit price logged as the stop level (stop_market may slip a little)
            self.note(coin, "stopped/closed outside bot", "long" if cs["side"] == 1 else "short",
                      cs.get("qty", ""), cs.get("stop", ""), cs.get("stop", ""), f"{eq:.2f}")
            for o in self.api.position_orders(cs.get("position_id")):
                self.api.cancel(o["orderId"])
            cs["side"] = 0
            self.save()
        elif real and cs["side"] != real:
            log(f"  {coin}: there is a {ps[0]['positionSide']} position the bot did not open. Not touching {coin}.")
            return
        elif real:
            self.ensure_stop(coin, cs, ps[0])

        sig = last_cross(candles_1h(coin))
        if not sig or sig["time_ms"] <= cs.get("last_signal", 0):
            log(f"  {coin}: no new signal (holding {['short', 'flat', 'long'][cs['side'] + 1]})")
            return
        cs["last_signal"] = sig["time_ms"]
        self.save()
        age_ms = now_ms() - sig["time_ms"]
        d = sig["dir"]
        label = "LONG" if d == 1 else "SHORT"
        if age_ms > self.max_age_ms:
            log(f"  {coin}: last cross ({label}) was {age_ms / 3_600_000:.1f}h ago, too old to enter. Waiting for the next one.")
            return
        log(f"  {coin}: NEW {label} cross on the candle closed {age_ms / 3_600_000:.1f}h ago")
        if cs["side"] == -d:
            self.close(coin, "opposite cross")
        if not can_enter:
            log(f"  {coin}: guard active, no new entry")
            return
        if cs["side"] == d:
            return
        self.open(coin, cs, d, sig, eq)

    def run(self):
        eq = self.api.equity()
        # one equity snapshot per run: this is the forward-test P&L curve
        self.append_csv(self.equity_log, ["utc", "equity", "return_pct"],
                        [utc_now(), f"{eq:.2f}", f"{(eq / self.init - 1) * 100:.3f}"])
        log(f"Equity {eq:.2f} (start {self.init:.0f}, day start {self.st.get('day_start') or eq:.2f})")
        if not self.guards(eq) and self.st["halted"]:
            return
        can_enter = not self.st["day_blocked"]
        for coin in self.coins:
            try:
                self.run_coin(coin, can_enter, eq)
            except Exception as e:
                log(f"  {coin}: ERROR {e}. Will retry next run.")


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="no orders, separate state file")
    ap.add_argument("--list-accounts", action="store_true")
    a = ap.parse_args()
    load_env(HERE / ".env")

    url = cfg("PROPR_API_URL", BETA_URL)
    env = "BETA (demo)" if "beta" in url else "LIVE"
    api = Propr(cfg("PROPR_API_KEY"), url, os.getenv("PROPR_ACCOUNT_ID", ""), a.dry_run)
    health = api.req("GET", "/health/services")
    if health.get("core") != "OK":
        sys.exit(f"Propr not healthy: {health}")

    if a.list_accounts:
        print(f"Environment: {env}  ({url})  - connection OK")
        for t in api.attempts():
            print(f"  status {t.get('status'):7s} | accountId {t.get('accountId')} | attempt {t.get('attemptId') or t.get('id')}"
                  f" | {t.get('challengeName') or t.get('challengeId', '')}")
        return

    lock = HERE / "bot.lock"
    if lock.exists() and time.time() - lock.stat().st_mtime < 50 * 60:
        sys.exit("Another run is in progress (bot.lock). Exiting.")
    lock.write_text(str(os.getpid()))
    try:
        account = cfg("PROPR_ACCOUNT_ID")
        active = {t.get("accountId") for t in api.attempts("active")}
        if account not in active:
            sys.exit(f"Account {account} is not an active challenge on {env}. Refusing to trade.")
        coins = [c.strip().upper() for c in cfg("COINS", "BTC,ETH,SOL").split(",") if c.strip()]
        for c in coins:
            if c not in QTY_STEP:
                sys.exit(f"Unknown coin {c}. Add its quantity step to QTY_STEP first.")
        log(f"=== Agon | contender {os.getenv('CONTENDER', '?')} (EMA flip) | {env}{' | DRY RUN' if a.dry_run else ''} | account {account} | {', '.join(coins)} ===")
        Bot(api, coins,
            risk_pct=cfg("RISK_PCT", "0.3", float),
            init_bal=cfg("INITIAL_BALANCE", cast=float),
            day_pct=cfg("DAY_GUARD_PCT", "2.0", float),
            total_pct=cfg("TOTAL_GUARD_PCT", "4.0", float),
            target_pct=cfg("TARGET_PCT", cast=float),
            max_age_h=cfg("MAX_SIGNAL_AGE_HOURS", "2", float),
            dry=a.dry_run).run()
    finally:
        lock.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
