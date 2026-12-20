#!/usr/bin/env python3
"""
Builds docs/index.html (the Agon dashboard) from Propr's real trade data + the bot's own logs.

Usage:  python dashboard.py live    (bot files: state.json, journal.csv, equity.csv)
        python dashboard.py dry     (bot files: *_dry versions)

Reads the same settings as the bot from the environment (.env or GitHub workflow env).
Trade P&L, fees, entries and exits come from Propr's API (closed positions + executions).
The bot's journal only adds what Propr can't know: the stop level (for R) and why a trade was closed.
"""
import csv
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from ema_flip_bot import BETA_URL, HERE, Propr, cfg, load_env

GREEK = {"Alpha": "Α", "Beta": "Β", "Gamma": "Γ", "Delta": "Δ", "Epsilon": "Ε", "Zeta": "Ζ", "Eta": "Η", "Theta": "Θ"}
PROPR_DAY_LIMIT = 3.0    # Propr's own rules (static drawdown, from the start balance)
PROPR_TOTAL_LIMIT = 5.0
TEMPLATE = HERE / "dashboard_template.html"
OUT = HERE / "docs" / "index.html"


# ---------------------------------------------------------------- helpers
def read_csv(path):
    if not path.exists():
        return []
    with path.open(newline="") as f:
        return list(csv.DictReader(f))


def t_utc(s):
    """Bot timestamps: 'YYYY-MM-DD HH:MM:SS' in UTC -> epoch seconds."""
    return int(datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp())


def t_iso(s):
    """Propr timestamps: ISO 8601 with Z -> epoch seconds."""
    return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())


def num(s):
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def fetch_all(api, path, params):
    """Page through a Propr list endpoint until it returns nothing."""
    out, offset = [], 0
    while True:
        batch = api.req("GET", path, params={**params, "limit": 50, "offset": offset}).get("data", [])
        if not batch:
            return out
        out += batch
        offset += len(batch)


# ---------------------------------------------------------------- Propr data
def propr_trades(api, coins, journal):
    """Closed positions with real P&L, entry/exit from executions, R and exit reason from the bot journal."""
    closed = []
    for status in ("closed", "liquidated"):
        closed += fetch_all(api, api.acct("/positions"), {"status": status})
    closed = [p for p in closed if p.get("base") in coins and p.get("closedAt")]

    fills = {}
    for coin in coins:
        for tr in fetch_all(api, api.acct("/trades"), {"base": coin}):
            fills.setdefault(tr["positionId"], []).append(tr)

    opens = [r for r in journal if r["action"] == "open"]
    exits = [r for r in journal if r["action"].startswith(("close", "stopped"))]

    out = []
    for p in closed:
        coin, side = p["base"], p["positionSide"]
        opened, closed_at = t_iso(p["createdAt"]), t_iso(p["closedAt"])
        f = fills.get(p["positionId"], [])
        ins = [x for x in f if x["type"] in ("open", "increase")]
        outs = [x for x in f if x["type"] in ("reduce", "close", "liquidation", "flip")]
        qty = sum(float(x["quantity"]) for x in ins) or None
        entry = num(p["entryPrice"])
        exit_ = (sum(float(x["price"]) * float(x["quantity"]) for x in outs) / sum(float(x["quantity"]) for x in outs)) if outs else None
        gross = float(p["realizedPnl"])            # Propr: realized P&L before fees
        fees = float(p["cumulativeTradingFees"])
        funding = float(p.get("cumulativeFunding") or 0)
        net = gross - fees

        # stop level from the bot's open entry closest in time -> R multiple
        o = min((r for r in opens if r["coin"] == coin and abs(t_utc(r["utc"]) - opened) < 5400),
                key=lambda r: abs(t_utc(r["utc"]) - opened), default=None)
        stop = num(o["stop"]) if o else None
        r_mult = net / (qty * abs(entry - stop)) if qty and stop and entry and stop != entry else None

        # why it closed: first bot exit entry for this coin at/after the close (stop hits are noticed next run)
        e = min((r for r in exits if r["coin"] == coin and -600 <= t_utc(r["utc"]) - closed_at <= 7200),
                key=lambda r: t_utc(r["utc"]) - closed_at, default=None)
        if p["status"] == "liquidated":
            reason = "liquidated"
        elif e is None:
            reason = "–"
        elif e["action"].startswith("stopped"):
            reason = "stop"
        else:
            reason = e["action"][e["action"].find("(") + 1:-1]

        out.append(dict(opened=opened, closed=closed_at, coin=coin, side=side, qty=qty, entry=entry, exit=exit_,
                        gross=round(gross, 2), fees=round(fees, 2), funding=round(funding, 2), net=round(net, 2),
                        r=round(r_mult, 3) if r_mult is not None else None, reason=reason))
    return sorted(out, key=lambda x: x["closed"])


def propr_open(api, coins, state, journal):
    out = []
    for coin in coins:
        for p in api.positions(coin):
            s = state.get("coins", {}).get(coin, {})
            o = [r for r in journal if r["coin"] == coin and r["action"] == "open"]
            out.append(dict(coin=coin, side=p["positionSide"], qty=p["quantity"], entry=num(p["entryPrice"]),
                            mark=num(p.get("markPrice")), upnl=num(p.get("unrealizedPnl")), stop=num(s.get("stop")),
                            opened=t_utc(o[-1]["utc"]) if o else None))
    return out


def propr_attempt(api, account):
    for a in api.attempts():
        if a.get("accountId") == account:
            return dict(status=a.get("status"), failure=a.get("failureReason"))
    return None


# ---------------------------------------------------------------- equity-based numbers
def equity_numbers(eq_rows, init):
    if not eq_rows:
        return [], [], None, None, None
    pts = [(t_utc(r["utc"]), float(r["equity"])) for r in eq_rows]

    # daily P&L: each UTC day's last equity vs the previous day's last (first day: vs its first point)
    days = {}
    for t, e in pts:
        d = datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d")
        days.setdefault(d, []).append(e)
    daily, prev = [], pts[0][1]
    for d, vals in days.items():
        daily.append(dict(date=d, pnl=round(vals[-1] - prev, 2), pct=round((vals[-1] - prev) / init * 100, 3)))
        prev = vals[-1]

    eq = pts[-1][1]
    day_start = days[max(days)][0]  # bot's rule: first snapshot of the UTC day
    balance = dict(equity=eq, today_pnl=round(eq - day_start, 2), today_pct=round((eq - day_start) / init * 100, 3),
                   total_pnl=round(eq - init, 2), total_pct=round((eq - init) / init * 100, 3))
    meters = dict(today_loss=max(0.0, (day_start - eq) / init * 100), total_loss=max(0.0, (init - eq) / init * 100),
                  gain=max(0.0, (eq - init) / init * 100))
    peak, max_dd = pts[0][1], 0.0
    for _, e in pts:
        peak = max(peak, e)
        max_dd = max(max_dd, (peak - e) / init * 100)
    return [[t, e] for t, e in pts], daily, balance, meters, round(max_dd, 3)


def trade_stats(trades):
    if not trades:
        return None
    wins = [t["net"] for t in trades if t["net"] > 0]
    losses = [-t["net"] for t in trades if t["net"] <= 0]
    rs = [t["r"] for t in trades if t["r"] is not None]
    return dict(count=len(trades), net=round(sum(t["net"] for t in trades), 2),
                win_rate=len(wins) / len(trades) * 100,
                profit_factor=round(sum(wins) / sum(losses), 3) if sum(losses) else None,
                avg_r=round(sum(rs) / len(rs), 3) if rs else None,
                fees=round(sum(t["fees"] for t in trades), 2),
                longs=sum(t["side"] == "long" for t in trades), shorts=sum(t["side"] == "short" for t in trades))


# ---------------------------------------------------------------- build
def build(mode):
    load_env(HERE / ".env")
    tag = "" if mode == "live" else "_dry"
    init = cfg("INITIAL_BALANCE", cast=float)
    coins = [c.strip().upper() for c in cfg("COINS", "BTC,ETH,SOL").split(",") if c.strip()]
    url = cfg("PROPR_API_URL", BETA_URL)
    account = os.getenv("PROPR_ACCOUNT_ID", "")

    journal = read_csv(HERE / f"journal{tag}.csv")
    state_path = HERE / f"state{tag}.json"
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    equity, daily, balance, meters, max_dd = equity_numbers(read_csv(HERE / f"equity{tag}.csv"), init)

    trades, open_pos, attempt = [], [], None
    if account:
        api = Propr(cfg("PROPR_API_KEY"), url, account, dry=True)  # dashboard only reads
        trades = propr_trades(api, coins, journal)
        open_pos = propr_open(api, coins, state, journal)
        attempt = propr_attempt(api, account)

    status = dict(state="halted", reason=state["halted"]) if state.get("halted") else \
        dict(state="day_stop", reason=None) if state.get("day_blocked") else dict(state="running", reason=None)
    activity = [dict(t=t_utc(r["utc"]), coin=r["coin"], action=r["action"],
                     side=r["side"] if r["side"] in ("long", "short") else "", price=num(r["price"]))
                for r in journal[-60:]][::-1]

    contender = cfg("CONTENDER")
    if contender not in GREEK:
        sys.exit(f"CONTENDER must be one of {list(GREEK)}")
    data = dict(
        generated=int(time.time()), mode=mode,
        contender=dict(name=contender, letter=GREEK[contender], strategy=cfg("STRATEGY")), env="Demo" if "beta" in url else "Real account", coins=coins,
        cfg=dict(init=init, target=cfg("TARGET_PCT", cast=float), risk=cfg("RISK_PCT", "0.3", float),
                 day_guard=cfg("DAY_GUARD_PCT", "2.0", float), total_guard=cfg("TOTAL_GUARD_PCT", "4.0", float),
                 propr_day=PROPR_DAY_LIMIT, propr_total=PROPR_TOTAL_LIMIT),
        status=status, propr=attempt, balance=balance, meters=meters, max_dd=max_dd,
        equity=equity, daily=daily, stats=trade_stats(trades), trades=trades, open=open_pos, activity=activity)

    html = TEMPLATE.read_text(encoding="utf-8")
    if "/*__DATA__*/null" not in html:
        sys.exit("Template is missing the /*__DATA__*/null placeholder")
    payload = json.dumps(data, separators=(",", ":")).replace("</", "<\\/")
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(html.replace("/*__DATA__*/null", payload), encoding="utf-8")
    print(f"Dashboard built ({mode}): {len(trades)} closed trades, {len(open_pos)} open, {len(equity)} equity points")


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "live"
    if mode not in ("live", "dry"):
        sys.exit("Usage: python dashboard.py live|dry")
    build(mode)
