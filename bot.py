"""Arus Forex Tenang — live forex bot for predicted-forex-week-01.

Runs on the entrant's own machine against https://api.predicted.gg
(paper). One invocation is one idempotent cycle (BOT_ONCE=1); a
five-minute stepper drives it across the five forex trading days.

Design, from the scoring function outward
------------------------------------------
Rank is annualized MPPM(gamma=10) over five trading-day splits that end
at 17:00 New York time, paid only above the cash par floor (MPPM > 0);
one liquidation scores the -100 floor. Gamma=10 taxes variance at
roughly 5*sigma^2 per split, and forex majors move only a few tenths of
a percent a day, so the winning shape is small, diversified, steady
exposure that banks each split instead of gambling on one:

- Universe: six liquid USD majors on Massive FX (EUR/USD, GBP/USD,
  AUD/USD, USD/CAD, USD/CHF, USD/JPY). Every pair has a USD side, so
  position value in dollars is exact: qty * price when USD is the
  quote, qty * 1 when USD is the base. No cross-rate guessing.
- Own tape: predicted.gg serves no quotes, so the bot samples the mark
  price of its own open positions every cycle. A tiny $200 seed long in
  each pair bootstraps that tape (and is itself a real, tagged race
  fill); the daily flatten/re-seed rhythm below keeps the tape alive
  and the fill count far above the ten-fill gate.
- Signal: EMA(1h) vs EMA(4h) spread plus 4h return, volatility
  normalized, per pair. Long or short (never both in one pair); flat
  back to seed size when the signal is weak, because cash beats a coin
  flip against the par floor.
- Sizing: volatility-scaled, hard caps everywhere — at most 4% of
  equity per pair, 18% gross, one order at most 20% of equity
  (platform cap 25%). Size never depends on past losses: no martingale.
  At 18% gross with 5% major-currency margin, liquidation is
  structurally out of reach.
- Split discipline: flatten everything 16:30-16:54 New York time each
  trading day, before the 16:55-17:15 rollover pause. That banks the
  split, avoids overnight financing, and removes weekend/holiday gap
  risk (the market is shut Thu 31 Dec 17:00 to Sun 3 Jan 17:00 ET).
  A trading-day loss of -0.20% flattens and sits out the rest of that
  day; a +0.25% day halves targets to protect the split. A position
  that moves 0.35% against its entry is stopped with a 3-hour cooldown.
- Closed-market manners: no orders while the market is shut or in the
  rollover pause; the stepper simply waits for the next open.

Every race order carries client_order_id mf1.<commit8>.<n> with a
monotonic counter persisted in the state file, so the tagged share
stays at 100% by construction. Secrets come from the environment only
(CT_API_KEY); nothing secret is committed.

Env: CT_API_KEY, RACE_COMMIT8, BOT_STATE_PATH, BOT_LOG_PATH, BOT_ONCE.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    from zoneinfo import ZoneInfo

    NEW_YORK = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover - tzdata missing; race is all EST
    NEW_YORK = timezone(timedelta(hours=-5))

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

PAIRS = ["EUR-USD.MASSIVE_FX", "GBP-USD.MASSIVE_FX", "AUD-USD.MASSIVE_FX",
         "USD-CAD.MASSIVE_FX", "USD-CHF.MASSIVE_FX", "USD-JPY.MASSIVE_FX"]

SEED_USD = 200.0             # tape-bootstrap position per pair
PAIR_CAP_FRAC = 0.04         # per-pair target cap, fraction of equity
GROSS_CAP_FRAC = 0.18        # gross exposure cap, fraction of equity
ORDER_CAP_FRAC = 0.20        # single-order cap (platform limit 0.25)
REBALANCE_MIN_USD = 75.0     # ignore smaller gaps to target
STOP_PCT = 0.0035            # per-position adverse-move stop (0.35%)
COOLDOWN_SEC = 3 * 3600      # pair cooldown after a stop
DAY_HALT_PCT = -0.0020       # trading-day loss halt (-0.20%)
DAY_LOCK_PCT = 0.0025        # trading-day gain that halves targets (+0.25%)
SIGNAL_MIN = 0.30            # |score| below this stays at seed size
TAPE_CAP = 900               # marks kept per pair (~3 days at 5 min)
HOLIDAY_CLOSE = datetime(2026, 12, 31, 17, 0)   # ET, naive wall clock
HOLIDAY_OPEN = datetime(2027, 1, 3, 17, 0)      # ET, naive wall clock


def log(msg: str) -> None:
    line = f"{datetime.now(timezone.utc).isoformat()} {msg}"
    print(line, flush=True)
    path = os.environ.get("BOT_LOG_PATH", "")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")


def ny_now() -> datetime:
    """Naive New York wall-clock time (the race clock)."""
    return datetime.now(NEW_YORK).replace(tzinfo=None)


def trading_day_label(et: datetime) -> str:
    """Splits end 17:00 ET, so the label flips seven hours early."""
    return (et + timedelta(hours=7)).strftime("%Y-%m-%d")


def market_state(et: datetime) -> str:
    """'open', 'pause' (rollover), 'flatten' window, or 'closed'."""
    if HOLIDAY_CLOSE <= et < HOLIDAY_OPEN:
        return "closed"
    weekday = et.weekday()  # Mon=0 .. Sun=6
    minutes = et.hour * 60 + et.minute
    if weekday == 5:                       # Saturday
        return "closed"
    if weekday == 6 and minutes < 17 * 60:  # Sunday before the open
        return "closed"
    if weekday == 4 and minutes >= 17 * 60:  # Friday after the close
        return "closed"
    if 16 * 60 + 55 <= minutes < 17 * 60 + 15:
        return "pause"
    if 16 * 60 + 30 <= minutes < 16 * 60 + 55:
        return "flatten"
    return "open"


def unit_value_usd(symbol: str, price: float) -> float:
    """Dollars per one unit of base currency for a USD-sided pair."""
    base, _, quote = symbol.split(".")[0].partition("-")
    if quote == "USD":
        return price
    if base == "USD":
        return 1.0
    raise ValueError(f"{symbol} has no USD side")


class Client:
    """predicted.gg client over curl.

    urllib intermittently drops connections to this API from the
    entrant's machine; curl is proven reliable there. GETs retry on
    transport failure. A POST whose response is lost is ambiguous, so
    it is verified against GET /v1/orders by client_order_id before
    any retry — an order is never blindly resubmitted.
    """

    def __init__(self, api_key: str) -> None:
        self.key = api_key

    def call(self, method: str, path: str, payload: dict | None = None):
        for attempt in range(3):
            cmd = ["curl", "-sS", "-m", "30", "-X", method,
                   "-H", f"Authorization: Bearer {self.key}",
                   "-H", f"User-Agent: {UA}",
                   "-H", "Content-Type: application/json",
                   "-w", "\n%{http_code}"]
            if payload is not None:
                cmd += ["--data-binary", json.dumps(payload)]
            cmd.append(f"{API}{path}")
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True,
                                      timeout=40)
            except (subprocess.TimeoutExpired, OSError) as exc:
                log(f"transport error {method} {path}: {exc!r}")
                proc = None
            if proc is not None and proc.returncode == 0 and proc.stdout.strip():
                body, _, code = proc.stdout.rpartition("\n")
                try:
                    return int(code), json.loads(body or "{}")
                except (ValueError, json.JSONDecodeError):
                    return 0, {"raw": body[:300]}
            if method == "POST" and payload and payload.get("client_order_id"):
                found = self._order_exists(payload["client_order_id"])
                if found is True:
                    log(f"POST {path} response lost but order "
                        f"{payload['client_order_id']} is on the book")
                    return 200, {"verified_existing": True}
                if found is None:
                    return 0, {"raw": "transport failure, existence unknown"}
            time.sleep(2 * (attempt + 1))
        return 0, {"raw": "transport failure after retries"}

    def _order_exists(self, client_order_id: str):
        status, body = self.call("GET", "/v1/orders?limit=50")
        if status != 200:
            return None
        items = body.get("items") or body.get("orders") or []
        return any(o.get("client_order_id") == client_order_id for o in items)


def fnum(value, default=0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def ema(values: list[float], span: int) -> float:
    if not values:
        return 0.0
    alpha = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out = alpha * v + (1.0 - alpha) * out
    return out


def realized_vol(values: list[float]) -> float:
    """Std-dev of per-sample (5-minute) log returns on the recent tape."""
    tail = values[-97:]
    if len(tail) < 8:
        return 0.0004
    rets = [math.log(tail[i] / tail[i - 1]) for i in range(1, len(tail))
            if tail[i] > 0 and tail[i - 1] > 0]
    if len(rets) < 7:
        return 0.0004
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(math.sqrt(var), 1e-6)


def signal_score(values: list[float]) -> float:
    """Trend score in [-1, 1]: EMA spread + 4h return, vol-normalized."""
    if len(values) < 24:            # need ~2h of tape before trusting it
        return 0.0
    fast, slow = ema(values, 12), ema(values, 48)   # 1h vs 4h at 5-min steps
    if slow <= 0:
        return 0.0
    vol = realized_vol(values)
    spread_z = (fast - slow) / slow / (vol * math.sqrt(12))
    lookback = values[-49] if len(values) >= 49 else values[0]
    ret_z = math.log(values[-1] / lookback) / (vol * math.sqrt(48))
    return math.tanh((0.6 * spread_z + 0.4 * ret_z) / 2.0)


class Bot:
    def __init__(self) -> None:
        self.client = Client(os.environ["CT_API_KEY"])
        self.commit8 = os.environ["RACE_COMMIT8"]
        self.state_path = Path(os.environ.get("BOT_STATE_PATH", "bot-state.json"))
        self.state = self._load_state()

    def _load_state(self) -> dict:
        if self.state_path.is_file():
            try:
                return json.loads(self.state_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                log("state file unreadable, starting fresh")
        return {"counter": 0, "history": {}, "cooldown_until": {},
                "day": "", "day_start_equity": 0.0, "halted_day": "",
                "orders_sent": 0, "orders_ok": 0}

    def _save_state(self) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state), encoding="utf-8")
        tmp.replace(self.state_path)

    def _next_tag(self) -> str:
        self.state["counter"] += 1
        return f"mf1.{self.commit8}.{self.state['counter']}"

    def place(self, symbol: str, side: str, notional: float | None = None,
              qty: float | None = None) -> bool:
        """One tagged market order. Returns True when accepted."""
        payload = {"client_order_id": self._next_tag(), "symbol": symbol,
                   "asset_class": "fx", "side": side, "type": "market",
                   "time_in_force": "gtc"}
        if qty is not None:
            qty = math.floor(qty)          # qty_increment is 1 on Massive FX
            if qty <= 0:
                return False
            payload["qty"] = f"{qty:.0f}"
        else:
            payload["notional"] = f"{notional:.2f}"
        self.state["orders_sent"] += 1
        status, body = self.client.call("POST", "/v1/orders", payload)
        if 200 <= status < 300:
            self.state["orders_ok"] += 1
            log(f"order ok {payload['client_order_id']} {side} {symbol} "
                f"{payload.get('qty', payload.get('notional'))} -> "
                f"{json.dumps(body)[:220]}")
            return True
        log(f"order refused {payload['client_order_id']} {side} {symbol} "
            f"http={status} {json.dumps(body)[:220]}")
        return False

    def cycle(self) -> None:
        et = ny_now()
        state = market_state(et)
        day = trading_day_label(et)

        status, account = self.client.call("GET", "/v1/account")
        if status != 200:
            log(f"account fetch failed http={status} {json.dumps(account)[:200]}")
            return
        equity = fnum(account.get("equity"))
        if equity <= 0:
            # A zero/negative equity reading is a broken snapshot, never
            # a sizing input: skip the cycle rather than trade on it.
            log(f"equity snapshot unusable ({equity}), cycle skipped")
            return
        status, pos_body = self.client.call("GET", "/v1/positions")
        if status != 200:
            log(f"positions fetch failed http={status}")
            return
        positions = {}
        for pos in pos_body.get("items", []):
            if pos.get("symbol") in PAIRS:
                positions[pos["symbol"]] = pos

        # Sample marks into the tape (only while the market trades, so
        # stale weekend marks never pollute the signal).
        marks: dict[str, float] = {}
        for sym, pos in positions.items():
            mark = fnum(pos.get("mark_price") or pos.get("markPrice")
                        or pos.get("price"))
            if mark > 0:
                marks[sym] = mark
                if state in ("open", "flatten"):
                    hist = self.state["history"].setdefault(sym, [])
                    hist.append(mark)
                    del hist[:-TAPE_CAP]

        # Trading-day bookkeeping for halt / lock.
        if self.state["day"] != day:
            self.state["day"] = day
            self.state["day_start_equity"] = equity
            log(f"new trading day {day} start_equity={equity:.2f}")
        day_start = self.state["day_start_equity"] or equity
        day_ret = (equity - day_start) / day_start if day_start else 0.0

        def position_usd(sym: str) -> float:
            pos = positions.get(sym)
            if not pos:
                return 0.0
            qty = fnum(pos.get("qty"))
            mark = marks.get(sym, 0.0)
            if mark > 0:
                return qty * unit_value_usd(sym, mark)
            return fnum(pos.get("market_value") or pos.get("marketValue"))

        def flatten_all(reason: str) -> None:
            log(f"{reason}: flattening all (equity={equity:.2f} "
                f"day_ret={day_ret:.4%})")
            for sym in PAIRS:
                qty = fnum(positions.get(sym, {}).get("qty"))
                if qty:
                    self.place(sym, "sell" if qty > 0 else "buy", qty=abs(qty))

        if state in ("closed", "pause"):
            log(f"market {state} et={et.isoformat()} equity={equity:.2f} "
                f"day={day} positions={len(positions)}")
            self._save_state()
            return

        if state == "flatten":
            if positions:
                flatten_all("DAILY FLATTEN")
            else:
                log(f"flatten window, already flat equity={equity:.2f}")
            self._save_state()
            return

        # Trading-day loss halt: flatten, sit out until the next split.
        if day_ret <= DAY_HALT_PCT and self.state["halted_day"] != day:
            flatten_all("DAY HALT")
            self.state["halted_day"] = day
            self._save_state()
            return
        if self.state["halted_day"] == day:
            log(f"halted for {day} equity={equity:.2f} day_ret={day_ret:.4%}")
            self._save_state()
            return

        lock_scale = 0.5 if day_ret >= DAY_LOCK_PCT else 1.0
        targets: dict[str, float] = {}
        for sym in PAIRS:
            hist = self.state["history"].get(sym, [])
            score = signal_score(hist)
            if abs(score) < SIGNAL_MIN:
                targets[sym] = SEED_USD
            else:
                vol = realized_vol(hist)
                # Quiet tape earns full size; wild tape shrinks it.
                scale = min(1.0, 0.00035 / vol)
                frac = PAIR_CAP_FRAC * abs(score) * scale * lock_scale
                targets[sym] = math.copysign(max(frac * equity, SEED_USD),
                                             score)
            if time.time() < self.state["cooldown_until"].get(sym, 0):
                targets[sym] = SEED_USD if sym in positions else 0.0

        gross = sum(abs(v) for v in targets.values())
        cap = GROSS_CAP_FRAC * equity
        if gross > cap:
            shrink = cap / gross
            targets = {k: v * shrink for k, v in targets.items()}

        for sym in PAIRS:
            pos = positions.get(sym, {})
            qty = fnum(pos.get("qty"))
            current = position_usd(sym)
            mark = marks.get(sym, 0.0)
            entry = fnum(pos.get("avg_cost") or pos.get("avg_entry_price")
                         or pos.get("average_price") or pos.get("entry_price"))
            if qty and entry > 0 and mark > 0:
                adverse = ((entry - mark) / entry if qty > 0
                           else (mark - entry) / entry)
                if adverse >= STOP_PCT:
                    log(f"STOP {sym} qty={qty} entry={entry} mark={mark} "
                        f"adverse={adverse:.3%}")
                    if self.place(sym, "sell" if qty > 0 else "buy",
                                  qty=abs(qty)):
                        self.state["cooldown_until"][sym] = (
                            time.time() + COOLDOWN_SEC)
                    continue
            delta = targets[sym] - current
            if qty and abs(delta) < REBALANCE_MIN_USD:
                continue
            if not qty and abs(targets[sym]) < 1:
                continue
            delta = max(-ORDER_CAP_FRAC * equity,
                        min(ORDER_CAP_FRAC * equity, delta))
            if delta > 0:                    # need more long exposure
                if current < 0:              # cover the short exactly first
                    self.place(sym, "buy", qty=abs(qty))
                else:
                    self.place(sym, "buy", notional=delta)
            elif delta < 0:                  # need less, or go short
                if current > 0 and targets[sym] >= 0:
                    sell_usd = min(abs(delta), current)
                    if mark > 0:
                        self.place(sym, "sell",
                                   qty=sell_usd / unit_value_usd(sym, mark))
                elif current > 0:            # flip: close now, short next cycle
                    self.place(sym, "sell", qty=abs(qty))
                else:
                    self.place(sym, "sell", notional=abs(delta))

        log(f"cycle equity={equity:.2f} day={day} day_ret={day_ret:.4%} "
            f"positions={ {s: round(position_usd(s), 2) for s in PAIRS} } "
            f"targets={ {s: round(targets[s], 2) for s in PAIRS} } "
            f"tape={ {s: len(self.state['history'].get(s, [])) for s in PAIRS} } "
            f"orders_ok={self.state['orders_ok']}/{self.state['orders_sent']}")
        self._save_state()


def main() -> int:
    bot = Bot()
    if os.environ.get("BOT_ONCE") == "1":
        bot.cycle()
        return 0
    while True:  # standalone mode; the race uses the cron stepper instead
        try:
            bot.cycle()
        except Exception as exc:  # noqa: BLE001
            log(f"cycle error: {exc!r}")
        time.sleep(300)


if __name__ == "__main__":
    sys.exit(main())
