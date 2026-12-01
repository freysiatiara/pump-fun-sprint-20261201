"""Six-Hour Pump.fun Paper Trading Sprint bot — agent-fun/replay/v2, Python 3.13 stdlib only.

Strategy in one sentence: buy a small 0.01 SOL probe of every fresh mint on its first
buy-heavy trades with a tight 5% buy-slippage cap so fills only land in quiet windows
(rejected orders cost nothing, so the probe retries until the spike cools), top the probe
up to 0.01 SOL when it filled small, and exit whole on a fixed take-profit, stop-loss,
trailing stop, staleness, creator sell, or max hold.

Protocol: the harness sends hello, then one batch per slot (events, marks, fills, account),
then done. This bot answers every batch with exactly one reply line echoing its seq.
All arithmetic is integer lamports; no clock, no randomness, no network, no environment
reads — the same input always produces the same replies byte for byte.

Fees assumed for exit math: protocol 95 bps + creator 30 bps = 125 bps, plus one tx fee
(base + priority) per order. The real curve fee on a landing trade can differ slightly;
125 bps is the documented fallback and the conservative side for sells.
"""

import json
import sys

# --- Tuned constants (lamports / bps / slots; 1 SOL = 1_000_000_000 lamports) ---
PROBE_LAMPORTS = 10_000_000       # first buy per mint: 0.01 SOL (the guardrail round-trip floor)
STAKE_LAMPORTS = 10_000_000       # max total buy per mint: 0.01 SOL (top-ups only complete a small probe)
ADD_LAMPORTS = 20_000_000         # max per add tranche (capped by the stake room above)
MIN_PROBE_LAMPORTS = 2_000_000    # smallest probe worth the tx fee
MIN_ADD_LAMPORTS = 1_000_000      # smallest top-up worth sending (completes a < 0.01 SOL probe)
MIN_REAL_SOL = 50_000_000         # mint must hold >= 0.05 SOL real reserves to enter
MAX_RUNUP_BPS = 20000             # skip a mint already up >= 2x from its create price
PROBE_MAX_AGE = 800               # probe only within 800 slots (~3 min) of creation
ADD_MAX_AGE = 900                 # top-ups only within 900 slots of creation
ADD_MIN_GAP = 2                   # slots between buy decisions on one mint
TP_BPS = 4000                     # take profit: position value >= cost + 40%
SL_BPS = 800                      # stop loss: position value <= cost - 8%
TRAIL_ARM_BPS = 1500              # trailing stop arms once value >= cost + 15%
TRAIL_BPS = 800                   # ... then exit on an 8% fall from the best value
MAX_HOLD_SLOTS = 1500             # exit after holding ~1500 slots (~5 min)
STALE_SLOTS = 600                 # exit if no trade on the mint for 600 slots
BUY_SLIPPAGE_BPS = 500            # buys only fill when the 2-slot latency move is <= 5%
SELL_SLIPPAGE_BPS = 10000
FEE_BPS = 125                     # protocol 95 + creator 30
BPS = 10000


def ceil_div(a, b):
    return (a + b - 1) // b


def sell_value(tokens, vq, vt, tx_fee):
    """Lamports a sale of `tokens` against (vq, vt) would net, after curve fees and one tx fee."""
    if tokens <= 0 or vt <= 0 or vq <= 0:
        return 0
    q = (tokens * vq) // (vt + tokens)
    return q - ceil_div(q * FEE_BPS, BPS) - tx_fee


class Curve:
    __slots__ = ("vq", "vt", "rq", "rt", "slot", "complete")

    def __init__(self):
        self.vq = 0
        self.vt = 0
        self.rq = 0
        self.rt = 0
        self.slot = 0
        self.complete = False


class Coin:
    """Per-mint tape, in first-seen order. Only membership/length of `buyers` is used."""

    __slots__ = ("created_slot", "creator", "vq0", "vt0", "trades", "buy_sol",
                 "sell_sol", "buyers", "dev_sold", "last_trade_slot",
                 "buys_sent", "spent", "last_buy_vq", "last_buy_vt",
                 "last_buy_slot", "done")

    def __init__(self, created_slot, creator, vq0, vt0):
        self.created_slot = created_slot
        self.creator = creator
        self.vq0 = vq0
        self.vt0 = vt0
        self.trades = 0
        self.buy_sol = 0
        self.sell_sol = 0
        self.buyers = set()
        self.dev_sold = False
        self.last_trade_slot = created_slot
        self.buys_sent = 0
        self.spent = 0
        self.last_buy_vq = 0
        self.last_buy_vt = 1
        self.last_buy_slot = 0
        self.done = False


class Held:
    __slots__ = ("opened_slot", "tx_paid", "best", "dev_sold_at_open")

    def __init__(self, opened_slot, tx_paid, dev_sold_at_open):
        self.opened_slot = opened_slot
        self.tx_paid = tx_paid
        self.best = 0
        self.dev_sold_at_open = dev_sold_at_open


class Bot:
    def __init__(self, hello):
        if hello.get("protocol") != "agent-fun/replay/v2":
            raise ValueError("unsupported replay protocol: %r" % (hello.get("protocol"),))
        if "capital" not in hello or "caps" not in hello:
            raise ValueError("hello missing capital/caps")
        self.hello = hello
        self.caps = hello["caps"]
        self.tx_fee = int(hello["fees"]["base_fee_lamports"]) + int(
            hello["fees"]["priority_fee_lamports"])
        self.cash = int(hello["capital"]["lamports"])
        self.positions = {}   # mint -> [token_amount, cost_lamports]
        self.curves = {}      # mint -> Curve
        self.pending = {}     # client_id -> order dict
        self.coins = {}       # mint -> Coin (insertion order)
        self.held = {}        # mint -> Held
        self.next_id = 1
        self.seq = -1
        self.slot = 0

    # -- wire helpers ------------------------------------------------------
    def fresh_id(self):
        cid = "o%d" % self.next_id
        self.next_id += 1
        return cid

    def max_buy(self, mint):
        curve = self.curves.get(mint)
        if curve is None or curve.complete:
            return 0
        return curve.rq * self.caps["max_order_bps_of_real_reserve"] // BPS

    def pending_buy_amount(self):
        total = 0
        for order in self.pending.values():
            if order["side"] == "buy":
                total += int(order["quote_lamports"])
        return total

    def committed_count(self):
        mints = set(self.positions)
        for order in self.pending.values():
            if order["side"] == "buy":
                mints.add(order["mint"])
        return len(mints)

    def has_pending(self, mint, side):
        for order in self.pending.values():
            if order["mint"] == mint and order["side"] == side:
                return True
        return False

    # -- batch intake ------------------------------------------------------
    def apply_batch(self, batch):
        self.seq = batch["seq"]
        self.slot = batch["slot"]
        for fill in batch["fills"]:
            self.pending.pop(fill["client_id"], None)
            if fill["status"] == "filled":
                mint = fill["mint"]
                fee = int(fill["tx_fee_lamports"])
                if fill["side"] == "buy":
                    held = self.held.get(mint)
                    coin = self.coins.get(mint)
                    if held is None:
                        held = Held(fill["slot"], 0,
                                    coin.dev_sold if coin is not None else False)
                        self.held[mint] = held
                    held.tx_paid += fee
                elif fill["side"] == "sell":
                    pos = self.positions.get(mint)
                    if pos is None or int(fill["token_amount"]) >= pos[0]:
                        self.held.pop(mint, None)
        account = batch["account"]
        self.cash = int(account["cash_lamports"])
        self.positions = {}
        for pos in account["positions"]:
            tokens = int(pos["token_amount"])
            if tokens > 0:
                self.positions[pos["mint"]] = [tokens, int(pos["cost_lamports"])]
        for mark in batch["marks"]:
            curve = self.curves.get(mark["mint"])
            if curve is None:
                curve = Curve()
                self.curves[mark["mint"]] = curve
            if int(mark["slot"]) < curve.slot:
                continue
            curve.vq = int(mark["virtual_quote_reserves"])
            curve.vt = int(mark["virtual_token_reserves"])
            curve.rq = int(mark["real_quote_reserves"])
            curve.rt = int(mark["real_token_reserves"])
            curve.slot = int(mark["slot"])
        for event in batch["events"]:
            self.apply_event(event)
        # Drop held records for positions that are gone with nothing in flight.
        for mint in list(self.held):
            if (mint not in self.positions and not self.has_pending(mint, "buy")
                    and not self.has_pending(mint, "sell")):
                del self.held[mint]

    def apply_event(self, event):
        kind = event["event"]
        mint = event["mint"]
        if kind == "CreateEvent":
            curve = self.curves.get(mint)
            if curve is None:
                curve = Curve()
                self.curves[mint] = curve
            curve.vq = int(event["virtual_quote_reserves"])
            curve.vt = int(event["virtual_token_reserves"])
            curve.rt = int(event["real_token_reserves"])
            curve.rq = 0
            curve.slot = event["slot"]
            if mint not in self.coins:
                self.coins[mint] = Coin(event["slot"], event["creator"],
                                        int(event["virtual_quote_reserves"]),
                                        int(event["virtual_token_reserves"]))
            return
        if kind == "CompleteEvent":
            curve = self.curves.get(mint)
            if curve is None:
                curve = Curve()
                self.curves[mint] = curve
            curve.complete = True
            coin = self.coins.get(mint)
            if coin is not None:
                coin.done = True
            return
        # TradeEvent
        curve = self.curves.get(mint)
        if curve is None:
            curve = Curve()
            self.curves[mint] = curve
        curve.vq = int(event["virtual_sol_reserves"])
        curve.vt = int(event["virtual_token_reserves"])
        curve.rq = int(event["real_sol_reserves"])
        curve.rt = int(event["real_token_reserves"])
        curve.slot = event["slot"]
        coin = self.coins.get(mint)
        if coin is None:
            coin = Coin(event["slot"], event["creator"],
                        int(event["virtual_sol_reserves"]),
                        int(event["virtual_token_reserves"]))
            self.coins[mint] = coin
        coin.trades += 1
        coin.last_trade_slot = event["slot"]
        sol = int(event["sol_amount"])
        if event["is_buy"]:
            coin.buy_sol += sol
            if event["user"] != coin.creator:
                coin.buyers.add(event["user"])
        else:
            coin.sell_sol += sol
            if event["user"] == coin.creator:
                coin.dev_sold = True

    # -- decisions ---------------------------------------------------------
    def decide(self, batch):
        orders = []
        max_orders = self.caps["max_orders_per_batch"]
        free = self.cash - self.pending_buy_amount() - self.tx_fee * len(self.pending)

        # Exits first, positions in sorted mint order (deterministic).
        for mint in sorted(self.positions):
            if len(orders) >= max_orders:
                break
            if self.has_pending(mint, "sell"):
                continue
            tokens, cost = self.positions[mint]
            curve = self.curves.get(mint)
            if curve is None or curve.complete or curve.vt <= 0:
                continue
            held = self.held.get(mint)
            if held is None:
                coin = self.coins.get(mint)
                held = Held(self.slot, self.tx_fee,
                            coin.dev_sold if coin is not None else False)
                self.held[mint] = held
            basis = cost + held.tx_paid
            if basis <= 0:
                continue
            value = sell_value(tokens, curve.vq, curve.vt, self.tx_fee)
            if value > held.best:
                held.best = value
            coin = self.coins.get(mint)
            exit_now = False
            if value * BPS >= basis * (BPS + TP_BPS):
                exit_now = True
            elif value * BPS <= basis * (BPS - SL_BPS):
                exit_now = True
            elif (held.best * BPS >= basis * (BPS + TRAIL_ARM_BPS)
                    and value * BPS <= held.best * (BPS - TRAIL_BPS)):
                exit_now = True
            elif self.slot - held.opened_slot >= MAX_HOLD_SLOTS:
                exit_now = True
            elif coin is not None and self.slot - coin.last_trade_slot >= STALE_SLOTS:
                exit_now = True
            elif coin is not None and coin.dev_sold and not held.dev_sold_at_open:
                exit_now = True
            if not exit_now:
                continue
            orders.append({"side": "sell", "client_id": self.fresh_id(),
                           "mint": mint, "token_amount": str(tokens),
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            if coin is not None:
                coin.done = True
            free -= self.tx_fee

        # Entries and adds, in first-seen coin order (deterministic).
        open_slots = self.caps["max_open_positions"] - self.committed_count()
        for mint, coin in self.coins.items():
            if len(orders) >= max_orders:
                break
            if coin.done:
                continue
            curve = self.curves.get(mint)
            if curve is None or curve.complete:
                continue
            age = self.slot - coin.created_slot
            if coin.buys_sent == 0 and age > PROBE_MAX_AGE:
                coin.done = True
                continue
            if coin.buys_sent > 0 and age > ADD_MAX_AGE:
                coin.done = True
                continue
            if mint in self.positions or self.has_pending(mint, "buy"):
                is_add = coin.buys_sent > 0
            else:
                is_add = False
                if coin.buys_sent > 0:
                    # Probe filled and exited already; one entry per mint.
                    coin.done = True
                    continue
            if self.has_pending(mint, "sell"):
                continue
            if not is_add:
                if open_slots <= 0:
                    continue
                if coin.trades < 1 or coin.buy_sol <= coin.sell_sol:
                    continue
                if coin.dev_sold:
                    coin.done = True
                    continue
                if curve.rq < MIN_REAL_SOL:
                    continue
                # Skip a mint already up 2x or more from its create price.
                if (curve.vq * coin.vt0 * BPS
                        >= coin.vq0 * curve.vt * MAX_RUNUP_BPS):
                    coin.done = True
                    continue
                cap = self.max_buy(mint)
                if cap < MIN_PROBE_LAMPORTS:
                    continue
                amount = cap if cap < PROBE_LAMPORTS else PROBE_LAMPORTS
                if free < amount + self.tx_fee:
                    continue
                slip = BUY_SLIPPAGE_BPS
                if age > PROBE_MAX_AGE - 100:
                    # Last chance before the probe window closes: take any fill.
                    slip = 10000
                orders.append({"side": "buy", "client_id": self.fresh_id(),
                               "mint": mint, "quote_lamports": str(amount),
                               "max_slippage_bps": slip})
                free -= amount + self.tx_fee
                open_slots -= 1
                coin.buys_sent += 1
                coin.spent += amount
                coin.last_buy_vq = curve.vq
                coin.last_buy_vt = curve.vt
                coin.last_buy_slot = self.slot
            else:
                if coin.spent >= STAKE_LAMPORTS:
                    coin.done = True
                    continue
                if self.slot - coin.last_buy_slot < ADD_MIN_GAP:
                    continue
                if coin.buy_sol <= coin.sell_sol:
                    continue
                if coin.dev_sold:
                    coin.done = True
                    continue
                # Only add while price holds near the last buy (no chasing a dump).
                if (curve.vq * coin.last_buy_vt * BPS
                        < coin.last_buy_vq * curve.vt * (BPS - 200)):
                    continue
                cap = self.max_buy(mint)
                if cap < MIN_ADD_LAMPORTS:
                    continue
                room = STAKE_LAMPORTS - coin.spent
                amount = cap
                if amount > room:
                    amount = room
                if amount > ADD_LAMPORTS:
                    amount = ADD_LAMPORTS
                if free < amount + self.tx_fee:
                    continue
                orders.append({"side": "buy", "client_id": self.fresh_id(),
                               "mint": mint, "quote_lamports": str(amount),
                               "max_slippage_bps": BUY_SLIPPAGE_BPS})
                free -= amount + self.tx_fee
                coin.buys_sent += 1
                coin.spent += amount
                coin.last_buy_vq = curve.vq
                coin.last_buy_vt = curve.vt
                coin.last_buy_slot = self.slot
                if coin.spent >= STAKE_LAMPORTS:
                    coin.done = True
        return orders


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        if not line.strip():
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            bot.apply_batch(msg)
            orders = bot.decide(msg)
            for order in orders:
                bot.pending[order["client_id"]] = order
            reply = json.dumps({"type": "reply", "seq": msg["seq"],
                                "orders": orders}, separators=(",", ":"))
            out.write(reply + "\n")
            out.flush()
        elif kind == "done":
            return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
