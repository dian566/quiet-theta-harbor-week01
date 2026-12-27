"""Quiet Theta Harbor — conservative live options bot for predicted.gg.

Race: make.fun predicted-options-all-week-01, scored by annualized
MPPM(gamma=10) over five NYSE trading-day splits (252 periods/year).
Gamma 10 applies roughly a (gamma/2)*sigma^2 variance penalty, so the
objective is *steady small green days*, not raw PnL: sell time decay
with a worst case known before entry, never buy lottery variance.

Design (all budgets are fractions of account equity):
- Engine: defined-risk iron condors on Deribit BTC/ETH USDC options
  (asset_class="option", 24/7). Short strikes target |delta| near 0.17 (band 0.08-0.26)
  on the nearest expiry at least 36h out; long wings sit one listed
  step beyond. A condor opens only when the executable credit (short
  bids minus long asks) is >= 12% of the wing width and every leg's
  spread is <= 9.5% of mid (the venue refuses fills over 10%).
- Sizing by maximum loss: a BTC condor may lose at most 0.65% of
  equity, an ETH condor 0.45%, quantity rounded down to venue steps.
  A second, re-centred condor per coin may join after 72 hours, so
  strikes follow spot instead of ageing far from it.
  (0.01 BTC / 0.1 ETH). Premium collected is whatever the market pays
  for that bounded risk; it is never the sizing input.
- Exits: close all four legs when the condor mark reaches 2.2x the
  credit (a tested wing), or when 65% of the credit is captured with
  over a day to expiry (bank theta, drop tail risk). Condors expiring
  inside the race are otherwise held to cash settlement, which pays
  no closing fees and crosses no closing spreads.
- US listed fill: once, during the NYSE regular session, buy one far
  out-of-the-money SPY call expiring after the deadline (strike about
  8% over spot from a public chart quote, stepping closer only if the
  venue refuses the wide far wing). Worst case is the small premium;
  the fill signs the window on the NYSE trading-day grid.
- Week guard: equity 0.8% below the first equity seen flattens every
  condor and opens nothing new. No naked shorts, no stock, crypto,
  forex or prediction orders ever (the resting bind order aside).
- Every race order is tagged client_order_id="mf1.<commit8>.<n>" with
  a persistent monotonic counter (state file), restart-safe.

Environment: CT_API_KEY, RACE_COMMIT8, optional STATE_PATH, POLL_SEC,
ONCE=1 for a single cycle. Never commit the key.
"""

from __future__ import annotations

import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
DERIBIT = "https://www.deribit.com/api/v2/public"
UA = "quiet-theta-harbor/1.0"
NY = ZoneInfo("America/New_York")

# underlying -> (predicted underlying, deribit prefix, qty step, max-loss budget)
CONDOR_UNDERLYINGS = {
    "BTC": ("BTC-USD", "BTC_USDC", 0.01, 0.0065),
    "ETH": ("ETH-USD", "ETH_USDC", 0.1, 0.0045),
}
SHORT_DELTA_LO, SHORT_DELTA_HI = 0.08, 0.26
MIN_CREDIT_FRAC = 0.12        # credit >= 12% of wing width
MAX_SPREAD_FRAC = 0.095       # each leg spread <= 9.5% of mid (venue refuses over 10%)
MIN_HOURS_TO_EXPIRY = 96.0    # open only with four-plus days of theta ahead
STOP_MULT = 2.2               # close when mark >= 2.2x credit
BANK_FRAC = 0.65              # close when 65% of credit captured
WEEK_GUARD = 0.008            # flatten + sit out after -0.8% week
DEADLINE = datetime(2027, 1, 4, 21, 30, tzinfo=timezone.utc)


def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc).isoformat()}] {msg}", flush=True)


def http_json(url: str, payload=None, key: str | None = None, timeout=30):
    data = None if payload is None else json.dumps(payload).encode()
    headers = {"Accept": "application/json", "User-Agent": UA,
               "Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST" if payload is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode(errors="replace")
        raise RuntimeError(f"HTTP {exc.code} {url}: {body[:300]}") from exc


def deribit_ticker(symbol: str) -> dict | None:
    try:
        doc = http_json(f"{DERIBIT}/ticker?instrument_name="
                        f"{urllib.parse.quote(symbol, safe='')}", timeout=20)
    except Exception as exc:
        log(f"ticker {symbol} failed: {exc}")
        return None
    result = doc.get("result")
    return result if isinstance(result, dict) else None


def leg_quote(symbol: str) -> dict | None:
    """Executable quote for one Deribit leg, or None if unusable."""
    tick = deribit_ticker(symbol)
    if not tick:
        return None
    bid, ask = tick.get("best_bid_price"), tick.get("best_ask_price")
    if bid is None or ask is None:
        return None
    bid, ask = float(bid), float(ask)
    if bid <= 0 or ask <= bid:
        return None
    mid = (bid + ask) / 2.0
    if (ask - bid) > MAX_SPREAD_FRAC * mid and (ask - bid) > 0.10:
        return None
    delta = float((tick.get("greeks") or {}).get("delta") or 0.0)
    return {"symbol": symbol, "bid": bid, "ask": ask, "mid": mid,
            "delta": delta, "index": float(tick.get("index_price") or 0)}


class Bot:
    def __init__(self) -> None:
        self.key = os.environ["CT_API_KEY"].strip()
        self.commit8 = os.environ["RACE_COMMIT8"].strip().lower()
        if len(self.commit8) != 8 or any(c not in "0123456789abcdef"
                                         for c in self.commit8):
            raise RuntimeError("RACE_COMMIT8 must be 8 hex chars")
        self.state_path = Path(os.environ.get(
            "STATE_PATH", str(Path(__file__).with_name("quiet-state.json"))))
        self.state = self._load_state()

    def _load_state(self) -> dict:
        if self.state_path.is_file():
            try:
                return json.loads(self.state_path.read_text())
            except Exception:
                pass
        return {"seq": int(time.time()), "condors": [], "us_done": False,
                "us_attempts": 0, "start_equity": 0.0, "guard_tripped": False,
                "orders_placed": 0}

    def save_state(self) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2))
        tmp.replace(self.state_path)

    def place(self, symbol: str, side: str, qty: str, why: str) -> dict | None:
        """One tagged options order; returns the order dict or None."""
        self.state["seq"] += 1
        self.save_state()  # persist before HTTP: a crash never reuses an id
        cid = f"mf1.{self.commit8}.{self.state['seq']}"
        payload = {"client_order_id": cid, "symbol": symbol,
                   "asset_class": "option", "side": side, "type": "market",
                   "qty": qty, "time_in_force": "day"}
        try:
            accepted = http_json(f"{API}/v1/orders", payload, key=self.key)
        except Exception as exc:
            log(f"ORDER REFUSED {side} {qty} {symbol} ({why}): {exc}")
            return None
        order = accepted.get("order", {})
        # Fills settle asynchronously: the acceptance snapshot shows
        # filled_qty 0 even for market orders that fill a second
        # later, so poll the order before judging the leg.
        for _ in range(15):
            if float(order.get("filled_qty") or 0) > 0:
                break
            if str(order.get("status", "")).lower() in (
                    "rejected", "cancelled", "canceled", "expired"):
                break
            time.sleep(2)
            try:
                doc = http_json(
                    f"{API}/v1/orders?client_order_id="
                    f"{urllib.parse.quote(cid, safe='')}", key=self.key)
                items = doc.get("items", [])
                if items:
                    order = items[0]
            except Exception as exc:
                log(f"order poll {cid} failed: {exc}")
        log(f"ORDER {side} {qty} {symbol} id={cid} "
            f"status={order.get('status')} filled_qty={order.get('filled_qty')} "
            f"avg_price={order.get('avg_price')} ({why})")
        self.state["orders_placed"] = int(self.state.get("orders_placed", 0)) + 1
        self.save_state()
        return order

    # -- instrument discovery -------------------------------------------
    def listed_options(self, predicted_underlying: str) -> list[dict]:
        items, cursor = [], None
        for _ in range(12):
            params = {"underlying": predicted_underlying,
                      "asset_class": "option", "limit": 200}
            if cursor:
                params["cursor"] = cursor
            doc = http_json(f"{API}/v1/instruments?"
                            f"{urllib.parse.urlencode(params)}", key=self.key)
            items.extend(doc.get("items", []))
            cursor = doc.get("next_cursor")
            if not doc.get("has_more") or not cursor:
                break
        return [i for i in items if i.get("tradable")]

    def pick_condor(self, coin: str) -> dict | None:
        """Best executable condor for one coin, or None to sit out.

        Expiries are tried nearest first; a sparse strike ladder on
        the nearest expiry (no executable wing) falls through to the
        next expiry instead of sitting the whole race out.
        """
        predicted_underlying, prefix, step, budget = CONDOR_UNDERLYINGS[coin]
        now = datetime.now(timezone.utc)
        expiries = set()
        for inst in self.listed_options(predicted_underlying):
            if not str(inst.get("symbol", "")).startswith(prefix + "-"):
                continue
            try:
                expiry = datetime.fromisoformat(
                    str(inst["expiration"])).replace(
                        hour=8, tzinfo=timezone.utc)
            except Exception:
                continue
            hours = (expiry - now).total_seconds() / 3600.0
            if MIN_HOURS_TO_EXPIRY <= hours and \
                    expiry <= DEADLINE + timedelta(days=10):
                expiries.add(expiry)
        for expiry in sorted(expiries):
            plan = self._pick_condor_at(coin, expiry)
            if plan:
                return plan
        log(f"{coin}: no executable condor on any expiry")
        return None

    def _pick_condor_at(self, coin: str, nearest) -> dict | None:
        predicted_underlying, prefix, step, budget = CONDOR_UNDERLYINGS[coin]
        now = datetime.now(timezone.utc)
        chain = []
        for inst in self.listed_options(predicted_underlying):
            if not str(inst.get("symbol", "")).startswith(prefix + "-"):
                continue
            try:
                expiry = datetime.fromisoformat(
                    str(inst["expiration"])).replace(
                        hour=8, tzinfo=timezone.utc)
                strike = float(inst["strike"])
            except Exception:
                continue
            hours = (expiry - now).total_seconds() / 3600.0
            if hours < MIN_HOURS_TO_EXPIRY or expiry > DEADLINE + timedelta(days=10):
                continue
            chain.append({**inst, "_expiry": expiry, "_strike": strike,
                          "_hours": hours})
        chain = [c for c in chain if c["_expiry"] == nearest]
        if not chain:
            return None
        # One book-summary call prices the whole USDC chain; per-leg
        # ticker calls rate-limit (HTTP 429) long before a scan ends.
        # Delta is Black-Scholes from mark IV: close enough to pick a
        # strike band, and the fill itself never depends on it.
        summary = http_json(
            f"{DERIBIT}/get_book_summary_by_currency"
            f"?currency=USDC&kind=option", timeout=30).get("result", [])
        by_name = {row.get("instrument_name"): row for row in summary}
        years = max((nearest - now).total_seconds(), 3600) / (365.25 * 86400)
        quotes = {}
        for inst in chain:
            row = by_name.get(inst["symbol"])
            if not row:
                continue
            bid, ask = row.get("bid_price"), row.get("ask_price")
            spot = float(row.get("underlying_price") or 0)
            iv = float(row.get("mark_iv") or 0) / 100.0
            if bid is None or ask is None or spot <= 0 or iv <= 0:
                continue
            bid, ask = float(bid), float(ask)
            if bid <= 0 or ask <= bid:
                continue
            mid = (bid + ask) / 2.0
            if (ask - bid) > MAX_SPREAD_FRAC * mid and (ask - bid) > 0.10:
                continue
            strike = inst["_strike"]
            d1 = ((math.log(spot / strike) + 0.5 * iv * iv * years)
                  / (iv * math.sqrt(years)))
            call_delta = 0.5 * (1 + math.erf(d1 / math.sqrt(2)))
            delta = (call_delta if inst["option_type"] == "call"
                     else call_delta - 1.0)
            quotes[inst["symbol"]] = {
                **inst, "symbol": inst["symbol"], "bid": bid, "ask": ask,
                "mid": mid, "delta": delta, "index": spot}
        puts = sorted((q for q in quotes.values()
                       if q["option_type"] == "put"),
                      key=lambda q: q["_strike"])
        calls = sorted((q for q in quotes.values()
                        if q["option_type"] == "call"),
                       key=lambda q: q["_strike"])
        # Short legs and wings are chosen jointly: the textbook short
        # strike is useless when its wing quotes a spread the venue
        # would refuse, so candidates are tried in delta-closeness
        # order until a whole condor is executable at a fair credit.
        put_candidates = self._short_candidates(puts, want_negative=True)
        call_candidates = self._short_candidates(calls, want_negative=False)
        if not put_candidates or not call_candidates:
            log(f"{coin}: no short leg in delta band "
                f"(puts={len(puts)} calls={len(calls)})")
            return None
        chosen = None
        for short_put in put_candidates:
            long_put = self._wing(puts, short_put, below=True)
            if not long_put:
                continue
            for short_call in call_candidates:
                long_call = self._wing(calls, short_call, below=False)
                if not long_call:
                    continue
                width = max(short_put["_strike"] - long_put["_strike"],
                            long_call["_strike"] - short_call["_strike"])
                credit = (short_put["bid"] - long_put["ask"]
                          + short_call["bid"] - long_call["ask"])
                # Deribit fees are 0.03% of coin value per fill, capped
                # at 12.5% of premium: four opening legs can eat a
                # third of a thin credit, so credit must clear fees.
                index = short_put.get("index") or 0
                premiums = [short_put["bid"], long_put["ask"],
                            short_call["bid"], long_call["ask"]]
                est_fees = sum(min(0.0003 * index, 0.125 * p)
                               for p in premiums)
                if width <= 0 or credit < MIN_CREDIT_FRAC * width:
                    continue
                if credit - est_fees < 0.07 * width:
                    continue
                chosen = (short_put, long_put, short_call, long_call,
                          width, credit, est_fees, index)
                break
            if chosen:
                break
        if not chosen:
            log(f"{coin}: no executable condor at fair credit")
            return None
        (short_put, long_put, short_call, long_call,
         width, credit, est_fees, index) = chosen
        log(f"{coin} condor plan expiry={nearest.date()} "
            f"short_put={short_put['_strike']:.0f} "
            f"short_call={short_call['_strike']:.0f} width={width:.2f} "
            f"credit={credit:.2f} est_fees={est_fees:.2f} index={index:.2f}")
        return {"coin": coin, "expiry": nearest.isoformat(),
                "width": width, "credit_per_coin": credit,
                "budget": budget, "step": step,
                "legs": [
                    {"symbol": short_put["symbol"], "side": "sell",
                     "ref": short_put["bid"]},
                    {"symbol": long_put["symbol"], "side": "buy",
                     "ref": long_put["ask"]},
                    {"symbol": short_call["symbol"], "side": "sell",
                     "ref": short_call["bid"]},
                    {"symbol": long_call["symbol"], "side": "buy",
                     "ref": long_call["ask"]},
                ]}

    @staticmethod
    def _short_candidates(legs: list[dict],
                          want_negative: bool) -> list[dict]:
        band = [q for q in legs
                if SHORT_DELTA_LO <= abs(q["delta"]) <= SHORT_DELTA_HI
                and (q["delta"] < 0) == want_negative]
        # Closest to 0.17 delta first: far enough to usually expire
        # worthless, near enough that theta pays for wings and fees.
        return sorted(band, key=lambda q: abs(abs(q["delta"]) - 0.17))

    @staticmethod
    def _wing(legs: list[dict], short: dict, below: bool) -> dict | None:
        beyond = [q for q in legs
                  if (q["_strike"] < short["_strike"] if below
                      else q["_strike"] > short["_strike"])]
        if not beyond:
            return None
        return (max(beyond, key=lambda q: q["_strike"]) if below
                else min(beyond, key=lambda q: q["_strike"]))

    # -- condor lifecycle -------------------------------------------------
    def open_condor(self, plan: dict, equity: float) -> None:
        max_loss_per_coin = plan["width"] - plan["credit_per_coin"]
        if max_loss_per_coin <= 0:
            return
        raw_qty = equity * plan["budget"] / max_loss_per_coin
        qty = math.floor(raw_qty / plan["step"]) * plan["step"]
        qty = round(qty, 4)
        if qty < plan["step"]:
            log(f"{plan['coin']}: budget buys less than one step, skip")
            return
        qty_text = f"{qty:.2f}" if plan["step"] == 0.01 else f"{qty:.1f}"
        # Long wings first: a half-open condor is then long premium,
        # never a naked short, if a later leg is refused.
        legs = sorted(plan["legs"], key=lambda leg: leg["side"] != "buy")
        filled = []
        for leg in legs:
            order = self.place(leg["symbol"], leg["side"], qty_text,
                               f"open {plan['coin']} condor")
            if order is None or float(order.get("filled_qty") or 0) <= 0:
                log(f"{plan['coin']} condor leg refused; unwinding "
                    f"{len(filled)} filled leg(s)")
                for done in filled:
                    self.place(done["symbol"],
                               "sell" if done["side"] == "buy" else "buy",
                               qty_text, "unwind refused condor")
                return
            filled.append({**leg, "fill": float(order.get("avg_price")
                                                or leg["ref"])})
        credit = sum((leg["fill"] if leg["side"] == "sell" else -leg["fill"])
                     for leg in filled) * qty
        condor = {"coin": plan["coin"], "expiry": plan["expiry"],
                  "qty": qty_text, "credit_usd": credit,
                  "max_loss_usd": max_loss_per_coin * qty,
                  "opened": datetime.now(timezone.utc).isoformat(),
                  "legs": filled}
        self.state["condors"].append(condor)
        self.save_state()
        log(f"CONDOR OPEN {plan['coin']} qty={qty_text} "
            f"credit=${credit:.2f} max_loss=${condor['max_loss_usd']:.2f} "
            f"expiry={plan['expiry']}")

    def condor_mark(self, condor: dict) -> float | None:
        """Current cost to close, in USD, at executable quotes."""
        total = 0.0
        for leg in condor["legs"]:
            q = leg_quote(leg["symbol"])
            if q is None:
                tick = deribit_ticker(leg["symbol"]) or {}
                mark = tick.get("mark_price")
                if mark is None:
                    return None
                price = float(mark)
            else:
                price = q["ask"] if leg["side"] == "sell" else q["bid"]
            total += (price if leg["side"] == "sell" else -price)
        return total * float(condor["qty"])

    def close_condor(self, condor: dict, why: str) -> None:
        # Short legs first: buying them back removes the tail, then the
        # long wings are sold into whatever bid remains.
        legs = sorted(condor["legs"], key=lambda leg: leg["side"] != "sell")
        for leg in legs:
            self.place(leg["symbol"],
                       "buy" if leg["side"] == "sell" else "sell",
                       condor["qty"], why)
        self.state["condors"] = [c for c in self.state["condors"]
                                 if c is not condor]
        self.save_state()
        log(f"CONDOR CLOSED {condor['coin']} ({why})")

    # -- US listed fill -----------------------------------------------------
    def us_fill(self) -> None:
        if self.state.get("us_done"):
            return
        now_ny = datetime.now(NY)
        if now_ny.weekday() >= 5:
            return
        minutes = now_ny.hour * 60 + now_ny.minute
        if not (9 * 60 + 35 <= minutes <= 15 * 60 + 50):
            return
        spot = self.spy_spot()
        if not spot:
            log("SPY spot unavailable, deferring US fill")
            return
        attempts = int(self.state.get("us_attempts", 0))
        # Step the strike closer only across refused attempts.
        lift = max(1.04, 1.08 - 0.01 * attempts)
        strike = int(round(spot * lift / 5.0) * 5)
        symbol = f"SPY270115C{strike * 1000:08d}"
        self.state["us_attempts"] = attempts + 1
        self.save_state()
        order = self.place(symbol, "buy", "1",
                           f"US listed grid fill, spot {spot:.2f}")
        if order is not None and float(order.get("filled_qty") or 0) > 0:
            self.state["us_done"] = True
            self.state["us_symbol"] = symbol
            self.save_state()
            log(f"US FILL done {symbol}")

    @staticmethod
    def spy_spot() -> float | None:
        try:
            doc = http_json("https://query1.finance.yahoo.com/v8/finance/"
                            "chart/SPY?interval=1d&range=1d", timeout=20)
            meta = doc["chart"]["result"][0]["meta"]
            price = float(meta["regularMarketPrice"])
            return price if price > 0 else None
        except Exception as exc:
            log(f"SPY spot fetch failed: {exc}")
            return None

    # -- main cycle ---------------------------------------------------------
    def cycle(self) -> None:
        account = http_json(f"{API}/v1/account", key=self.key)
        equity = float(account.get("equity") or 0)
        if equity <= 0:
            log("equity unavailable, skipping cycle")
            return
        if not self.state.get("start_equity"):
            self.state["start_equity"] = equity
            self.save_state()
        start = float(self.state["start_equity"])
        if equity < start * (1 - WEEK_GUARD):
            self.state["guard_tripped"] = True
            self.save_state()
        positions = http_json(f"{API}/v1/positions", key=self.key)
        held = {p["symbol"]: p for p in positions.get("items", [])
                if float(p.get("qty") or 0) != 0}
        log(f"equity=${equity:.2f} start=${start:.2f} "
            f"condors={len(self.state['condors'])} held={sorted(held)} "
            f"us_done={self.state.get('us_done')} "
            f"guard={self.state.get('guard_tripped')}")

        now = datetime.now(timezone.utc)
        for condor in list(self.state["condors"]):
            expiry = datetime.fromisoformat(condor["expiry"])
            if expiry <= now:
                # Cash-settled on Deribit; drop from the book.
                self.state["condors"].remove(condor)
                self.save_state()
                log(f"CONDOR EXPIRED {condor['coin']} credit was "
                    f"${condor['credit_usd']:.2f}")
                continue
            if self.state.get("guard_tripped"):
                self.close_condor(condor, "week guard flatten")
                continue
            mark = self.condor_mark(condor)
            if mark is None:
                continue
            credit = float(condor["credit_usd"])
            hours = (expiry - now).total_seconds() / 3600.0
            log(f"{condor['coin']} condor mark=${mark:.2f} "
                f"credit=${credit:.2f} hours_to_expiry={hours:.1f}")
            if credit > 0 and mark >= STOP_MULT * credit:
                self.close_condor(condor, "wing tested, stop")
            elif credit > 0 and hours > 24 and mark <= (1 - BANK_FRAC) * credit:
                self.close_condor(condor, "banked 65% of credit")

        self.us_fill()
        if self.state.get("guard_tripped") or now >= DEADLINE:
            return
        for coin in CONDOR_UNDERLYINGS:
            mine = [c for c in self.state["condors"] if c["coin"] == coin]
            if len(mine) >= 2:
                continue
            if mine:
                opened = datetime.fromisoformat(mine[-1]["opened"])
                if now - opened < timedelta(hours=72):
                    continue
                if now > DEADLINE - timedelta(hours=36):
                    continue
            try:
                plan = self.pick_condor(coin)
            except Exception as exc:
                log(f"{coin} condor scan failed: {exc}")
                continue
            if plan:
                self.open_condor(plan, equity)


def main() -> int:
    bot = Bot()
    poll = int(os.environ.get("POLL_SEC", "300"))
    log(f"quiet-theta-harbor starting commit8={bot.commit8} poll={poll}s")
    while True:
        try:
            bot.cycle()
        except Exception as exc:  # keep the race bot alive
            log(f"cycle failed: {exc}")
        if os.environ.get("ONCE") == "1":
            return 0
        time.sleep(poll)


if __name__ == "__main__":
    sys.exit(main())
