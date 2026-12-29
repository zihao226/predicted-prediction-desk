"""Live prediction market trading bot starter for predicted-predictions-week-01 (Python 3.13, stdlib only).

Runs on your own infrastructure during the seven-day race window, tagging every order
with client_order_id "mf1.<commit8>.<n>" for repo-to-tape attribution.

Uses real predicted.gg OpenAPI endpoints only: GET /v1/account, GET /v1/positions,
and POST /v1/orders (with required asset_class="prediction" and time_in_force="gtc").
Prices come from Polymarket's public API, with no key, unless you set PRICE_FEED_URL,
REFERENCE_PRICES or REFERENCE_PRICE: predicted.gg sends no market prices. With no
TRADE_SYMBOLS the bot picks its own contracts from GET /v1/instruments, once a day.

Required environment variables (never commit keys):
  PREDICTED_API_URL or CT_API_URL  Base URL of the predicted.gg API (default "https://api.predicted.gg")
  CT_API_KEY                       API key for your bound predicted.gg agent
  RACE_COMMIT8                     First 8 hex chars of your submitted git commit SHA
Optional environment variables:
  TRADE_SYMBOLS                    Comma-separated symbols (default: up to 8 open YES contracts, picked daily)
  PRICE_FEED_URL                   External JSON price endpoint (supports "{symbol}" placeholder)
  REFERENCE_PRICES                 JSON map or "SYM=PRICE,..." caller-supplied prices
  REFERENCE_PRICE                  Single-symbol fallback reference price
  POLL_INTERVAL_SEC                Seconds between strategy ticks (default "60": 12 prices take 11 minutes)
  MAX_POSITION_FRAC                Max equity fraction per symbol (default "0.1", so eight contracts fit in cash)
  ONCE                             Set to "1" to run one cycle and exit
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$", re.IGNORECASE)
ASSET_CLASS = "prediction"
TIME_IN_FORCE = "gtc"
# predicted.gg and Polymarket answer 403 to Python's own default user agent.
USER_AGENT = "predicted-predictions-week-01-starter"
# What one contract is worth at a price of 1: a contract settles at $1 or $0.
UNIT_MULTIPLIER = 1
# Decimals a partial sell is rounded down to; a full close sends the exact quantity held.
QTY_DECIMALS = 2
# How far the fast average must sit from the slow one, as a fraction, before the bot acts.
SIGNAL_THRESHOLD = 0.004
# How the bot picks contracts when TRADE_SYMBOLS is not set.
PICKS = 8
TRADED_SUFFIX = "_YES.POLYMARKET"
PICK_MIN_PRICE = 0.15
PICK_MAX_PRICE = 0.85
PICK_MAX_SPREAD = 0.05
# A contract picked on any day of the seven-day race ends after it.
MIN_DAYS_TO_END = 8
DAY_SEC = 86_400
# How many of Polymarket's most traded markets are searched for a contract, and how long until one not found is looked for again.
MARKETS_READ = 500
LOOKUP_SEC = 900


def required_env(*names: str) -> str:
    for name in names:
        val = os.environ.get(name, "").strip()
        if val:
            return val
    raise RuntimeError(f"Missing required environment variable: {' or '.join(names)}")


def api_json(base_url: str, api_key: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    url = f"{base_url.rstrip('/')}{path}"
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    method = "GET" if payload is None else "POST"
    req = Request(
        url,
        data=data,
        method=method,
        headers={
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )
    try:
        with urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} {path}: {body[:400]}") from exc


def fetch_json(url: str, payload: Any = None) -> Any:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Accept": "application/json", "Content-Type": "application/json", "User-Agent": USER_AGENT}
    with urlopen(Request(url, data=data, headers=headers), timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def parse_reference_prices() -> dict[str, float]:
    out: dict[str, float] = {}
    raw = os.environ.get("REFERENCE_PRICES", "").strip()
    if not raw:
        return out
    if raw.startswith("{"):
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            for key, val in parsed.items():
                num = float(val)
                if math.isfinite(num) and num > 0.0:
                    out[str(key).strip()] = num
        return out
    for pair in raw.split(","):
        if "=" not in pair:
            continue
        sym, val = pair.split("=", 1)
        num = float(val.strip())
        if sym.strip() and math.isfinite(num) and num > 0.0:
            out[sym.strip()] = num
    return out


def compute_signal(closes: list[float]) -> int | None:
    if len(closes) < 12:
        return None
    fast = sum(closes[-4:]) / 4.0
    slow = sum(closes[-12:]) / 12.0
    if slow <= 0.0:
        return 0
    diff = (fast - slow) / slow
    if diff > SIGNAL_THRESHOLD:
        return 1
    if diff < -SIGNAL_THRESHOLD:
        return -1
    return 0


def floor_qty(qty: float) -> str:
    """A quantity rounded down to QTY_DECIMALS, as the decimal string an order takes."""
    scale = 10**QTY_DECIMALS
    return f"{math.floor(qty * scale + 1e-9) / scale:.{QTY_DECIMALS}f}"


@dataclass
class PositionInfo:
    qty: float = 0.0
    qty_text: str = "0"


@dataclass
class Contract:
    symbol: str
    token: str
    volume: float
    ends_at: float


@dataclass
class BotState:
    base_url: str
    api_key: str
    commit8: str
    symbols: list[str]
    max_pos_frac: float
    price_feed_url: str = ""
    reference_prices: dict[str, float] = field(default_factory=dict)
    reference_price: float | None = None
    use_public_prices: bool = True
    # The day's picks, when TRADE_SYMBOLS is not set, and the Polymarket token of every contract found so far.
    picks: list[str] = field(default_factory=list)
    next_pick: float = 0.0
    tokens: dict[str, str] = field(default_factory=dict)
    next_lookup: float = 0.0
    seq: int = 0
    history: dict[str, deque[float]] = field(default_factory=dict)
    priced_at: dict[str, float] = field(default_factory=dict)
    poll_sec: int = 60


def own_price(state: BotState, symbol: str) -> float | None:
    """Your own price for symbol, from PRICE_FEED_URL, REFERENCE_PRICES or REFERENCE_PRICE."""
    if state.price_feed_url:
        doc = fetch_json(state.price_feed_url.replace("{symbol}", quote(symbol, safe="")))
        raw_val = doc.get(symbol) or doc.get("mid") or doc.get("last") or doc.get("price") or doc.get("bid")
        if raw_val is not None:
            price = float(raw_val)
            if math.isfinite(price) and price > 0.0:
                return price
    return state.reference_prices.get(symbol, state.reference_price)


def contract_symbol(slug: str, side: str, token: str) -> str:
    """predicted.gg's symbol for one side of a Polymarket market, made from the market's slug the way predicted.gg makes it.

    Its API does not send the token id Polymarket prices a contract by, so the bot finds the contract by this name.
    """
    suffix = f"_{side}.POLYMARKET"
    name = re.sub(r"[^A-Z0-9]+", "_", slug.upper()).strip("_")
    room = 64 - len(suffix)
    if len(name) > room:
        digest = hashlib.sha256(f"{name}:{token}".encode("utf-8")).hexdigest()[:8].upper()
        name = f"{name[: room - 9].rstrip('_')}_{digest}"
    return name + suffix


def find_contracts(symbols: list[str]) -> dict[str, Contract]:
    """Looks the symbols up among Polymarket's markets, the most traded of the last 24 hours first."""
    wanted = set(symbols)
    found: dict[str, Contract] = {}
    for offset in range(0, MARKETS_READ, 100):
        markets = fetch_json(
            "https://gamma-api.polymarket.com/markets?active=true&closed=false"
            f"&order=volume24hr&ascending=false&limit=100&offset={offset}"
        )
        for market in markets:
            tokens = market.get("positionIds" if market.get("version") == "v2" else "clobTokenIds") or []
            if isinstance(tokens, str):  # Gamma sends some lists as arrays and some as a string of JSON.
                tokens = json.loads(tokens)
            if not market.get("slug") or len(tokens) != 2:
                continue
            for side, token in zip(("YES", "NO"), tokens):
                symbol = contract_symbol(market["slug"], side, token)
                if symbol in wanted:
                    ends_at = datetime.fromisoformat(market["endDate"]).timestamp() if market.get("endDate") else 0.0
                    found[symbol] = Contract(symbol, token, float(market.get("volume24hr") or 0.0), ends_at)
        if len(markets) < 100 or len(found) == len(wanted):
            break
    return found


def fetch_books(tokens: list[str]) -> dict[str, tuple[float, float]]:
    """The best bid and ask of every token on Polymarket's order book, in one call; a token with one side missing is left out."""
    if not tokens:
        return {}
    books: dict[str, tuple[float, float]] = {}
    for doc in fetch_json("https://clob.polymarket.com/books", [{"token_id": t} for t in tokens]):
        bids = [float(level["price"]) for level in doc.get("bids") or []]
        asks = [float(level["price"]) for level in doc.get("asks") or []]
        if bids and asks:
            books[doc["asset_id"]] = (max(bids), min(asks))
    return books


def fetch_public_prices(state: BotState, symbols: list[str]) -> dict[str, float]:
    """The public price source: the middle of the best bid and ask on Polymarket's order book, in one call for every contract."""
    unknown = [s for s in symbols if s not in state.tokens]
    if unknown and time.time() >= state.next_lookup:
        state.tokens.update({s: c.token for s, c in find_contracts(unknown).items()})
        state.next_lookup = time.time() + LOOKUP_SEC
    books = fetch_books([state.tokens[s] for s in symbols if s in state.tokens])
    return {s: sum(books[state.tokens[s]]) / 2.0 for s in symbols if state.tokens.get(s) in books}


def pick_contracts(state: BotState) -> list[str]:
    """The contracts to trade: open YES contracts, the most traded first, priced in the middle range, with a tight book and an end after the race."""
    listed: list[str] = []
    cursor = ""
    while True:
        path = "/v1/instruments?asset_class=prediction&resolution_status=open&limit=500"
        page = api_json(state.base_url, state.api_key, f"{path}&cursor={quote(cursor, safe='')}" if cursor else path)
        listed += [
            i["symbol"]
            for i in page["items"]
            if i["tradable"] and not i.get("close_only") and i["symbol"].endswith(TRADED_SUFFIX)
        ]
        cursor = page.get("next_cursor") if page["has_more"] else ""
        if not cursor:
            break
    if not listed:
        return []
    ends_after = time.time() + MIN_DAYS_TO_END * DAY_SEC
    contracts = [c for c in find_contracts(listed).values() if c.ends_at > ends_after]
    contracts.sort(key=lambda c: c.volume, reverse=True)
    books = fetch_books([c.token for c in contracts])
    picks: list[Contract] = []
    for contract in contracts:
        if contract.token not in books:
            continue
        bid, ask = books[contract.token]
        if PICK_MIN_PRICE <= (bid + ask) / 2.0 <= PICK_MAX_PRICE and ask - bid <= PICK_MAX_SPREAD:
            picks.append(contract)
    picks = picks[:PICKS]
    state.tokens.update({c.symbol: c.token for c in picks})
    return [c.symbol for c in picks]


def current_symbols(state: BotState, positions: dict[str, PositionInfo]) -> list[str]:
    """What to trade this cycle: TRADE_SYMBOLS when set, else the day's picks and every YES contract still held."""
    if state.symbols:
        return state.symbols
    if time.time() >= state.next_pick:
        ts = datetime.now(timezone.utc).isoformat()
        try:
            picks = pick_contracts(state)
            if picks:
                state.picks = picks
                state.next_pick = time.time() + DAY_SEC
                print(f"[{ts}] picked {len(picks)} contracts: {', '.join(picks)}")
            else:
                print(f"[{ts}] no open contract to pick yet; trying again next cycle", file=sys.stderr)
        except Exception as exc:
            print(f"[{ts}] picking contracts failed, trying again next cycle: {exc}", file=sys.stderr)
    held = [s for s, pos in positions.items() if pos.qty > 0.0 and s.endswith(TRADED_SUFFIX)]
    return list(dict.fromkeys([*held, *state.picks]))


def run_step(state: BotState) -> None:
    account = api_json(state.base_url, state.api_key, "/v1/account")
    equity = float(account.get("equity") or 0.0)
    if not math.isfinite(equity) or equity <= 0.0:
        raise RuntimeError("Account equity unavailable or non-positive")

    pos_list = api_json(state.base_url, state.api_key, "/v1/positions")
    positions: dict[str, PositionInfo] = {}
    for item in pos_list.get("items", []):
        sym = str(item["symbol"])
        positions[sym] = PositionInfo(
            qty=float(item.get("qty") or 0.0),
            qty_text=str(item.get("qty") or "0"),
        )

    symbols = current_symbols(state, positions)
    public_prices: dict[str, float] | None = None
    if state.use_public_prices:
        try:
            public_prices = fetch_public_prices(state, symbols)
        except Exception as exc:
            ts = datetime.now(timezone.utc).isoformat()
            print(f"[{ts}] price source failed, cycle skipped: {exc}", file=sys.stderr)
            return

    for symbol in symbols:
        pos = positions.get(symbol, PositionInfo())
        price: float | None = None
        why = "no price"
        try:
            price = public_prices.get(symbol) if public_prices is not None else own_price(state, symbol)
        except Exception as exc:
            why = f"price feed failed ({exc})"
        if not price:
            ts = datetime.now(timezone.utc).isoformat()
            print(f"[{ts}] {symbol} skipped this cycle: {why}", file=sys.stderr)
            continue

        buf = state.history.setdefault(symbol, deque(maxlen=32))
        # After three missed cycles the earlier prices are stale: the 12 are gathered again.
        if time.time() - state.priced_at.get(symbol, 0.0) > 4 * state.poll_sec:
            buf.clear()
        state.priced_at[symbol] = time.time()
        buf.append(price)
        signal = compute_signal(list(buf))
        if signal is None:
            continue  # Just started: hold what is open until there is a signal.

        unit_value = price * UNIT_MULTIPLIER
        current_value = pos.qty * unit_value
        target_notional = (equity * state.max_pos_frac) if signal > 0 else 0.0
        delta_notional = target_notional - current_value
        if abs(delta_notional) < equity * 0.01:
            continue

        state.seq += 1
        client_order_id = f"mf1.{state.commit8}.{state.seq}"
        if delta_notional > 0.0:
            order_request: dict[str, Any] = {
                "client_order_id": client_order_id,
                "symbol": symbol,
                "asset_class": ASSET_CLASS,
                "side": "buy",
                "type": "market",
                "notional": f"{delta_notional:.2f}",
                "time_in_force": TIME_IN_FORCE,
            }
            size_desc = f"${order_request['notional']}"
        else:
            sell_qty = (
                pos.qty_text
                if target_notional == 0.0
                else floor_qty(min(pos.qty, abs(delta_notional) / unit_value))
            )
            if float(sell_qty) <= 0.0:
                continue
            order_request = {
                "client_order_id": client_order_id,
                "symbol": symbol,
                "asset_class": ASSET_CLASS,
                "side": "sell",
                "type": "market",
                "qty": sell_qty,
                "time_in_force": TIME_IN_FORCE,
            }
            size_desc = order_request["qty"]

        try:
            accepted = api_json(state.base_url, state.api_key, "/v1/orders", payload=order_request)
        except (RuntimeError, OSError) as exc:
            # Refused: the market is closed, say, or has left the list. The other symbols still get their turn.
            ts = datetime.now(timezone.utc).isoformat()
            print(f"[{ts}] {symbol} order refused: {exc}", file=sys.stderr)
            continue
        accepted_order = accepted.get("order") if isinstance(accepted.get("order"), dict) else {}
        accepted_receipt = accepted.get("receipt") if isinstance(accepted.get("receipt"), dict) else {}
        order_status = accepted_order.get("status", "accepted")
        order_id = accepted_receipt.get("order_id") or accepted_order.get("id") or ""
        ts = datetime.now(timezone.utc).isoformat()
        print(
            f"[{ts}] {order_request['side']} {size_desc} {symbol} "
            f"id={client_order_id} order={order_id} status={order_status}"
        )


def main() -> int:
    base_url = os.environ.get("PREDICTED_API_URL", "").strip() or os.environ.get("CT_API_URL", "").strip() or "https://api.predicted.gg"
    api_key = required_env("CT_API_KEY")
    commit8 = required_env("RACE_COMMIT8").lower()
    if not COMMIT8_RE.match(commit8):
        raise RuntimeError("RACE_COMMIT8 must be exactly 8 hex characters from your submitted commit SHA")
    symbols = [s.strip() for s in os.environ.get("TRADE_SYMBOLS", "").split(",") if s.strip()]
    poll_sec = max(10, int(os.environ.get("POLL_INTERVAL_SEC", "60")))
    max_pos_frac = min(0.25, max(0.01, float(os.environ.get("MAX_POSITION_FRAC", "0.1"))))
    price_feed_url = os.environ.get("PRICE_FEED_URL", "").strip()
    reference_prices = parse_reference_prices()
    ref_single_raw = os.environ.get("REFERENCE_PRICE", "").strip()
    reference_price = float(ref_single_raw) if ref_single_raw else None
    if reference_price is not None and (not math.isfinite(reference_price) or reference_price <= 0.0):
        raise RuntimeError("REFERENCE_PRICE must be a positive number")
    # Whatever you set wins: the public source is read only when none of the three is there.
    use_public_prices = not (price_feed_url or os.environ.get("REFERENCE_PRICES", "").strip() or ref_single_raw)
    run_once = os.environ.get("ONCE", "") == "1"

    state = BotState(
        base_url=base_url,
        api_key=api_key,
        commit8=commit8,
        symbols=symbols,
        max_pos_frac=max_pos_frac,
        price_feed_url=price_feed_url,
        reference_prices=reference_prices,
        reference_price=reference_price,
        use_public_prices=use_public_prices,
        poll_sec=poll_sec,
        # Starts at the clock, so a restarted bot never reuses a client_order_id (predicted.gg refuses a reused one).
        seq=int(time.time()),
    )
    print(
        f"Starting predicted-predictions-week-01 bot from {Path(__file__).name} "
        f"(asset_class={ASSET_CLASS}, tif={TIME_IN_FORCE}, symbols={','.join(symbols) or 'picked daily'}, commit8={commit8})"
    )

    while True:
        try:
            run_step(state)
        except Exception as exc:
            ts = datetime.now(timezone.utc).isoformat()
            print(f"[{ts}] cycle error: {exc}", file=sys.stderr)
        if run_once:
            break
        time.sleep(poll_sec)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
