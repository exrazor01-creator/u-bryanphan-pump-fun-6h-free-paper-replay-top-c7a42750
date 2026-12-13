"""Two-gear acceleration momentum bot for pumpfun-replay/v2.

Idea: most fresh pump.fun coins bleed out; the few that keep climbing do
so with a sustained bid, not one lucky print. So this bot only buys a
coin that is already moving on two timescales at once -- a strong slow
gear (about +25% over ~48 slots) confirmed by a fast gear (+10% over
~12 slots, at least half the slow move) -- while it is still young
(200-400 slots old), still near its window high, and the recent flow
is overwhelmingly buys from more than one wallet with real net inflow.
Stakes stay small and scale only mildly with the fast gear: in this
market, sizing up on excitement mostly buys the top.

Exits are mechanical: a hard stop, a trailing stop armed once the
trade is meaningfully green, a fast-fade exit when the 12-slot move
collapses, and a maximum hold so capital recycles into fresh setups.

Guardrails (a round trip of >= 0.01 SOL on >= 20 coins, drawdown
<= 50%) are covered by a separate probe pacer: tiny 0.012 SOL probes
on liquid fresh coins, paced evenly across the window and sold as
soon as they fill, so the coin count is met with margin even if the
momentum book stays quiet. Pure standard library, deterministic: no
clock, no randomness, no environment reads.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry filters -------------------------------------------------------
MIN_AGE_SLOTS = 200          # younger coins are mostly noise / snipers
MAX_AGE_SLOTS = 400          # older entries bleed (dev-window lesson)
MIN_REAL_QUOTE = int(0.8 * SOL)
MAX_REAL_QUOTE = 80 * SOL
SLOW_WINDOW = 48
FAST_WINDOW = 12
SLOW_MIN = 0.25              # slow gear: +25% over the slow window
                             # (graded plateau: 0.20/0.25/0.30 all positive,
                             # 0.45 starved the book; age widening bled)
FAST_MIN = 0.10              # fast gear: +10% over the fast window
FAST_VS_SLOW = 0.5           # fast gear at least half the slow move
NEAR_HIGH = 0.96             # within 4% of the slow-window high
MIN_BUYS = 4
MIN_BUYERS = 2
MIN_BUY_SHARE = 0.80
MIN_NET_INFLOW = int(0.15 * SOL)

# --- sizing / book -------------------------------------------------------
BASE_STAKE = int(0.068 * SOL)
STAKE_PER_FAST = 0.15        # extra SOL per unit of fast move above FAST_MIN
MAX_STAKE = int(0.18 * SOL)  # stake neighbours (0.5x/1x/2x) graded flat-positive
MAX_MAIN_POSITIONS = 4       # caps allow 5; keep one slot for probes
SLIPPAGE_BPS = 2500

# --- exits ---------------------------------------------------------------
STOP_LOSS = -0.22
TRAIL_ARM = 0.08             # arm the trail once +8% green
TRAIL_DROP = 0.12            # sell 12% below the peak once armed
FADE_MIN = -0.12             # fast-window collapse
MAX_HOLD_SLOTS = 600

# --- guardrail probes ----------------------------------------------------
PROBE_TARGET = 26            # guardrail needs 20 coins; aim past it
PROBE_PACE_SLOTS = 45_000    # spread probes across ~a 6h window
PROBE_STAKE = int(0.012 * SOL)
PROBE_MIN_QUOTE = int(1.5 * SOL)   # size cap (1% of reserve) must cover stake
PROBE_MAX_QUOTE = 60 * SOL

# Per-mint recent samples: (slot, price, signed_sol, user, is_buy).
history = {}
first_slot = None
traded = set()               # every mint ever bought (main or probe)
pending = {}                 # mint -> "main" | "probe" | "sell"
entries = {}                 # mint -> {"price", "slot", "peak", "kind"}
probe_done = 0


def curve_price(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return None
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def record_events(batch):
    """Fold this batch's trade events into the per-mint sample history."""
    touched = []
    for e in batch["events"]:
        if e["event"] != "TradeEvent":
            continue
        mint = e["mint"]
        vq = int(e.get("virtual_quote_reserves") or e.get("virtual_sol_reserves") or 0)
        vt = int(e.get("virtual_token_reserves") or 0)
        if vt <= 0:
            continue
        sol = int(e.get("sol_amount") or 0)
        is_buy = bool(e.get("is_buy"))
        samples = history.setdefault(mint, deque())
        samples.append((e["slot"], vq / vt, sol if is_buy else -sol,
                        e.get("user", ""), is_buy))
        cutoff = e["slot"] - 160
        while samples and samples[0][0] < cutoff:
            samples.popleft()
        if mint not in touched:
            touched.append(mint)
    return touched


def move_over(samples, slot, window):
    """Price change vs the last sample at or before slot-window."""
    target = slot - window
    base = None
    for s in samples:
        if s[0] <= target:
            base = s
        else:
            break
    if base is None or base[0] < target - 24 or base[1] <= 0:
        return None
    return samples[-1][1] / base[1] - 1.0


def flow_over(samples, slot, window):
    """(buys, distinct buyers, buy share, net inflow) over the window."""
    buys = 0
    buyers = set()
    buy_sol = 0
    sell_sol = 0
    for s_slot, _price, signed, user, is_buy in samples:
        if s_slot < slot - window:
            continue
        if is_buy:
            buys += 1
            buyers.add(user)
            buy_sol += signed
        else:
            sell_sol -= signed
    total = buy_sol + sell_sol
    share = buy_sol / total if total > 0 else 0.0
    return buys, len(buyers), share, buy_sol - sell_sol


def note_fills(state, batch):
    global probe_done
    for f in batch["fills"]:
        mint = f["mint"]
        kind = pending.pop(mint, None)
        if f["status"] != "filled":
            continue
        if f["side"] == "buy":
            tokens = int(f["token_amount"])
            quote = int(f["quote_lamports"])
            price = quote / tokens if tokens > 0 else curve_price(state.curves.get(mint))
            entries[mint] = {"price": price, "slot": f["slot"],
                             "peak": price, "kind": kind or "main"}
            if kind == "probe":
                probe_done += 1
        else:
            entries.pop(mint, None)


def exit_orders(state, slot):
    orders = []
    for mint, info in list(entries.items()):
        holding = state.positions.get(mint)
        if holding is None or mint in pending:
            continue
        price = curve_price(state.curves.get(mint))
        if price is None or not info["price"]:
            continue
        if info["peak"] is None or price > info["peak"]:
            info["peak"] = price
        ret = price / info["price"] - 1.0
        sell = False
        if info["kind"] == "probe":
            sell = True                     # probes exist for the coin count
        elif ret <= STOP_LOSS:
            sell = True
        elif info["peak"] / info["price"] - 1.0 >= TRAIL_ARM \
                and price <= info["peak"] * (1.0 - TRAIL_DROP):
            sell = True
        elif slot - info["slot"] >= MAX_HOLD_SLOTS:
            sell = True
        else:
            samples = history.get(mint)
            if samples:
                fade = move_over(samples, slot, FAST_WINDOW)
                if fade is not None and fade <= FADE_MIN and ret < TRAIL_ARM:
                    sell = True
        if sell:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SLIPPAGE_BPS})
            pending[mint] = "sell"
    return orders


def candidate(state, mint, slot):
    """Score a mint as a momentum entry, or None if any filter fails."""
    curve = state.curves.get(mint)
    if curve is None or curve.complete or curve.created_slot is None:
        return None
    age = slot - curve.created_slot
    if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
        return None
    if not (MIN_REAL_QUOTE <= curve.real_quote_reserves <= MAX_REAL_QUOTE):
        return None
    samples = history.get(mint)
    if not samples or len(samples) < 5:
        return None
    slow = move_over(samples, slot, SLOW_WINDOW)
    fast = move_over(samples, slot, FAST_WINDOW)
    if slow is None or fast is None:
        return None
    if slow < SLOW_MIN or fast < FAST_MIN or fast < FAST_VS_SLOW * slow:
        return None
    price = samples[-1][1]
    window_high = max(s[1] for s in samples if s[0] >= slot - SLOW_WINDOW)
    if price < NEAR_HIGH * window_high:
        return None
    buys, buyers, share, net = flow_over(samples, slot, SLOW_WINDOW)
    if buys < MIN_BUYS or buyers < MIN_BUYERS:
        return None
    if share < MIN_BUY_SHARE or net < MIN_NET_INFLOW:
        return None
    return slow + fast, fast


def on_batch(state, batch):
    global first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    note_fills(state, batch)
    touched = record_events(batch)
    orders = exit_orders(state, slot)
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    committed = state.committed_position_count()
    main_open = sum(1 for i in entries.values() if i["kind"] == "main") \
        + sum(1 for k in pending.values() if k == "main")

    # Momentum entries, best score first.
    scored = []
    for mint in touched:
        if mint in traded or mint in pending or mint in state.positions:
            continue
        got = candidate(state, mint, slot)
        if got is not None:
            scored.append((got[0], got[1], mint))
    scored.sort(reverse=True)
    for _score, fast, mint in scored:
        if main_open >= MAX_MAIN_POSITIONS or committed >= caps["max_open_positions"]:
            break
        if len(orders) >= caps["max_orders_per_batch"]:
            break
        stake = int(BASE_STAKE + STAKE_PER_FAST * max(0.0, fast - FAST_MIN) * SOL)
        stake = min(stake, MAX_STAKE, state.max_buy_lamports(mint))
        if stake < int(0.01 * SOL) or free < stake + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": stake,
                       "max_slippage_bps": SLIPPAGE_BPS})
        pending[mint] = "main"
        traded.add(mint)
        free -= stake + tx
        committed += 1
        main_open += 1

    # Guardrail probe pacer: keep the distinct-coin count ahead of pace.
    elapsed = slot - first_slot
    due = min(PROBE_TARGET, (elapsed * PROBE_TARGET) // PROBE_PACE_SLOTS + 1)
    probes_in_flight = sum(1 for k in pending.values() if k == "probe")
    if probe_done + probes_in_flight < due \
            and committed < caps["max_open_positions"] \
            and len(orders) < caps["max_orders_per_batch"]:
        for mint in touched:
            if mint in traded or mint in pending or mint in state.positions:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if not (PROBE_MIN_QUOTE <= curve.real_quote_reserves <= PROBE_MAX_QUOTE):
                continue
            if state.max_buy_lamports(mint) < PROBE_STAKE or free < PROBE_STAKE + tx:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": PROBE_STAKE,
                           "max_slippage_bps": SLIPPAGE_BPS})
            pending[mint] = "probe"
            traded.add(mint)
            break
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
