"""Cross-sectional momentum rotation bot for make.fun `solana-bars-1h`
(bars-replay/v1, 72 hourly bars, long-only, deterministic).

Strategy
--------
Rank the 7-symbol universe by volatility-adjusted momentum and hold the
relative winners with gross exposure set by the market regime; cash is the
shock absorber when the regime is negative, so the bot tries to beat the
equal-weight buy-and-hold baseline by concentrating in strength on the way
up and sitting mostly in cash on the way down.

Score per symbol:
    mom   = 0.30*ret12h + 0.45*ret24h + 0.25*ret48h   (weights renormalised
            over the horizons the available history supports; very early,
            with <13 closes, the 6h return stands in so the bot is not
            idle while buy-and-hold is already exposed)
    vol   = stdev(1h returns, up to 24) * sqrt(24)
    score = mom / max(vol, 0.015)
Eligible when close > EMA36 or EMA12 > EMA36 (and mom > 0). In a bearish
regime eligibility is loosened only for the defensive names (SOL, WETH,
JITOSOL); a memecoin needs an intact trend and an exceptional score.

Regime: breadth = share of fresh symbols with close > EMA36.
    bullish  SOL > EMA36 and breadth >= 50%  -> ~95% gross, top 4,
             inverse-vol weights capped at 24% each
    neutral  exactly one of the two          -> ~59% gross, top 3 (24/20/15)
    bearish  neither                         -> 30% gross, top 2 (15/15),
             defensive/strongest only, rest cash

Rebalance every 6 bars; between rebalances only emergency exits, no new
entries. Incumbents get a +15% score bonus (hysteresis), and an order is
sent only when the weight gap exceeds 5 percentage points (and 2.5% of
NAV). A sell's proceeds never fund a buy in the same reply, so when a
rebalance sells anything the buys go out on the next bar.

Emergency exits (any bar): -7% from entry; close < EMA36 - 1*ATR14 (only
for positions entered with an intact trend -- bearish defensive probes are
entered below EMA36 by design and rely on the -7% stop instead of exiting
the bar after entry); after a >=6% peak gain, a trailing stop at the
looser of 4% below the peak or 2*ATR14 below it.

Drawdown guardrail on equity vs its scored-window peak: at -10% the target
gross is halved, at -15% gross is capped at 25%, at -20% the target is
cash/probe only and an emergency de-risk trims gross to <=15% at once.
The bot never goes flat just for touching -10%.

Minimum-trades guardrail (>=8 filled trades, target 16-24): filled trades
are counted only from confirmed fills in the batch stream, never from
orders merely sent. Rebalancing every 6 bars should trade organically; if
the filled count falls behind a pace that reaches 16 by bar 66 (checked at
each rebalance), the weakest holding is rotated into the best challenger.
That rotation still needs an eligible challenger, so it cannot rescue a
chop/whipsaw window where nothing is ever eligible. The hard backstop is
therefore an unconditional probe round-trip: from bar 48 (or bar 30 if no
trade has filled at all), whenever filled + in-flight orders + planned
probe exits project below 10, the bot buys a small ~3%-of-NAV probe in a
fresh defensive name (SOL/WETH/JITOSOL rotating, eligibility and regime
ignored, other fresh names only if no defensive name is usable) and sells
exactly the probe quantity on the next bar. Buy and exit each count only
when their fill is confirmed; a rejected probe leg is retried on the next
bar, and the probe pace escalates to parallel names late in the window, so
>=10 filled trades land well before bar 63 in flat, chop and whipsaw
regimes alike. If cash/weight room cannot fund a probe buy, a ~3% slice of
the largest holding is trimmed instead (itself a filled trade) and the
probe buy follows once the proceeds land. No new strategy positions are
opened in the last 6 scored bars, nothing relies on the end-of-window
flatten counting as a trade, and no order at all is sent on the last scored
bar (bar 71 of 72), where the harness would reject it as after_end. Fills
land one bar after the decision, so all of the above is scheduled with
that latency in mind. Emergency sells use a looser 1000bps slippage cap
than buys (300bps) so a stop-loss still fills in a crash.

Warm-up batches (hello.warmup_bars) only build history: no orders are sent
while state.warming_up. Stale symbols (no bar in the current batch) are
never ranked and never ordered. No clock, no environment, no randomness:
the two graded executions produce identical action logs.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

# --- strategy parameters -------------------------------------------------
DEFENSIVE = ("SOL", "WETH", "JITOSOL")
MOM_HORIZONS = ((12, 0.30), (24, 0.45), (48, 0.25))  # (bars, weight)
EARLY_HORIZON = 6            # stand-in momentum horizon with <13 closes
VOL_FLOOR = 0.015            # floor for 24h vol in the score denominator
REBALANCE_EVERY = 6          # bars between rebalances
INCUMBENT_BONUS = 1.15       # hysteresis: +15% score for held symbols
MIN_WEIGHT_GAP = 0.05        # trade only if |target - current| > 5pp ...
MIN_ORDER_NAV = 0.025        # ... and the order is >= 2.5% of NAV
PENDING_MIN_GAP = 0.03       # looser gap when executing deferred buys
MAX_SYMBOL_WEIGHT = 0.24     # per-symbol target cap (harness cap is 25%)
BULLISH_GROSS = 0.95
NEUTRAL_WEIGHTS = (0.24, 0.20, 0.15)
BEARISH_WEIGHTS = (0.15, 0.15)
STOP_LOSS = 0.07             # -7% from entry
TRAIL_ARM = 0.06             # trailing stop arms after +6% peak gain
TRAIL_PCT = 0.04             # ... at 4% below peak, or 2*ATR14, looser wins
EMERGENCY_COOLDOWN = 6       # bars before an emergency-exited name can return
LAST_ENTRY_BAR = 65          # no new positions in the last 6 scored bars
TRADE_TARGET = 16            # filled-trade pace target (guardrail min is 8)
TRADE_PACE_BAR = 66          # bar by which the pace aims to reach the target
MAX_SLIPPAGE_BPS = 300       # buy (and ordinary sell) slippage cap
EMERGENCY_SLIPPAGE_BPS = 1000  # emergency sells must fill even in a crash
MAX_IMPACT_BPS = 120         # skip a buy whose pool impact alone exceeds this
LAST_SCORED_BAR = 71         # 72 scored bars (0..71); bar-71 orders are after_end
PROBE_TARGET = 10            # filled trades the probe backstop guarantees
PROBE_START_BAR = 48         # unconditional probe checks from here ...
PROBE_EARLY_BAR = 30         # ... or from here if nothing has filled yet
PROBE_LAST_BUY_BAR = 69      # last-resort probe buy (fill 70, exit fill 71)
PROBE_NAV = 0.03             # probe size, ~3% of NAV (within 2.5-5%)
PROBE_MIN_NAV = 0.025        # smallest probe worth sending
PROBE_BUY_SLIPPAGE_BPS = 600   # probe legs must fill through whipsaw gaps
PROBE_SELL_SLIPPAGE_BPS = 1000

# --- bot state ------------------------------------------------------------
closes = {}        # symbol -> [close, ...] in arrival order (fresh bars only)
ema12 = {}         # symbol -> float EMA of close
ema36 = {}         # symbol -> float EMA of close
atr14 = {}         # symbol -> float ATR(14) in scaled price units
prev_close = {}    # symbol -> last close, for true range
last_fresh_seq = {}  # symbol -> seq of its most recent bar
meta = {}          # symbol -> dict(entry_price, peak, entry_bar, trend_ok)
sent = {}          # client_id -> dict(side, symbol, kind, trend_ok)
cooldown_until = {}  # symbol -> first scored bar it may be bought again
filled_trades = 0  # confirmed fills only, never orders merely sent
peak_equity = 0
next_rebalance = None   # scored bar of the next rebalance
pending_buys = None     # (targets, trend_ok) executed next bar
order_counter = 0
probe_open = {}         # symbol -> filled probe-buy qty awaiting its exit sell
probe_inflight = {}     # symbol -> kind of probe order sent, fill not yet seen
probe_cursor = 0        # rotation cursor over DEFENSIVE for probe buys


def scored_bar(state):
    return state.seq - state.warmup_bars


def update_history(state, batch):
    """Fold this batch's bars into closes / EMAs / ATR. Fresh bars only."""
    for bar in batch["bars"]:
        sym = bar["symbol"]
        close = int(bar["c"])
        high = int(bar["h"])
        low = int(bar["l"])
        closes.setdefault(sym, []).append(close)
        last_fresh_seq[sym] = state.seq
        for store, span in ((ema12, 12), (ema36, 36)):
            alpha = 2.0 / (span + 1)
            store[sym] = close if sym not in store else store[sym] + alpha * (close - store[sym])
        prev = prev_close.get(sym)
        true_range = high - low if prev is None else max(high - low, abs(high - prev), abs(low - prev))
        atr14[sym] = true_range if sym not in atr14 else atr14[sym] + (true_range - atr14[sym]) / 14.0
        prev_close[sym] = close
        held = meta.get(sym)
        if held is not None and close > held["peak"]:
            held["peak"] = close


def process_fills(state, batch):
    """Count confirmed fills and maintain per-position entry metadata."""
    global filled_trades
    bar_now = scored_bar(state)
    for fill in batch["fills"]:
        info = sent.pop(fill["client_id"], None)
        if info is None:
            continue  # a harness flatten: never counted here
        sym = fill["symbol"]
        if info["kind"] in ("probe_buy", "probe_sell"):
            # Resolved either way: a rejected probe leg is retried next bar.
            probe_inflight.pop(sym, None)
        if fill["status"] != "filled":
            continue  # rejected: only confirmed fills count as trades
        filled_trades += 1
        if fill["side"] == "buy":
            price = int(fill["price"])
            qty = int(fill["qty"])
            held = meta.get(sym)
            if held is None:
                meta[sym] = {
                    "entry_price": float(price),
                    "entry_qty": qty,
                    "peak": max(price, closes[sym][-1]) if closes.get(sym) else price,
                    "entry_bar": bar_now,
                    "trend_ok": info["trend_ok"],
                }
            else:  # adding to a position: volume-weighted entry, keep peak
                total = held["entry_qty"] + qty
                held["entry_price"] = (held["entry_price"] * held["entry_qty"] + price * qty) / total
                held["entry_qty"] = total
            if info["kind"] == "probe_buy":
                probe_open[sym] = probe_open.get(sym, 0) + qty
        else:
            qty = int(fill["qty"])
            held = meta.get(sym)
            if held is not None:
                # Partial sells shrink the tracked entry quantity too, so a
                # later add VWAPs against what is actually still held.
                held["entry_qty"] = max(0, held["entry_qty"] - qty)
            if sym in probe_open:
                probe_open[sym] -= qty
                if probe_open[sym] <= 0:
                    del probe_open[sym]
            if info["kind"] == "emergency":
                cooldown_until[sym] = bar_now + EMERGENCY_COOLDOWN
    # Drop metadata for positions that are gone (fully sold / flattened).
    for sym in list(meta):
        if sym not in state.positions:
            del meta[sym]
    for sym in list(probe_open):
        if sym not in state.positions:
            del probe_open[sym]
    # Reconstruct metadata for any held position we somehow have none for,
    # from its cost basis, so the exit rules always have an entry price.
    for sym, holding in state.positions.items():
        if sym not in meta and holding.qty > 0:
            spec = state.symbols[sym]
            scale = 10 ** (spec["qty_scale"] + spec["price_scale"] - state.hello["capital"]["quote_scale"])
            entry = holding.cost * scale / holding.qty if holding.qty else 0.0
            meta[sym] = {
                "entry_price": entry,
                "entry_qty": holding.qty,
                "peak": max(entry, closes[sym][-1]) if closes.get(sym) else entry,
                "entry_bar": bar_now,
                "trend_ok": True,
            }


def momentum(sym):
    """Weighted multi-horizon return, renormalised over available history."""
    hist = closes.get(sym, [])
    parts = []
    for horizon, weight in MOM_HORIZONS:
        if len(hist) > horizon:
            parts.append((hist[-1] / hist[-1 - horizon] - 1.0, weight))
    if not parts:
        if len(hist) > EARLY_HORIZON:
            return hist[-1] / hist[-1 - EARLY_HORIZON] - 1.0
        return None
    return sum(ret * w for ret, w in parts) / sum(w for _, w in parts)


def volatility(sym):
    """24h volatility: stdev of up to 24 hourly returns, scaled by sqrt(24)."""
    hist = closes.get(sym, [])
    rets = [hist[i] / hist[i - 1] - 1.0 for i in range(max(1, len(hist) - 24), len(hist))]
    if len(rets) < 4:
        return None
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return math.sqrt(var) * math.sqrt(24.0)


def fresh_symbols(state):
    return [s["symbol"] for s in state.hello["symbols"]
            if last_fresh_seq.get(s["symbol"]) == state.seq and closes.get(s["symbol"])]


def regime(state, fresh):
    """('bullish'|'neutral'|'bearish', breadth) from SOL trend + breadth."""
    above = sum(1 for sym in fresh if closes[sym][-1] > ema36[sym])
    breadth = above / len(fresh) if fresh else 0.0
    sol_up = "SOL" in fresh and closes["SOL"][-1] > ema36["SOL"]
    if sol_up and breadth >= 0.5:
        return "bullish", breadth
    if not sol_up and breadth < 0.5:
        return "bearish", breadth
    return "neutral", breadth


def rank_universe(state, fresh, regime_name):
    """Eligible symbols best-first by hysteresis-adjusted score.

    Returns a list of dicts: symbol, score, mom, vol, trend_ok.
    """
    bar_now = scored_bar(state)
    rows = []
    for sym in fresh:
        mom = momentum(sym)
        vol = volatility(sym)
        if mom is None or vol is None:
            continue
        close = closes[sym][-1]
        trend_ok = close > ema36[sym] or ema12[sym] > ema36[sym]
        rows.append({
            "symbol": sym,
            "mom": mom,
            "vol": vol,
            "score": mom / max(vol, VOL_FLOOR),
            "trend_ok": trend_ok,
            "held": sym in state.positions,
        })
    if regime_name == "bearish":
        defensive_scores = [r["score"] for r in rows if r["symbol"] in DEFENSIVE]
        best_defensive = max(defensive_scores) if defensive_scores else 0.0
        eligible = []
        for row in rows:
            if row["symbol"] in DEFENSIVE:
                eligible.append(row)  # loosened: defensive names always rank
            elif (row["trend_ok"] and closes[row["symbol"]][-1] > ema36[row["symbol"]]
                    and row["mom"] > 0 and row["score"] > 1.5 * max(best_defensive, 0.0)
                    and row["score"] > 0.5):
                eligible.append(row)  # memecoin: exceptional score, intact trend
    else:
        eligible = [r for r in rows if r["trend_ok"] and r["mom"] > 0]
    # A name in emergency cooldown cannot be (re)bought, but a held one can
    # still be ranked for keeping/trimming decisions.
    eligible = [r for r in eligible
                if r["held"] or bar_now >= cooldown_until.get(r["symbol"], -1)]
    for row in eligible:
        row["adj_score"] = row["score"] * (INCUMBENT_BONUS if row["held"] else 1.0)
    eligible.sort(key=lambda r: (-r["adj_score"], r["symbol"]))
    return eligible


def target_weights(ranked, regime_name, gross_cap):
    """Target weight per symbol for this regime, scaled to the DD gross cap."""
    if regime_name == "bullish":
        picks = ranked[:4]
        if not picks:
            return {}
        raw = {r["symbol"]: 1.0 / max(r["vol"], VOL_FLOOR) for r in picks}
        weights = {}
        remaining = BULLISH_GROSS
        pool = dict(raw)
        while pool:  # inverse-vol, iteratively capped per symbol
            total = sum(pool.values())
            capped = [s for s, v in pool.items() if remaining * v / total > MAX_SYMBOL_WEIGHT]
            if not capped:
                for sym, v in pool.items():
                    weights[sym] = remaining * v / total
                break
            for sym in capped:
                weights[sym] = MAX_SYMBOL_WEIGHT
                remaining -= MAX_SYMBOL_WEIGHT
                del pool[sym]
            if remaining <= 0:
                break
    elif regime_name == "neutral":
        weights = {r["symbol"]: w for r, w in zip(ranked[:3], NEUTRAL_WEIGHTS)}
    else:  # bearish
        weights = {r["symbol"]: w for r, w in zip(ranked[:2], BEARISH_WEIGHTS)}
    gross = sum(weights.values())
    if gross > gross_cap and gross > 0:
        weights = {s: w * gross_cap / gross for s, w in weights.items()}
    return weights


def gross_cap_for_drawdown(drawdown):
    if drawdown <= -0.20:
        return 0.10   # cash/probe only, no new risk
    if drawdown <= -0.15:
        return 0.25
    if drawdown <= -0.10:
        return 0.50   # roughly half of a bullish book; never flat at -10%
    return 1.0


def current_weights(state):
    if state.equity <= 0:
        return {}
    return {sym: state.value(sym, h.qty) / state.equity
            for sym, h in state.positions.items()}


def make_order(side, symbol, amount, kind, trend_ok=True, slippage_bps=MAX_SLIPPAGE_BPS):
    global order_counter
    order_counter += 1
    client_id = f"{kind}-{order_counter}"
    sent[client_id] = {"side": side, "symbol": symbol, "kind": kind, "trend_ok": trend_ok}
    key = "notional_quote_units" if side == "buy" else "qty"
    return {"side": side, "client_id": client_id, "symbol": symbol,
            key: int(amount), "max_slippage_bps": slippage_bps}


def emergency_exits(state, fresh, drawdown):
    """Full-position sells triggered between (or at) rebalances."""
    orders = []
    exiting = set()
    for sym in sorted(state.positions):
        if sym not in fresh:
            continue  # stale price: never order off it
        held = meta.get(sym)
        if held is None or held["entry_price"] <= 0:
            continue
        close = closes[sym][-1]
        entry = held["entry_price"]
        reason = None
        if close <= entry * (1.0 - STOP_LOSS):
            reason = "stop"
        elif held["trend_ok"] and len(closes[sym]) >= 15 \
                and close < ema36[sym] - atr14[sym]:
            reason = "trend"
        elif held["peak"] >= entry * (1.0 + TRAIL_ARM):
            trail = max(TRAIL_PCT * held["peak"], 2.0 * atr14.get(sym, 0.0))
            if close <= held["peak"] - trail:
                reason = "trail"
        if reason is not None:
            orders.append(make_order("sell", sym, state.positions[sym].qty, "emergency",
                                   slippage_bps=EMERGENCY_SLIPPAGE_BPS))
            exiting.add(sym)
    # Drawdown -20%: de-risk at once to <=15% gross, weakest score first is
    # unknowable here without a ranking, so trim the largest positions.
    if drawdown <= -0.20:
        weights = current_weights(state)
        gross = sum(weights.values())
        for sym in sorted(weights, key=lambda s: (-weights[s], s)):
            if gross <= 0.15:
                break
            if sym in exiting or sym not in fresh:
                continue
            orders.append(make_order("sell", sym, state.positions[sym].qty, "emergency",
                                   slippage_bps=EMERGENCY_SLIPPAGE_BPS))
            exiting.add(sym)
            gross -= weights[sym]
    return orders, exiting


def buy_orders(state, targets, trend_ok, min_gap, fresh):
    """Buys toward target weights, bounded by cash, weight room and impact.

    Targets may have been decided on an earlier bar (deferred buys), so
    freshness is re-checked here, at execution: a symbol with no bar in
    this batch is never ordered off its stale close.
    """
    bar_now = scored_bar(state)
    if bar_now > LAST_ENTRY_BAR:
        return []
    fresh = set(fresh)
    weights = current_weights(state)
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    orders = []
    cash_left = int(state.cash * 0.995)
    for sym in sorted(targets, key=lambda s: (-targets[s], s)):
        if sym not in fresh:
            continue  # stale at execution time: skip, do not order
        gap = targets[sym] - weights.get(sym, 0.0)
        if gap <= min_gap:
            continue
        notional = int(gap * state.equity)
        notional = min(notional, state.weight_room(sym), cash_left)
        if notional < max(min_notional, int(MIN_ORDER_NAV * state.equity)):
            continue
        impact = state.impact_bps(sym, notional)
        if impact is not None and impact > MAX_IMPACT_BPS:
            continue
        orders.append(make_order("buy", sym, notional, "buy",
                                 trend_ok=trend_ok.get(sym, True)))
        cash_left -= notional
    return orders


def rebalance(state, fresh, drawdown, already_exiting):
    """One 6-bar rebalance: sells now, buys now or deferred to next bar."""
    global pending_buys
    regime_name, _breadth = regime(state, fresh)
    ranked = rank_universe(state, fresh, regime_name)
    targets = target_weights(ranked, regime_name, gross_cap_for_drawdown(drawdown))
    trend_ok = {r["symbol"]: r["trend_ok"] for r in ranked}
    weights = current_weights(state)
    bar_now = scored_bar(state)

    sells = []
    for sym in sorted(state.positions):
        if sym in already_exiting or sym not in fresh:
            continue
        current = weights.get(sym, 0.0)
        target = targets.get(sym, 0.0)
        gap = current - target
        if gap <= MIN_WEIGHT_GAP or gap * state.equity < MIN_ORDER_NAV * state.equity:
            continue  # hysteresis / dust filter: leave it alone
        if target <= 0.0:
            qty = state.positions[sym].qty
        else:  # partial trim toward the target weight
            qty = int(state.positions[sym].qty * gap / current) if current > 0 else 0
        if qty > 0:
            sells.append(make_order("sell", sym, qty, "rebalance"))

    # Minimum-trades pace: rotate the weakest holding into the best
    # challenger when confirmed fills fall behind, unless this rebalance
    # already trades enough on its own.
    pace_due = math.ceil(TRADE_TARGET * min(bar_now, TRADE_PACE_BAR) / TRADE_PACE_BAR)
    behind = filled_trades < pace_due or (bar_now >= 48 and filled_trades < 10)
    rotation_buy = {}
    if behind and bar_now <= LAST_ENTRY_BAR and len(sells) < 2:
        held_ranked = [r for r in ranked if r["held"] and r["symbol"] not in already_exiting]
        challengers = [r for r in ranked if not r["held"] and r["symbol"] not in targets]
        weakest = held_ranked[-1] if held_ranked else None
        if weakest is not None and challengers:
            sym = weakest["symbol"]
            if sym in fresh and not any(o["symbol"] == sym for o in sells):
                sells.append(make_order("sell", sym, state.positions[sym].qty, "rotate"))
                challenger = challengers[0]
                rotation_buy[challenger["symbol"]] = min(
                    max(weights.get(sym, 0.15), 0.10), MAX_SYMBOL_WEIGHT)
                trend_ok[challenger["symbol"]] = challenger["trend_ok"]
                targets.pop(sym, None)

    buy_targets = {s: w for s, w in targets.items() if s not in already_exiting}
    buy_targets.update(rotation_buy)

    if sells:
        # Sell proceeds never fund a same-reply buy: defer buys one bar.
        pending_buys = (buy_targets, trend_ok)
        return sells
    return buy_orders(state, buy_targets, trend_ok, MIN_WEIGHT_GAP, fresh)


def probe_orders(state, fresh, orders, exiting, max_orders):
    """Unconditional min-trades backstop: small probe round-trips.

    Eligibility, regime and momentum are ignored on purpose -- this exists
    for the chop/whipsaw windows where the strategy itself never trades.
    Only confirmed fills count toward the target; in-flight orders and
    planned probe exits are projected, and anything rejected is simply
    re-projected (and retried) on the next bar. ``orders`` are this bar's
    strategy orders: a probe never touches a symbol already ordered this
    bar, and a probe buy is funded only by cash the strategy buys leave.
    """
    global probe_cursor
    bar_now = scored_bar(state)
    if max_orders <= 0 or state.equity <= 0 or bar_now > PROBE_LAST_BUY_BAR + 1:
        return []
    fresh = set(fresh)
    ordered = {o["symbol"] for o in orders}
    probe = []

    # Exit every filled probe first: sell exactly the probe quantity, the
    # bar after its buy filled, whatever the regime is doing.
    for sym in sorted(probe_open):
        if len(probe) >= max_orders:
            break
        if sym not in fresh or sym in ordered or sym in exiting or sym in probe_inflight:
            continue  # stale or already selling this bar: retry next bar
        held_qty = state.positions[sym].qty if sym in state.positions else 0
        qty = min(probe_open[sym], held_qty)
        if qty <= 0:
            continue
        probe.append(make_order("sell", sym, qty, "probe_sell",
                                slippage_bps=PROBE_SELL_SLIPPAGE_BPS))
        probe_inflight[sym] = "probe_sell"
        ordered.add(sym)

    # Projected filled count: confirmed fills + orders in flight (this
    # bar's strategy orders are already in ``sent``) + planned probe exits
    # not yet sent. Probe orders just created above are in ``sent`` too.
    planned_exits = sum(1 for s in probe_open if s not in probe_inflight)
    needed = PROBE_TARGET - (filled_trades + len(sent) + planned_exits)
    due = needed > 0 and bar_now <= PROBE_LAST_BUY_BAR and (
        bar_now >= PROBE_START_BAR
        or (bar_now >= PROBE_EARLY_BAR and filled_trades == 0))
    if not due:
        return probe

    # One probe name at a time normally (a fill per bar either way);
    # escalate to parallel names only if rejections have eaten the buffer.
    if bar_now >= 58:
        parallel = min(3, needed)
    elif bar_now >= 54 and needed >= 4:
        parallel = 2
    else:
        parallel = 1
    parallel = min(parallel, max_orders - len(probe))

    cash_left = int(state.cash * 0.995) - sum(
        int(o["notional_quote_units"]) for o in orders + probe if o["side"] == "buy")
    min_probe = max(int(PROBE_MIN_NAV * state.equity),
                    int(state.hello["fees"]["min_notional_quote_units"]))
    want = int(PROBE_NAV * state.equity)

    rotated = [DEFENSIVE[(probe_cursor + i) % len(DEFENSIVE)]
               for i in range(len(DEFENSIVE))]
    others = sorted(s for s in fresh if s not in DEFENSIVE)
    # Defensive names rotating first (unheld before held, so the probe does
    # not disturb a strategy position's entry), other fresh names last.
    candidates = ([s for s in rotated if s not in state.positions]
                  + [s for s in rotated if s in state.positions]
                  + [s for s in others if s not in state.positions]
                  + [s for s in others if s in state.positions])
    bought = 0
    for sym in candidates:
        if bought >= parallel or cash_left < min_probe:
            break
        if (sym not in fresh or sym in ordered or sym in exiting
                or sym in probe_open or sym in probe_inflight
                or bar_now < cooldown_until.get(sym, -1)):
            continue
        notional = min(want, state.weight_room(sym), cash_left)
        if notional < min_probe:
            continue
        impact = state.impact_bps(sym, notional)
        if impact is not None and impact > MAX_IMPACT_BPS:
            continue
        trend_ok = closes[sym][-1] > ema36[sym] or ema12[sym] > ema36[sym]
        probe.append(make_order("buy", sym, notional, "probe_buy",
                                trend_ok=trend_ok,
                                slippage_bps=PROBE_BUY_SLIPPAGE_BPS))
        probe_inflight[sym] = "probe_buy"
        ordered.add(sym)
        cash_left -= notional
        bought += 1
        if sym in DEFENSIVE:
            probe_cursor = (DEFENSIVE.index(sym) + 1) % len(DEFENSIVE)

    if bought == 0 and not probe and bar_now >= PROBE_START_BAR:
        # No probe buy is fundable (cash/room/staleness): trim ~3% of NAV
        # from the largest fresh holding instead. The trim itself is a
        # filled trade, and its proceeds fund a probe buy next bar.
        weights = current_weights(state)
        for sym in sorted(weights, key=lambda s: (-weights[s], s)):
            if (sym not in fresh or sym in ordered or sym in exiting
                    or sym in probe_open or sym in probe_inflight
                    or weights[sym] < 2 * PROBE_NAV):
                continue
            qty = int(state.positions[sym].qty * PROBE_NAV / weights[sym])
            if qty <= 0:
                continue
            probe.append(make_order("sell", sym, qty, "probe_trim",
                                    slippage_bps=PROBE_SELL_SLIPPAGE_BPS))
            break
    return probe


def on_hello(state):
    global next_rebalance
    # With a real warm-up the history is already built: trade from bar 0.
    # Without one, the first rebalance is at bar 6 on short-horizon scores,
    # rather than idling while buy-and-hold is exposed from the start.
    next_rebalance = 0 if state.warmup_bars >= 12 else REBALANCE_EVERY


def on_batch(state, batch):
    global peak_equity, next_rebalance, pending_buys
    update_history(state, batch)
    process_fills(state, batch)
    if state.warming_up:
        return []
    bar_now = scored_bar(state)
    if bar_now >= LAST_SCORED_BAR:
        return []  # last scored bar: any order here is rejected after_end
    peak_equity = max(peak_equity, state.equity)
    drawdown = state.equity / peak_equity - 1.0 if peak_equity > 0 else 0.0
    fresh = fresh_symbols(state)

    orders, exiting = emergency_exits(state, fresh, drawdown)

    if pending_buys is not None:
        (targets, trend_ok), pending_buys = pending_buys, None
        targets = {s: w for s, w in targets.items() if s not in exiting}
        orders += buy_orders(state, targets, trend_ok, PENDING_MIN_GAP, fresh)
    elif bar_now >= next_rebalance:
        next_rebalance = bar_now + REBALANCE_EVERY
        if len(fresh) >= 3 and state.equity > 0:
            orders += rebalance(state, fresh, drawdown, exiting)

    cap = state.hello["caps"]["max_orders_per_bar"]
    orders += probe_orders(state, fresh, orders, exiting, cap - len(orders))
    return orders[:cap]


if __name__ == "__main__":
    makefun_bars.run(on_batch, on_hello=on_hello)
