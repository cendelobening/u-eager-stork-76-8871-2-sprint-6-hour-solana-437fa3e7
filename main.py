"""Floor-runner: a pump.fun bonding-curve paper-trading bot for agent-fun/replay/v2.

Strategy (written from scratch for this competition)
-----------------------------------------------------
A pump.fun bonding curve's price is a pure function of its real SOL reserves:
price / launch price = (1 + real_sol / 30) ** 2, because the virtual SOL reserve is
always 30 + real SOL and the constant-product invariant pins the virtual token
reserve. So a coin's price can never fall below its launch price, and the entry
price is set by how much real SOL the curve already holds.

The bot therefore buys *early and small*, while a coin is still near its floor:
when a coin's real SOL first reaches 1 SOL, its price is still within 11% of
launch, at least 2 distinct non-creator wallets have bought it, and net
recorded flow over the last 10 slots is at least +0.1 SOL, it buys the most
the 1%-of-real-reserve size cap allows (about 0.01 SOL, exactly the
competition's minimum round-trip size). One tranche per coin: adds were
measured to hurt across the sweep. It exits on the first of:

  * take profit: sell value >= cost * (1 + TP),
  * trailing stop: once up TRAIL_ARM, sell on a TRAIL fall from the peak value,
  * stop loss: sell value <= cost * (1 - SL) -- a tight 3.5% cut, so losers
    are sold before they ride the full retrace back to the floor,
  * max hold: held longer than MAX_HOLD slots (400),
  * creator exit: the creator sells while we hold,
  * stale: no trade on the coin for STALE_SLOTS,
  * fade: net recorded flow over the last 10 slots turns below -0.1 SOL.

Losers are bounded by the tight stop; winners run to the take-profit or the
trailing stop. One entry per coin, with a cooldown after an exit.

Retune history: the first config (buyers >= 3, 30-slot flow window, 12% stop,
partial take-profit, 300-slot hold) graded -0.00683 SOL over 42 coins -- too
few for the 20-coin / 6 h bar. A sweep of ~50 parameter sets with real
grade-local runs found the binding trade: loosening the buyer/flow filters
adds coins but they are toxic (one-big-buyer coins dump), while a *fresh*
10-slot flow window plus a 1.11 ratio cap admits ~89 qualifying coins at
near-breakeven. The guardrail count that matters is coins holding a round
trip of >= 0.01 SOL, not coins merely traded: early-entry variants that buy
0.005-0.007 SOL first look bigger on coins traded but qualify fewer.

Wire protocol: the bot speaks agent-fun/replay/v2 itself (hello -> batches ->
orders -> done) over NDJSON on stdin/stdout, standard library only. It is fully
deterministic: no clock, no environment, no randomness; dicts are iterated in
insertion order only, so the two graded executions agree byte for byte.
"""

import json
import sys

LAMPORTS_PER_SOL = 1_000_000_000
BPS = 10_000
# Curve fees on every trade: protocol 95 bps + creator 30 bps.
CURVE_FEE_BPS = 125
# hello.fees fallbacks; the real per-order tx fee comes from hello.
DEFAULT_TX_FEE_LAMPORTS = 105_000

# ---------------------------------------------------------------- parameters
PARAMS = {
    # Buy when a coin's real SOL reserves first reach this (SOL).
    "entry_rq_sol": 1.0,
    # Only buy while price / launch price is at most this: buy the floor,
    # never the top of a burst. A coin that already ran stays a candidate
    # until it retraces.
    "max_entry_ratio": 1.11,
    # Youngest age (slots since CreateEvent) at which a coin may be bought.
    "min_entry_age": 0,
    # Entry quality filters: distinct non-creator buyers and trades seen
    # before a first buy (0 = off), and net recorded flow over FLOW_WINDOW
    # slots at entry (SOL; very negative = off).
    "min_buyers": 2,
    "min_trades": 0,
    "entry_min_flow_sol": 0.1,
    # Oldest age (slots since CreateEvent) at which a first buy may be decided.
    "max_entry_age": 20000,
    # Total SOL to put into one coin (built up in capped tranches).
    "stake_sol": 0.06,
    # Smallest single buy worth paying the tx fee for (SOL).
    "min_buy_sol": 0.01,
    # Only add while price / launch price is at most this (1.0 = no adds:
    # adds were measured to hurt across the sweep; one tranche per coin
    # keeps fees down and keeps every round trip at the 0.01 SOL bar).
    "max_add_ratio": 1.0,
    # Adds need net recorded flow over FLOW_WINDOW slots to be at least this (SOL).
    "add_min_flow_sol": 0.0,
    # Recent-flow window for the add / entry-flow filters (slots). 10 slots
    # (not 30): the entry filter wants *fresh* buying pressure in the last
    # few slots; a 30-slot window admits coins whose momentum already died.
    "flow_window": 10,
    # Exits (fractions of the position's cost basis, fees included).
    # Tight stop loss: losers are cut at -3.5% instead of riding the full
    # retrace to the floor (~-8%); the sweep showed a 3.5-4% stop beats both
    # a wide backstop and a 3% stop (which sells every winner too early).
    "tp": 0.15,
    "trail_arm": 0.10,
    "trail": 0.10,
    "sl": 0.035,
    # Partial take-profit: sell TP1_PART of the position once it is worth
    # TP1 over its cost (0 = off). Banks frequent small spikes; the rest
    # rides to tp / the trailing stop.
    "tp1": 0,
    "tp1_part": 0.5,
    # Fade exit: sell when net recorded flow over FLOW_WINDOW slots falls
    # below -EXIT_FLOW_SOL (SOL; very large = off). Catches the dump early.
    "exit_flow_sol": 0.1,
    # Exit after holding this many slots.
    "max_hold": 400,
    # Exit when no trade has hit the coin for this many slots.
    "stale_slots": 300,
    # Exit when the creator sells while we hold.
    "exit_on_dev_sell": True,
    # Slots to wait after an exit before the same coin may be bought again.
    "cooldown": 600,
    # Max first buys per coin (1 = never rebuy a coin we exited; 2 = one
    # rebuy after the cooldown, e.g. after a retrace to the floor).
    "max_entries": 1,
    # Slippage allowed on buys (bps): tight, so a fill that spikes during
    # the 2-slot latency is refused for free instead of buying the top.
    # Sells go out wide open.
    "buy_slippage_bps": 300,
    "sell_slippage_bps": 10000,
}


# ------------------------------------------------------------------- helpers
def ceil_div(a, b):
    return -(-a // b)


def sell_value_lamports(tokens, vq, vt):
    """What selling `tokens` against reserves (vq, vt) pays after curve fees."""
    if tokens <= 0 or vt <= 0:
        return 0
    q = (tokens * vq) // (vt + tokens)
    fee = ceil_div(q * CURVE_FEE_BPS, BPS)
    return q - fee


def price_ratio(vq, vt, vq0, vt0):
    """Price now over the coin's launch price, as a float."""
    if vq <= 0 or vt <= 0 or vq0 <= 0 or vt0 <= 0:
        return 0.0
    return (vq / vt) / (vq0 / vt0)


# --------------------------------------------------------------------- state
class Curve:
    """A bonding curve at its latest known reserves (ints, lamports / base units)."""

    __slots__ = ("mint", "created_slot", "vq", "vt", "rq", "rt", "vq0", "vt0",
                 "creator", "complete", "reserves_slot")

    def __init__(self, mint, created_slot):
        self.mint = mint
        self.created_slot = created_slot
        self.vq = 0
        self.vt = 0
        self.rq = 0
        self.rt = 0
        self.vq0 = 0
        self.vt0 = 0
        self.creator = None
        self.complete = False
        self.reserves_slot = created_slot


class Holding:
    """A position we hold, with the bookkeeping the exit rules need."""

    __slots__ = ("opened_slot", "peak_value", "tx_paid", "took_tp1")

    def __init__(self, opened_slot):
        self.opened_slot = opened_slot
        self.peak_value = 0
        self.tx_paid = 0
        self.took_tp1 = False


class CoinTape:
    """Per-coin tape: launch facts, creator behaviour, recent flow."""

    __slots__ = ("mint", "created_slot", "creator", "vq0", "vt0", "dev_sold",
                 "dev_buy", "buyers", "trades", "last_trade_slot", "recent",
                 "entries", "last_exit_slot", "done")

    def __init__(self, mint, created_slot, creator, vq0, vt0):
        self.mint = mint
        self.created_slot = created_slot
        self.creator = creator
        self.vq0 = vq0
        self.vt0 = vt0
        self.dev_sold = False
        self.dev_buy = 0
        self.buyers = set()
        self.trades = 0
        self.last_trade_slot = created_slot
        self.recent = []  # (slot, is_buy, sol_lamports, user) in arrival order
        self.entries = 0
        self.last_exit_slot = -10 ** 12
        self.done = False

    def net_flow(self, now_slot, window):
        """Net recorded SOL (buys minus sells) over the last `window` slots."""
        start = now_slot - window
        net = 0
        for slot, is_buy, sol, _user in self.recent:
            if slot > start:
                net += sol if is_buy else -sol
        return net

    def trim(self, now_slot, keep):
        start = now_slot - keep
        i = 0
        n = len(self.recent)
        while i < n and self.recent[i][0] <= start:
            i += 1
        if i:
            del self.recent[:i]


class BotState:
    """Everything the bot knows, kept current before each on_batch call."""

    def __init__(self, hello):
        self.hello = hello
        self.seq = -1
        self.slot = -1
        self.cash = int(hello["capital"]["lamports"])
        self.positions = {}  # mint -> (token_amount:int, cost_lamports:int)
        self.curves = {}  # mint -> Curve, first-seen order
        self.pending = {}  # client_id -> order dict, in send order
        self._used_ids = set()
        self._next_id = 1

    def next_client_id(self):
        while True:
            cid = "o%d" % self._next_id
            self._next_id += 1
            if cid not in self._used_ids:
                self._used_ids.add(cid)
                return cid

    def tx_fee_lamports(self):
        fees = self.hello["fees"]
        return int(fees["base_fee_lamports"]) + int(fees["priority_fee_lamports"])

    def max_buy_lamports(self, mint):
        curve = self.curves.get(mint)
        if curve is None or curve.complete:
            return 0
        bps = self.hello["caps"]["max_order_bps_of_real_reserve"]
        return curve.rq * bps // BPS

    def committed_position_count(self):
        mints = set(self.positions)
        for order in self.pending.values():
            if order["side"] == "buy":
                mints.add(order["mint"])
        return len(mints)

    def free_cash_lamports(self):
        free = self.cash
        tx = self.tx_fee_lamports()
        for order in self.pending.values():
            free -= tx
            if order["side"] == "buy":
                free -= int(order["quote_lamports"])
        return free

    def has_pending(self, mint, side):
        for order in self.pending.values():
            if order["mint"] == mint and order["side"] == side:
                return True
        return False

    def apply_batch(self, batch):
        self.seq = batch["seq"]
        self.slot = batch["slot"]
        for fill in batch["fills"]:
            self.pending.pop(fill["client_id"], None)
        self.cash = int(batch["account"]["cash_lamports"])
        self.positions = {}
        for p in batch["account"]["positions"]:
            tokens = int(p["token_amount"])
            if tokens > 0:
                self.positions[p["mint"]] = (tokens, int(p["cost_lamports"]))
        for m in batch["marks"]:
            curve = self.curves.get(m["mint"])
            if curve is None:
                curve = Curve(m["mint"], m["slot"])
                self.curves[m["mint"]] = curve
            if m["slot"] < curve.reserves_slot:
                continue
            curve.vq = int(m["virtual_quote_reserves"])
            curve.vt = int(m["virtual_token_reserves"])
            curve.rq = int(m["real_quote_reserves"])
            curve.rt = int(m["real_token_reserves"])
            curve.reserves_slot = m["slot"]
        for e in batch["events"]:
            kind = e["event"]
            if kind == "CreateEvent":
                curve = self.curves.get(e["mint"])
                if curve is None:
                    curve = Curve(e["mint"], e["slot"])
                    self.curves[e["mint"]] = curve
                curve.created_slot = e["slot"]
                curve.vq = int(e["virtual_quote_reserves"])
                curve.vt = int(e["virtual_token_reserves"])
                curve.rq = 0
                curve.rt = int(e["real_token_reserves"])
                curve.vq0 = int(e["virtual_quote_reserves"])
                curve.vt0 = int(e["virtual_token_reserves"])
                curve.creator = e["creator"]
                curve.reserves_slot = e["slot"]
            elif kind == "TradeEvent":
                curve = self.curves.get(e["mint"])
                if curve is None:
                    curve = Curve(e["mint"], e["slot"])
                    self.curves[e["mint"]] = curve
                curve.vq = int(e["virtual_quote_reserves"])
                curve.vt = int(e["virtual_token_reserves"])
                curve.rq = int(e["real_quote_reserves"])
                curve.rt = int(e["real_token_reserves"])
                curve.reserves_slot = e["slot"]
            else:  # CompleteEvent
                curve = self.curves.get(e["mint"])
                if curve is None:
                    curve = Curve(e["mint"], e["slot"])
                    self.curves[e["mint"]] = curve
                curve.complete = True

    def apply_done(self, done):
        self.seq = done["seq"]
        self.cash = int(done["account"]["cash_lamports"])
        self.positions = {}
        for p in done["account"]["positions"]:
            tokens = int(p["token_amount"])
            if tokens > 0:
                self.positions[p["mint"]] = (tokens, int(p["cost_lamports"]))


# ------------------------------------------------------------------ strategy
class Strategy:
    def __init__(self, params=None):
        p = dict(PARAMS)
        if params:
            p.update(params)
        self.p = p
        self.tapes = {}  # mint -> CoinTape, first-seen order
        self.held = {}  # mint -> Holding
        self.candidates = {}  # mint -> True, insertion order (qualified, waiting)
        self.exiting = set()  # mints with a sell already decided / in flight

    # -- tape maintenance -------------------------------------------------
    def _tape(self, mint, slot):
        tape = self.tapes.get(mint)
        if tape is None:
            tape = CoinTape(mint, slot, None, 0, 0)
            self.tapes[mint] = tape
        return tape

    def _read_events(self, state, batch):
        traded = []
        seen = set()
        for e in batch["events"]:
            mint = e.get("mint")
            if mint is None:
                continue
            kind = e["event"]
            if kind == "CreateEvent":
                tape = self._tape(mint, e["slot"])
                tape.created_slot = e["slot"]
                tape.creator = e["creator"]
                tape.vq0 = int(e["virtual_quote_reserves"])
                tape.vt0 = int(e["virtual_token_reserves"])
                tape.last_trade_slot = e["slot"]
            elif kind == "TradeEvent":
                tape = self._tape(mint, e["slot"])
                sol = int(e["sol_amount"])
                is_buy = bool(e["is_buy"])
                user = e["user"]
                tape.trades += 1
                tape.last_trade_slot = e["slot"]
                tape.recent.append((e["slot"], is_buy, sol, user))
                if is_buy:
                    if user == tape.creator and e["slot"] == tape.created_slot:
                        tape.dev_buy += sol
                    elif user != tape.creator:
                        tape.buyers.add(user)
                elif user == tape.creator:
                    tape.dev_sold = True
            else:  # CompleteEvent
                tape = self._tape(mint, e["slot"])
                tape.done = True
                self.candidates.pop(mint, None)
            if mint not in seen:
                seen.add(mint)
                traded.append(mint)
        return traded

    # -- main entry point -------------------------------------------------
    def on_batch(self, state, batch):
        p = self.p
        now = state.slot
        tx = state.tx_fee_lamports()
        cap_orders = state.hello["caps"]["max_orders_per_batch"]
        max_positions = state.hello["caps"]["max_open_positions"]
        traded = self._read_events(state, batch)

        # Fills: track tx fees paid per mint; open / close Held records.
        for fill in batch["fills"]:
            mint = fill["mint"]
            if fill["client_id"].startswith("_"):
                self.held.pop(mint, None)
                self.exiting.discard(mint)
                tape = self.tapes.get(mint)
                if tape is not None:
                    tape.done = True
                continue
            held = self.held.get(mint)
            if held is not None and fill["status"] != "rejected":
                held.tx_paid += int(fill["tx_fee_lamports"])
            if fill["side"] == "buy" and fill["status"] == "filled":
                if mint not in self.held:
                    self.held[mint] = Holding(int(fill["slot"]))
                tape = self.tapes.get(mint)
                if tape is not None:
                    tape.entries += 1
            elif fill["side"] == "sell" and fill["status"] in ("filled", "rejected", "failed"):
                # A rejected/failed sell leaves the position held: allow a retry.
                self.exiting.discard(mint)
        # Positions that vanished without a sell fill (harness close / flatten).
        for mint in list(self.held):
            if mint not in state.positions and not state.has_pending(mint, "buy"):
                tape = self.tapes.get(mint)
                if tape is not None:
                    tape.last_exit_slot = now
                self.held.pop(mint, None)
                self.exiting.discard(mint)

        orders = []
        marks = {}
        for m in batch["marks"]:
            marks[m["mint"]] = (int(m["virtual_quote_reserves"]),
                                int(m["virtual_token_reserves"]))

        # ---- exits first -------------------------------------------------
        for mint in list(self.held):
            if len(orders) >= cap_orders:
                break
            pos = state.positions.get(mint)
            if pos is None or mint in self.exiting:
                continue
            if state.has_pending(mint, "sell"):
                self.exiting.add(mint)
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            tokens, cost = pos
            held = self.held[mint]
            vq, vt = marks.get(mint, (curve.vq, curve.vt))
            value = sell_value_lamports(tokens, vq, vt) - tx
            basis = cost + held.tx_paid
            if basis <= 0:
                continue
            if value > held.peak_value:
                held.peak_value = value
            tape = self.tapes.get(mint)
            # Partial take-profit first: bank part of a spike, let the rest ride.
            if (p["tp1"] > 0 and not held.took_tp1
                    and value >= basis * (1.0 + p["tp1"])):
                part = int(tokens * p["tp1_part"])
                if 0 < part < tokens:
                    orders.append({"side": "sell", "mint": mint,
                                   "token_amount": part,
                                   "max_slippage_bps": p["sell_slippage_bps"]})
                    self.exiting.add(mint)
                    held.took_tp1 = True
                    held.peak_value = 0
                    continue
            exit_now = False
            if value >= basis * (1.0 + p["tp"]):
                exit_now = True
            elif value <= basis * (1.0 - p["sl"]):
                exit_now = True
            elif (held.peak_value >= basis * (1.0 + p["trail_arm"])
                    and value <= held.peak_value * (1.0 - p["trail"])):
                exit_now = True
            elif now - held.opened_slot >= p["max_hold"]:
                exit_now = True
            elif tape is not None and now - tape.last_trade_slot >= p["stale_slots"]:
                exit_now = True
            elif p["exit_on_dev_sell"] and tape is not None and tape.dev_sold:
                exit_now = True
            elif (tape is not None and tape.net_flow(now, p["flow_window"])
                    < -int(p["exit_flow_sol"] * LAMPORTS_PER_SOL)):
                exit_now = True
            if not exit_now:
                continue
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": tokens,
                           "max_slippage_bps": p["sell_slippage_bps"]})
            self.exiting.add(mint)
            if tape is not None:
                # No done=True here: a rebuy after the cooldown is allowed
                # up to max_entries (the cooldown + entry count gate it).
                tape.last_exit_slot = now

        # ---- entries and adds -------------------------------------------
        free = state.free_cash_lamports()
        open_slots = max_positions - state.committed_position_count()
        stake = int(p["stake_sol"] * LAMPORTS_PER_SOL)
        min_buy = int(p["min_buy_sol"] * LAMPORTS_PER_SOL)
        entry_rq = int(p["entry_rq_sol"] * LAMPORTS_PER_SOL)

        # Coins to consider: traded this batch plus waiting candidates.
        consider = list(traded)
        for mint in self.candidates:
            if mint not in traded:
                consider.append(mint)

        for mint in consider:
            if len(orders) >= cap_orders:
                break
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                self.candidates.pop(mint, None)
                continue
            tape = self.tapes.get(mint)
            if tape is None or tape.done:
                self.candidates.pop(mint, None)
                continue
            age = now - tape.created_slot
            if age < p["min_entry_age"] or age > p["max_entry_age"]:
                self.candidates.pop(mint, None)
                continue
            if tape.dev_sold:
                # Never buy a coin whose creator already sold.
                if mint not in self.held:
                    tape.done = True
                    self.candidates.pop(mint, None)
                continue
            if now - tape.last_exit_slot < p["cooldown"]:
                continue
            if tape.entries >= p["max_entries"] and mint not in self.held:
                # Entry budget for this coin is spent: done for good.
                self.candidates.pop(mint, None)
                continue
            ratio = price_ratio(curve.vq, curve.vt, tape.vq0, tape.vt0)
            is_held = mint in self.held
            if is_held:
                # Add-on: only while still near the floor, flow positive, and
                # only once the position's cost is below the stake.
                pos = state.positions.get(mint)
                if pos is None or mint in self.exiting:
                    continue
                if state.has_pending(mint, "buy"):
                    continue
                if pos[1] >= stake:
                    continue
                if ratio > p["max_add_ratio"]:
                    continue
                if tape.net_flow(now, p["flow_window"]) < int(p["add_min_flow_sol"] * LAMPORTS_PER_SOL):
                    continue
                want = stake - pos[1]
            else:
                # First buy: the coin must have reached the entry reserve level.
                if state.has_pending(mint, "buy"):
                    continue
                if curve.rq < entry_rq:
                    continue
                if open_slots <= 0:
                    self.candidates[mint] = True
                    continue
                if ratio > p["max_entry_ratio"]:
                    # Already ran too far: wait for a retrace toward the floor.
                    self.candidates[mint] = True
                    continue
                if len(tape.buyers) < p["min_buyers"]:
                    continue
                if tape.trades < p["min_trades"]:
                    continue
                if tape.net_flow(now, p["flow_window"]) < int(p["entry_min_flow_sol"] * LAMPORTS_PER_SOL):
                    continue
                want = stake
            cap = state.max_buy_lamports(mint)
            amount = want if want < cap else cap
            if amount > free - tx:
                amount = free - tx
            if amount < min_buy:
                if not is_held:
                    self.candidates[mint] = True
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": int(amount),
                           "max_slippage_bps": p["buy_slippage_bps"]})
            free -= int(amount) + tx
            if not is_held:
                open_slots -= 1
                self.candidates.pop(mint, None)

        # Trim old tape flow (keeps memory bounded over a long window).
        keep = max(p["flow_window"], p["stale_slots"]) + 5
        for mint in traded:
            tape = self.tapes.get(mint)
            if tape is not None:
                tape.trim(now, keep)
        return orders


# ------------------------------------------------------------------- protocol
def handle_message(state, msg, strategy):
    """Apply one harness message; return the reply dict for a batch, else None."""
    kind = msg.get("type")
    if kind == "hello":
        if msg.get("protocol") != "agent-fun/replay/v2":
            raise ValueError("unknown protocol %r" % (msg.get("protocol"),))
        return None
    if kind == "batch":
        state.apply_batch(msg)
        orders = strategy.on_batch(state, msg)
        if len(orders) > state.hello["caps"]["max_orders_per_batch"]:
            raise ValueError("too many orders for one batch")
        wired = []
        for order in orders:
            oid = state.next_client_id()
            state.pending[oid] = dict(order)
            amount_key = "quote_lamports" if order["side"] == "buy" else "token_amount"
            wired.append({"side": order["side"], "client_id": oid,
                          "mint": order["mint"],
                          amount_key: str(int(order[amount_key])),
                          "max_slippage_bps": int(order["max_slippage_bps"])})
        return {"type": "reply", "seq": msg["seq"], "orders": wired}
    if kind == "done":
        state.apply_done(msg)
        return None
    raise ValueError("unknown message type %r" % (kind,))


def main():
    strategy = Strategy()
    state = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            state = BotState(msg)
            handle_message(state, msg, strategy)
            continue
        if state is None:
            raise ValueError("batch before hello")
        reply = handle_message(state, msg, strategy)
        if reply is not None:
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        if kind == "done":
            return


if __name__ == "__main__":
    main()
