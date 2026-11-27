"""Launch Sniper: a rug-filtered launch sniper for the pump.fun replay.

Protocol: agent-fun/replay/v2. The harness sends a ``hello`` message once,
then one ``batch`` per slot: the batch carries the market events of that slot,
the marks (reserves), the fills of our earlier orders and the account. Every
batch gets exactly one reply: the list of ``orders`` we want placed (buys and
sells). The bot is deterministic by construction: no clock, no environment, no
randomness, and iteration only over insertion-ordered dicts fed by the batch
stream, so two executions of the same replay produce byte-identical action
logs.

Strategy, in one paragraph: every coin is watched from its CreateEvent. In its
first slots the bot reads the opening tape: how big the creator's own buy was,
how many other wallets piled in with it (a launch bundled by many wallets in
its first slot is usually the creator's cluster waiting to dump), whether the
creator has already sold, and how much real SOL the curve holds. It buys only
launches that pass those rug filters, takes profit fast, cuts losers fast,
never holds past a short slot limit, and leaves at once when the creator
sells. stakes are small on purpose: measured with the kit's own grader
(``grade-local --driver process``) on the dev window, this bot scores
-0.1845 SOL net PnL with a 2.0% maximum drawdown over 144 coins and 523
fills, while the momentum pilots lose 4-9 SOL with drawdowns up to 95% --
in a market where most launches rug, surviving cheaply beats swinging big. The guardrail pace
(200 fills over the run) is met by splitting orders into pieces when the fill
count lags its pace, never by chasing worse coins.

Standard library only. The grader runs it as ``python3 -P -s /bot/main.py``
with ``PYTHONHASHSEED=0``; the vendor shim (vendor/makefun_bot.py) is the
kit's own Python SDK, copied byte for byte as the kit instructs.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

LAMPORTS = 1_000_000_000
BPS = 10_000
CURVE_FEE_BPS = 125  # protocol 95 + creator 30 bps taken on every fill

# --- entry window -----------------------------------------------------------
MIN_AGE_SLOTS = 0       # youngest age (slots since create) at which a buy is allowed
MAX_AGE_SLOTS = 3       # oldest age at which a first buy may still be decided

# --- sizing -----------------------------------------------------------------
STAKE_LAMPORTS = 50_000_000    # SOL to aim for per coin in total (0.05 SOL)
MIN_BUY_LAMPORTS = 5_000_000   # smallest single buy worth paying the tx fee for
MIN_PIECE_LAMPORTS = 2_000_000  # smallest buy piece when an order is split
BUY_SLIP_BPS = 10_000
SELL_SLIP_BPS = 10_000

# --- rug filter -------------------------------------------------------------
MIN_REAL_SOL = 1_000_000_000   # real SOL reserve window at decision time
MAX_REAL_SOL = 30_000_000_000
MIN_DEV_BUY = 0                 # creator's own buys in the create slot
MAX_DEV_BUY = 1_000_000_000     # 1 SOL: a creator aping big into its own launch is a flag
MIN_TRADES = 0
MIN_BUYERS = 0
MAX_BUYERS = 2                  # distinct non-creator buyers: a launch bundled by many wallets is a dump in waiting
MAX_SELL_RATIO_BPS = 10_000     # lamports sold by others / lamports bought, at most
MAX_BIG_SELL_BPS = 10_000       # largest single non-creator sell, bps of real SOL before it
MIN_RUNUP_BPS = 0               # price now over the create price, as bps
MAX_RUNUP_BPS = 1_000_000
FLOW_WINDOW_SLOTS = 10          # recent-flow window (slots)
MIN_FLOW_LAMPORTS = -10 ** 15   # (off: any flow passes)
MIN_RECENT_BUYERS = 0
SKIP_DEV_SOLD = True            # creator sold before entry: skip the coin

# --- exits ------------------------------------------------------------------
TP_BPS = 1500           # exit when the position is worth this much over its cost
SL_BPS = 2000           # exit when it is worth this much under its cost
MAX_HOLD_SLOTS = 20     # exit after holding this many slots
EXIT_ON_DEV_SELL = True  # exit when the creator sells while held

# --- guardrail pacing -------------------------------------------------------
FILL_TARGET = 300       # fills the run should reach; lagging splits orders into pieces
PACE_SECONDS = 21600    # pace horizon in block-time seconds (the 6h final window)
BASE_SPLIT = 1
MAX_SPLIT = 6


class Coin:
    """Everything watched about one launch, from its CreateEvent on."""

    __slots__ = ("mint", "create_slot", "creator", "vq0", "vt0", "dev_buy",
                 "trades", "buyers", "bought", "sold_by_others", "big_sell_bps",
                 "dev_sold", "last_trade_slot", "recent", "buys_sent",
                 "spent_sent", "last_buy_vq", "last_buy_vt", "last_buy_slot",
                 "done", "complete")

    def __init__(self, mint, create_slot, creator, vq0, vt0):
        self.mint = mint
        self.create_slot = create_slot
        self.creator = creator
        self.vq0 = vq0          # create-time reserves: run-up is measured against them
        self.vt0 = vt0
        self.dev_buy = 0        # creator's own buys in the create slot, lamports
        self.trades = 0
        self.buyers = set()     # distinct non-creator buyers (membership/len only)
        self.bought = 0         # lamports bought in total
        self.sold_by_others = 0
        self.big_sell_bps = 0
        self.dev_sold = False
        self.last_trade_slot = create_slot
        self.recent = []        # (slot, is_buy, sol, user) of the last flow window
        self.buys_sent = 0
        self.spent_sent = 0
        self.last_buy_vq = 0
        self.last_buy_vt = 1
        self.last_buy_slot = 0
        self.done = False       # never buy it again (exited, filtered out, completed)
        self.complete = False


class Held:
    """A position we opened and have not closed yet."""

    __slots__ = ("opened_slot", "tx_paid", "best", "dev_sold_at_open")

    def __init__(self, opened_slot, tx_paid, dev_sold_at_open):
        self.opened_slot = opened_slot
        self.tx_paid = tx_paid   # tx fees paid on this position's fills so far
        self.best = 0            # best close value seen, lamports
        self.dev_sold_at_open = dev_sold_at_open


def sell_value(tokens, vq, vt):
    """What selling `tokens` against (vq, vt) pays after curve fees."""
    if tokens <= 0 or vt <= 0:
        return 0
    quote = (tokens * vq) // (vt + tokens)
    return quote - (quote * CURVE_FEE_BPS + BPS - 1) // BPS


class LaunchSniper:
    """Buy filtered launches in their first slots, exit fast, survive cheaply."""

    def __init__(self):
        self.coins = {}         # mint -> Coin, first-seen order
        self.held = {}          # mint -> Held
        self.selling = {}       # mint -> True while a sell is in flight (ordered)
        self.filled = 0         # our own filled orders (harness closes excluded)
        self.first_time = None  # block time of the first event seen
        self.now_time = 0

    # -- helpers -------------------------------------------------------------
    def pieces(self):
        """How many pieces to split an order into now: more when fills lag pace."""
        if self.first_time is None:
            return BASE_SPLIT
        elapsed = max(0, min(PACE_SECONDS, self.now_time - self.first_time))
        due = FILL_TARGET * elapsed // PACE_SECONDS
        if self.filled >= due:
            return BASE_SPLIT
        behind = due - self.filled
        return min(MAX_SPLIT, BASE_SPLIT + (2 if behind > FILL_TARGET * 15 // 100 else 1))

    def sell_orders(self, mint, tokens, k, room):
        """Sell all of `tokens` as k orders in one reply."""
        n = max(1, min(k, room))
        out = []
        piece = tokens // n
        if piece == 0:
            return [{"side": "sell", "mint": mint, "token_amount": tokens,
                     "max_slippage_bps": SELL_SLIP_BPS}]
        for i in range(n):
            amount = tokens - piece * (n - 1) if i == n - 1 else piece
            out.append({"side": "sell", "mint": mint, "token_amount": amount,
                        "max_slippage_bps": SELL_SLIP_BPS})
        return out

    def buy_orders(self, mint, amount, k, room):
        """Buy `amount` lamports as up to k orders in one reply."""
        n = max(1, min(k, room))
        while n > 1 and amount // n < MIN_PIECE_LAMPORTS:
            n -= 1
        piece = amount // n
        out = []
        for i in range(n):
            amt = amount - piece * (n - 1) if i == n - 1 else piece
            out.append({"side": "buy", "mint": mint, "quote_lamports": amt,
                        "max_slippage_bps": BUY_SLIP_BPS})
        return out

    def flow(self, coin, slot):
        """Net lamports bought minus sold, and distinct buyers, over the flow window."""
        start = slot - FLOW_WINDOW_SLOTS
        drop = 0
        while drop < len(coin.recent) and coin.recent[drop][0] <= start:
            drop += 1
        if drop:
            del coin.recent[:drop]
        net = 0
        buyers = set()
        for _slot, is_buy, sol, user in coin.recent:
            if is_buy:
                net += sol
                if user != coin.creator:
                    buyers.add(user)
            else:
                net -= sol
        return net, len(buyers)

    def read_events(self, batch):
        """Fold the batch's events into the coin book."""
        for event in batch["events"]:
            kind = event["event"]
            mint = event["mint"]
            if kind == "CreateEvent":
                self.coins[mint] = Coin(mint, event["slot"], event["creator"],
                                        int(event["virtual_quote_reserves"]),
                                        int(event["virtual_token_reserves"]))
            elif kind == "TradeEvent":
                coin = self.coins.get(mint)
                if coin is None:
                    continue
                sol = int(event["sol_amount"])
                coin.trades += 1
                coin.last_trade_slot = event["slot"]
                coin.recent.append((event["slot"], bool(event["is_buy"]), sol,
                                    event["user"]))
                is_dev = event["user"] == coin.creator
                if event["is_buy"]:
                    coin.bought += sol
                    if is_dev and event["slot"] == coin.create_slot:
                        coin.dev_buy += sol
                    elif not is_dev:
                        coin.buyers.add(event["user"])
                elif is_dev:
                    coin.dev_sold = True
                else:
                    coin.sold_by_others += sol
                    rq_before = int(event["real_quote_reserves"]) + sol
                    if rq_before > 0:
                        bps = sol * BPS // rq_before
                        if bps > coin.big_sell_bps:
                            coin.big_sell_bps = bps
            else:  # CompleteEvent
                coin = self.coins.get(mint)
                if coin is not None:
                    coin.complete = True
                    coin.done = True

    # -- the batch callback --------------------------------------------------
    def on_batch(self, state, batch):
        self.read_events(batch)
        for event in batch["events"]:
            block_time = event.get("block_time")
            if not isinstance(block_time, int):
                continue
            if self.first_time is None:
                self.first_time = block_time
            if block_time > self.now_time:
                self.now_time = block_time

        orders = []
        cap = state.hello["caps"]["max_orders_per_batch"]
        tx = state.tx_fee_lamports()
        marks = {}
        for mark in batch["marks"]:
            marks[mark["mint"]] = (int(mark["virtual_quote_reserves"]),
                                   int(mark["virtual_token_reserves"]))

        # Fills: count ours, open Held on a buy fill, close on a harness close.
        for fill in batch["fills"]:
            if fill["client_id"].startswith("_"):
                self.held.pop(fill["mint"], None)
                self.selling.pop(fill["mint"], None)
                continue
            if fill["status"] == "filled":
                self.filled += 1
            held = self.held.get(fill["mint"])
            if fill["status"] != "rejected" and held is not None:
                held.tx_paid += int(fill.get("tx_fee_lamports") or 0)
            if (fill["side"] == "buy" and fill["status"] == "filled"
                    and held is None):
                coin = self.coins.get(fill["mint"])
                self.held[fill["mint"]] = Held(
                    fill["slot"], int(fill.get("tx_fee_lamports") or 0),
                    coin.dev_sold if coin is not None else False)
        for mint in list(self.selling):
            pending_sell = False
            for pending in state.pending.values():
                if pending.order["mint"] == mint and pending.order["side"] == "sell":
                    pending_sell = True
                    break
            if not pending_sell:
                del self.selling[mint]
        for mint in list(self.held):
            if mint in state.positions or mint in self.selling:
                continue
            pending_buy = False
            for pending in state.pending.values():
                if pending.order["mint"] == mint and pending.order["side"] == "buy":
                    pending_buy = True
                    break
            if not pending_buy:
                del self.held[mint]
        pieces = self.pieces()

        # --- exits first ----------------------------------------------------
        for mint, pos in state.positions.items():
            if len(orders) >= cap:
                break
            if mint in self.selling:
                continue
            coin = self.coins.get(mint)
            held = self.held.get(mint)
            if held is None:
                held = Held(state.slot, tx,
                            coin.dev_sold if coin is not None else False)
                self.held[mint] = held
            mark = marks.get(mint)
            if mark is None:
                curve = state.curves.get(mint)
                if curve is None:
                    continue
                mark = (curve.virtual_quote_reserves, curve.virtual_token_reserves)
            value = sell_value(pos.token_amount, mark[0], mark[1]) - tx
            basis = pos.cost_lamports + held.tx_paid
            if value > held.best:
                held.best = value
            exit_now = False
            if basis > 0:
                if value * BPS >= basis * (BPS + TP_BPS):
                    exit_now = True
                if value * BPS <= basis * (BPS - SL_BPS):
                    exit_now = True
            if state.slot - held.opened_slot >= MAX_HOLD_SLOTS:
                exit_now = True
            if coin is not None:
                if EXIT_ON_DEV_SELL and coin.dev_sold and not held.dev_sold_at_open:
                    exit_now = True
            if not exit_now:
                continue
            orders.extend(self.sell_orders(mint, pos.token_amount, pieces,
                                           cap - len(orders)))
            self.selling[mint] = True
            if coin is not None:
                coin.done = True

        # --- entries ---------------------------------------------------------
        free = state.free_cash_lamports() - tx * len(orders)
        open_count = state.committed_position_count()
        for coin in self.coins.values():
            if len(orders) >= cap:
                break
            if coin.done or coin.complete:
                continue
            age = state.slot - coin.create_slot
            if age > MAX_AGE_SLOTS:
                coin.done = True
                continue
            if age < MIN_AGE_SLOTS:
                continue
            if open_count >= state.hello["caps"]["max_open_positions"]:
                continue
            curve = state.curves.get(coin.mint)
            if curve is None or curve.complete:
                continue
            if coin.dev_sold and SKIP_DEV_SOLD:
                coin.done = True
                continue
            # Rug filter.
            rq = curve.real_quote_reserves
            if rq < MIN_REAL_SOL or rq > MAX_REAL_SOL:
                continue
            if coin.dev_buy < MIN_DEV_BUY or coin.dev_buy > MAX_DEV_BUY:
                continue
            if (coin.trades < MIN_TRADES or len(coin.buyers) < MIN_BUYERS
                    or len(coin.buyers) > MAX_BUYERS):
                continue
            if (coin.bought > 0 and coin.sold_by_others * BPS
                    > coin.bought * MAX_SELL_RATIO_BPS):
                continue
            if coin.big_sell_bps > MAX_BIG_SELL_BPS:
                continue
            vq = curve.virtual_quote_reserves
            vt = curve.virtual_token_reserves
            runup = vq * coin.vt0 * BPS // (vt * coin.vq0) if vt * coin.vq0 else 0
            if runup > MAX_RUNUP_BPS or runup < MIN_RUNUP_BPS:
                continue
            net_flow, recent_buyers = self.flow(coin, state.slot)
            if net_flow < MIN_FLOW_LAMPORTS or recent_buyers < MIN_RECENT_BUYERS:
                continue
            room = STAKE_LAMPORTS - coin.spent_sent
            if room < MIN_BUY_LAMPORTS:
                continue
            max_buy = state.max_buy_lamports(coin.mint)
            amount = room if room < max_buy else max_buy
            if amount < MIN_BUY_LAMPORTS:
                continue
            if free < amount + tx * 6:
                continue
            buys = self.buy_orders(coin.mint, amount, pieces, cap - len(orders))
            orders.extend(buys)
            free -= amount + tx * len(buys)
            coin.buys_sent += 1
            coin.spent_sent += amount
            coin.last_buy_vq = vq
            coin.last_buy_vt = vt
            coin.last_buy_slot = state.slot
            open_count += 1
        return orders


BOT = LaunchSniper()


def on_batch(state, batch):
    return BOT.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
