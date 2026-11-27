"""Surge Rider: a momentum bot for the pump.fun bonding-curve replay.

Protocol: agent-fun/replay/v2. The harness sends a ``hello`` message once, then one
``batch`` per slot: the batch carries the market events of that slot, the marks
(reserves), the fills of our earlier orders and the account. Every batch gets
exactly one reply: the list of ``orders`` we want placed (buys and sells). The
bot is deterministic by construction: no clock, no environment, no randomness,
and iteration only over insertion-ordered dicts fed by the batch stream, so two
executions of the same replay produce byte-identical action logs.

Strategy, in one paragraph: every curve keeps a short rolling tape of its
recorded trades. A curve becomes a buy when it is mature (old enough that the
fresh-launch dump is usually over) and its recent tape shows accelerating buy
pressure -- net SOL flowing in, several distinct buyers, a price rising but not
yet run away, sitting near its window high, with more inflow in the newer half
of the window than in the older half. The first buy is small; the position is
then pyramided into strength only, adding while the price is at or above the
last buy and the position is up, up to a fixed stake. A position is sold whole
on the first of a stop loss against cost, a trailing stop from its best close
value, a fade of net flow, one very large recorded sell, or a time limit. The
replay closes a completed curve and flattens what is left at the end, so
holding to completion is a valid exit too.

Guardrails: the run must end with a round trip of at least 0.01 SOL on each of
at least 20 coins and a maximum drawdown of 50% or less. When the bot's own
fills or coins lag a pace set in block time, it opens tiny probe round trips
(buy 0.01 SOL, sell it as soon as the buy lands) until it is back on pace.

Standard library only. The grader runs it as ``python3 -P -s /bot/main.py``
with ``PYTHONHASHSEED=0``; the vendor shim (vendor/makefun_bot.py) is the
kit's own Python SDK, copied byte for byte as the kit instructs.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

LAMPORTS = 1_000_000_000
CURVE_FEE = 0.0125  # the bonding curve keeps 1.25% of a sell's proceeds

# --- entry signal -----------------------------------------------------------
WINDOW_SLOTS = 30       # lookback window for the entry signal, in slots
MIN_NET_SOL = 0.8       # net buy SOL (buys minus sells) over the window
MIN_BUYS = 3            # buy trades in the window
MIN_BUYERS = 4          # distinct buying wallets in the window
MIN_UP = 0.04           # price now over price at window start, minus 1
MAX_UP = 1.2            # upper bound on that rise: skip curves already run away
ACCEL = 1.0             # newer-half net inflow must be at least this x older half
NEAR_HIGH = 0.95        # price now at least this share of the window high
MIN_AGE_SLOTS = 400     # slots since CreateEvent before an entry is allowed
MIN_RQ_SOL = 1.5        # curve real SOL bounds at entry
MAX_RQ_SOL = 80.0

# --- sizing -----------------------------------------------------------------
INITIAL_SOL = 0.05      # first buy of a position
ADD_SOL = 0.20          # each add-on buy while pyramiding
STAKE_SOL = 1.50        # most SOL put into one position in total
MIN_BUY_SOL = 0.01      # smallest buy worth sending (also the guardrail trip size)
BUY_SLIP_BPS = 1500     # slippage on buys; sells always go out at 10000
SELL_SLIP_BPS = 10000

# --- exits ------------------------------------------------------------------
STOP_LOSS = 0.20        # sell when value falls to cost * (1 - STOP_LOSS)
TRAIL = 0.25            # sell when value falls this far from its peak
TRAIL_ARM = 0.05        # trailing stop arms once value reached cost * (1 + TRAIL_ARM)
FADE_WINDOW = 15        # exit when net SOL over this window falls below FADE_NET_SOL
FADE_NET_SOL = -0.5
BIG_SELL_SOL = 5.0      # exit on any single recorded sell of at least this many SOL
MAX_HOLD_SLOTS = 1200   # exit after this many slots held...
HOLD_IF_UP = 0.10       # ...unless the position is up at least this much
COOLDOWN_SLOTS = 150   # slots to wait after an exit before re-buying the curve
MAX_ENTRIES = 2         # most entries per curve over the run

# --- portfolio --------------------------------------------------------------
MAX_MAIN = 5            # most momentum positions open at once
MAX_EXPOSURE_SOL = 6.0  # most SOL at cost across all positions at once

# --- guardrail pacing -------------------------------------------------------
TARGET_COINS = 25       # pace targets: fills and coins the run should reach
TARGET_FILLS = 240
PACE_SECS = 21600       # pace horizon in block-time seconds (the 6h final window)
PROBE_SOL = 0.01
MAX_PROBES = 1

KEEP_SLOTS = max(WINDOW_SLOTS, FADE_WINDOW) + 5  # how much tape to keep


class Tape:
    """The rolling trade tape of one curve."""

    __slots__ = ("created", "trades", "entries", "last_exit")

    def __init__(self):
        self.created = None      # slot of its CreateEvent, None until seen
        self.trades = []         # (slot, is_buy, sol, user, price) in arrival order
        self.entries = 0         # entries opened on this curve so far
        self.last_exit = -10 ** 12  # slot of the last exit (for the cooldown)


class Held:
    """A momentum position we opened and have not closed yet."""

    __slots__ = ("opened", "peak", "invested", "exiting", "filled",
                 "last_add_price", "last_value")

    def __init__(self, opened, invested, last_add_price):
        self.opened = opened
        self.peak = 0.0          # best close value seen, in SOL
        self.invested = invested  # SOL sent in buys for this position
        self.exiting = False
        self.filled = False      # some buy of this position filled
        self.last_add_price = last_add_price  # price when the last buy was decided
        self.last_value = 0.0    # close value at the latest batch, in SOL


class SurgeRider:
    """Momentum bot: buy accelerating inflow, pyramid into strength, exit fast."""

    def __init__(self):
        self.tapes = {}          # mint -> Tape, first-seen order
        self.held = {}           # mint -> Held
        self.probes = {}         # mint -> bool (False while buying, True once selling)
        self.my_fills = 0        # our own filled orders (harness closes excluded)
        self.my_coins = set()    # coins our fills were on (membership only)
        self.first_time = None   # block time of the first event seen
        self.last_time = None

    # -- helpers -------------------------------------------------------------
    def tape_of(self, mint):
        tape = self.tapes.get(mint)
        if tape is None:
            tape = Tape()
            self.tapes[mint] = tape
        return tape

    def entry_signal(self, tape, now, rq_sol):
        """True when the tape shows accelerating buy pressure worth entering."""
        if rq_sol < MIN_RQ_SOL or rq_sol > MAX_RQ_SOL:
            return False
        if tape.created is None or now - tape.created < MIN_AGE_SLOTS:
            return False
        start = now - WINDOW_SLOTS
        mid = now - WINDOW_SLOTS // 2
        buy_sol = 0.0
        sell_sol = 0.0
        buys = 0
        net_old = 0.0
        net_new = 0.0
        start_price = -1.0
        high = 0.0
        last = 0.0
        buyers = {}
        for slot, is_buy, sol, user, price in tape.trades:
            if slot <= start:
                start_price = price
                continue
            if start_price < 0:
                start_price = price
            signed = sol if is_buy else -sol
            if slot <= mid:
                net_old += signed
            else:
                net_new += signed
            if is_buy:
                buy_sol += sol
                buys += 1
                buyers[user] = buyers.get(user, 0.0) + sol
            else:
                sell_sol += sol
            if price > high:
                high = price
            last = price
        if buys < MIN_BUYS or len(buyers) < MIN_BUYERS:
            return False
        if buy_sol - sell_sol < MIN_NET_SOL:
            return False
        if start_price <= 0:
            return False
        up = last / start_price - 1.0
        if up < MIN_UP or up > MAX_UP:
            return False
        if last < high * NEAR_HIGH:
            return False
        if net_new <= 0 or net_new < ACCEL * net_old:
            return False
        return True

    def flow(self, tape, now, window):
        """Net recorded SOL (buys minus sells) over the last `window` slots."""
        net = 0.0
        for slot, is_buy, sol, _user, _price in reversed(tape.trades):
            if slot <= now - window:
                break
            net += sol if is_buy else -sol
        return net

    # -- the batch callback --------------------------------------------------
    def on_batch(self, state, batch):
        now = batch["slot"]
        # Count our own fills (client ids starting with "_" are harness closes).
        for fill in batch["fills"]:
            if fill["status"] == "filled" and not fill["client_id"].startswith("_"):
                self.my_fills += 1
                self.my_coins.add(fill["mint"])

        # Fold the batch's events into the tapes, in arrival order.
        traded = {}             # mint -> True, first-traded order (insertion ordered)
        big_sell = set()        # mints with one very large recorded sell this batch
        for event in batch["events"]:
            block_time = event.get("block_time")
            if isinstance(block_time, int):
                if self.first_time is None:
                    self.first_time = block_time
                if self.last_time is None or block_time > self.last_time:
                    self.last_time = block_time
            kind = event["event"]
            mint = event["mint"]
            if kind == "CreateEvent":
                self.tape_of(mint).created = event["slot"]
            elif kind == "TradeEvent":
                tape = self.tape_of(mint)
                sol = int(event["sol_amount"]) / LAMPORTS
                price = int(event["virtual_quote_reserves"]) / int(event["virtual_token_reserves"])
                tape.trades.append((event["slot"], bool(event["is_buy"]), sol,
                                    event["user"], price))
                traded[mint] = True
                if not event["is_buy"] and sol >= BIG_SELL_SOL:
                    big_sell.add(mint)
        # Trim the tapes we touched to the window we still need.
        for mint in traded:
            tape = self.tapes[mint]
            cut = 0
            while cut < len(tape.trades) and tape.trades[cut][0] <= now - KEEP_SLOTS:
                cut += 1
            if cut:
                del tape.trades[:cut]

        marks = {m["mint"]: m for m in batch["marks"]}
        pending_by_mint = {}
        sell_pending = set()
        for pending in state.pending.values():
            order = pending.order
            pending_by_mint[order["mint"]] = pending_by_mint.get(order["mint"], 0) + 1
            if order["side"] == "sell":
                sell_pending.add(order["mint"])

        caps = state.hello["caps"]
        cap_orders = caps["max_orders_per_batch"]
        tx_sol = state.tx_fee_lamports() / LAMPORTS
        orders = []

        def curve_price(mint):
            """(price, real SOL) of a curve from its mark, else its reserves."""
            mark = marks.get(mint)
            curve = state.curves.get(mint)
            if mark is not None:
                vq = int(mark["virtual_quote_reserves"])
                vt = int(mark["virtual_token_reserves"])
                rq = int(mark["real_quote_reserves"]) / LAMPORTS
            elif curve is not None:
                vq = curve.virtual_quote_reserves
                vt = curve.virtual_token_reserves
                rq = curve.real_quote_reserves / LAMPORTS
            else:
                return None, None
            if vt <= 0:
                return None, None
            return vq / vt, rq

        def close_value(mint, tokens):
            """What a holding of `tokens` sells for now, in SOL, fees deducted."""
            price, _rq = curve_price(mint)
            if price is None:
                return None
            mark = marks.get(mint)
            curve = state.curves.get(mint)
            if mark is not None:
                vq = int(mark["virtual_quote_reserves"])
                vt = int(mark["virtual_token_reserves"])
            else:
                vq = curve.virtual_quote_reserves
                vt = curve.virtual_token_reserves
            return (tokens * vq) / (vt + tokens) / LAMPORTS * (1.0 - CURVE_FEE) - tx_sol

        # --- exits first ----------------------------------------------------
        for mint, held in list(self.held.items()):
            pos = state.positions.get(mint)
            curve = state.curves.get(mint)
            if pos is None:
                if mint not in pending_by_mint:
                    del self.held[mint]
                    tape = self.tape_of(mint)
                    if held.filled:
                        tape.last_exit = now
                    else:
                        tape.entries -= 1
                continue
            held.filled = True
            if curve is None or curve.complete:
                continue
            value = close_value(mint, pos.token_amount)
            if value is None:
                continue
            cost = pos.cost_lamports / LAMPORTS
            if value > held.peak:
                held.peak = value
            held.last_value = value
            tape = self.tape_of(mint)
            exit_now = held.exiting
            if not exit_now and value < cost * (1.0 - STOP_LOSS):
                exit_now = True
            if (not exit_now and held.peak >= cost * (1.0 + TRAIL_ARM)
                    and value < held.peak * (1.0 - TRAIL)):
                exit_now = True
            if not exit_now and self.flow(tape, now, FADE_WINDOW) < FADE_NET_SOL:
                exit_now = True
            if not exit_now and mint in big_sell:
                exit_now = True
            if (not exit_now and now - held.opened > MAX_HOLD_SLOTS
                    and value < cost * (1.0 + HOLD_IF_UP)):
                exit_now = True
            if not exit_now:
                continue
            held.exiting = True
            if mint in sell_pending:
                continue
            if len(orders) >= cap_orders:
                break
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": pos.token_amount,
                           "max_slippage_bps": SELL_SLIP_BPS})

        # --- probe round trips: sell the whole probe once its buy has landed --
        for mint, selling in list(self.probes.items()):
            pos = state.positions.get(mint)
            curve = state.curves.get(mint)
            if pos is None:
                if mint not in pending_by_mint:
                    del self.probes[mint]
                continue
            if curve is None or curve.complete or mint in pending_by_mint:
                continue
            if len(orders) >= cap_orders:
                break
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": pos.token_amount,
                           "max_slippage_bps": SELL_SLIP_BPS})
            if not selling:
                self.probes[mint] = True

        # --- entries and pyramid adds ---------------------------------------
        free = state.free_cash_lamports() / LAMPORTS
        slots_left = caps["max_open_positions"] - state.committed_position_count()
        main_left = MAX_MAIN - len(self.held)
        exposure = 0.0
        for mint, held in self.held.items():
            pos = state.positions.get(mint)
            cost = pos.cost_lamports / LAMPORTS if pos is not None else 0.0
            exposure += max(held.invested, cost)
        for mint in traded:
            if len(orders) >= cap_orders:
                break
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if mint in pending_by_mint or mint in self.probes:
                continue
            tape = self.tapes[mint]
            held = self.held.get(mint)
            price, rq_sol = curve_price(mint)
            if price is None or rq_sol is None:
                continue
            if held is None:
                if slots_left <= 0 or main_left <= 0:
                    continue
                if tape.entries >= MAX_ENTRIES or now - tape.last_exit < COOLDOWN_SLOTS:
                    continue
                if not self.entry_signal(tape, now, rq_sol):
                    continue
                want = min(INITIAL_SOL, STAKE_SOL)
            else:
                # Pyramid into strength only: up from the last buy, still flowing in.
                if held.exiting or not held.filled:
                    continue
                if held.invested >= STAKE_SOL - MIN_BUY_SOL:
                    continue
                pos = state.positions.get(mint)
                if pos is None:
                    continue
                if price < held.last_add_price:
                    continue
                # Add only while net SOL still flows in over the entry window.
                if self.flow(tape, now, WINDOW_SLOTS) < 0.0:
                    continue
                if rq_sol > MAX_RQ_SOL:
                    continue
                want = min(ADD_SOL, STAKE_SOL - held.invested)
            cap_sol = state.max_buy_lamports(mint) / LAMPORTS
            amount = min(cap_sol, want, MAX_EXPOSURE_SOL - exposure)
            if amount > free - tx_sol:
                amount = free - tx_sol
            if amount < MIN_BUY_SOL:
                continue
            lamports = int(amount * LAMPORTS)
            orders.append({"side": "buy", "mint": mint, "quote_lamports": lamports,
                           "max_slippage_bps": BUY_SLIP_BPS})
            free -= amount + tx_sol
            exposure += amount
            if held is None:
                self.held[mint] = Held(now, amount, price)
                tape.entries += 1
                slots_left -= 1
                main_left -= 1
            else:
                held.invested += amount
                held.last_add_price = price

        # --- guardrail pacing: open a probe when fills or coins lag the pace -
        if (len(self.probes) < MAX_PROBES and slots_left > 0
                and self.first_time is not None and self.last_time is not None):
            pace = min(1.0, (self.last_time - self.first_time) / PACE_SECS)
            need_coins = len(self.my_coins) < math.ceil(TARGET_COINS * pace)
            need_fills = self.my_fills < math.ceil(TARGET_FILLS * pace)
            if need_coins or need_fills:
                min_rq = PROBE_SOL * 10000 / caps["max_order_bps_of_real_reserve"]
                for mint in traded:
                    if len(orders) >= cap_orders or len(self.probes) >= MAX_PROBES:
                        break
                    if (mint in self.held or mint in self.probes
                            or mint in pending_by_mint or mint in state.positions):
                        continue
                    if need_coins and not need_fills and mint in self.my_coins:
                        continue
                    curve = state.curves.get(mint)
                    if curve is None or curve.complete:
                        continue
                    if curve.real_quote_reserves / LAMPORTS < min_rq * 1.5:
                        continue
                    if free < PROBE_SOL + 2 * tx_sol:
                        break
                    orders.append({"side": "buy", "mint": mint,
                                   "quote_lamports": int(PROBE_SOL * LAMPORTS),
                                   "max_slippage_bps": BUY_SLIP_BPS})
                    self.probes[mint] = False
                    free -= PROBE_SOL + tx_sol
        return orders


BOT = SurgeRider()


def on_batch(state, batch):
    return BOT.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
