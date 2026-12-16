"""Local backtest of main.py on the kit's dev dataset.

Approximates the pumpfun-replay harness: batches grouped by slot, orders
executed 2 slots after the decision (after that slot's events, the
conservative ordering), buys capped at 1% of real quote reserves, at most
5 open positions, 1.25% fees per side plus 0.000105 SOL tx fee per order,
constant-product fills on the virtual reserves, positions flattened at the
end. It is an approximation for strategy comparison, not the grader.

Usage:
    python3 tools/backtest.py <kit-dir>   # dir holding dataset/events/*.ndjson.gz

Prints per-6h-slice results (the dev window is 24h) for the bot and for an
equal-weight buy-and-hold baseline, plus the hold-cash reference.
"""

import collections
import glob
import gzip
import json
import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "vendor"))

import main as bot_main  # noqa: E402

SOL = 1_000_000_000
TX_FEE = 105_000
FEE_BPS = 125
LATENCY = 2


class Curve:
    __slots__ = ("mint", "created_slot", "virtual_token_reserves",
                 "virtual_quote_reserves", "real_token_reserves",
                 "real_quote_reserves", "reserves_slot", "trades", "complete")

    def __init__(self, mint, created_slot):
        self.mint = mint
        self.created_slot = created_slot
        self.virtual_token_reserves = 0
        self.virtual_quote_reserves = 0
        self.real_token_reserves = 0
        self.real_quote_reserves = 0
        self.reserves_slot = created_slot or 0
        self.trades = 0
        self.complete = False


class Holding:
    __slots__ = ("token_amount", "cost_lamports")

    def __init__(self, token_amount, cost_lamports):
        self.token_amount = token_amount
        self.cost_lamports = cost_lamports


class Pending:
    __slots__ = ("order", "seq", "decided_slot")

    def __init__(self, order, seq, decided_slot):
        self.order = order
        self.seq = seq
        self.decided_slot = decided_slot


class FakeState:
    """The slice of the SDK BotState interface main.py uses."""

    def __init__(self):
        self.hello = {"caps": {"max_open_positions": 5, "max_orders_per_batch": 16,
                               "max_order_bps_of_real_reserve": 100},
                      "capital": {"lamports": str(10 * SOL)},
                      "fees": {"base_fee_lamports": "5000",
                               "priority_fee_lamports": "100000"}}
        self.cash = 10 * SOL
        self.positions = {}
        self.curves = {}
        self.pending = {}
        self.slot = -1

    def tx_fee_lamports(self):
        return TX_FEE

    def max_buy_lamports(self, mint):
        curve = self.curves.get(mint)
        if curve is None or curve.complete:
            return 0
        return curve.real_quote_reserves // 100

    def committed_position_count(self):
        mints = set(self.positions)
        for pending in self.pending.values():
            if pending.order["side"] == "buy":
                mints.add(pending.order["mint"])
        return len(mints)

    def free_cash_lamports(self):
        free = self.cash
        for pending in self.pending.values():
            free -= TX_FEE
            if pending.order["side"] == "buy":
                free -= int(pending.order["quote_lamports"])
        return free


class Sim:
    def __init__(self, decide, by_slot, slots, start, end):
        self.decide = decide
        self.by_slot = by_slot
        self.slots = slots
        self.start, self.end = start, end
        self.state = FakeState()
        self.queue = []          # (exec_slot, order)
        self.fills = []
        self.buy_cost = collections.Counter()
        self.round_trips = set()
        self.sells = []          # (cost, proceeds)
        self.peak_equity = 10 * SOL
        self.max_dd = 0.0

    def _fill(self, order, status, slot, quote=0, tokens=0):
        return {"client_id": order.get("client_id", "x"), "mint": order["mint"],
                "side": order["side"], "status": status, "slot": slot,
                "quote_lamports": str(quote), "token_amount": str(tokens)}

    def execute(self, order, slot):
        state = self.state
        mint = order["mint"]
        curve = state.curves.get(mint)
        state.pending.pop(order.get("client_id"), None)
        if curve is None or curve.complete or curve.virtual_token_reserves == 0:
            state.cash -= TX_FEE
            return self._fill(order, "rejected", slot)
        if order["side"] == "buy":
            quote = int(order["quote_lamports"])
            others = [m for m in state.positions if m != mint]
            if quote > curve.real_quote_reserves // 100 or quote <= 0 or len(others) >= 5:
                state.cash -= TX_FEE
                return self._fill(order, "rejected", slot)
            tokens = curve.virtual_token_reserves * quote // (curve.virtual_quote_reserves + quote)
            fee = quote * FEE_BPS // 10_000
            state.cash -= quote + fee + TX_FEE
            curve.virtual_quote_reserves += quote
            curve.virtual_token_reserves -= tokens
            curve.real_quote_reserves += quote
            curve.real_token_reserves -= tokens
            holding = state.positions.setdefault(mint, Holding(0, 0))
            holding.token_amount += tokens
            holding.cost_lamports += quote + fee + TX_FEE
            self.buy_cost[mint] += quote
            return self._fill(order, "filled", slot, quote, tokens)
        holding = state.positions.get(mint)
        tokens = min(int(order["token_amount"]), holding.token_amount if holding else 0)
        if tokens <= 0:
            state.cash -= TX_FEE
            return self._fill(order, "rejected", slot)
        gross = curve.virtual_quote_reserves * tokens // (curve.virtual_token_reserves + tokens)
        gross = min(gross, curve.real_quote_reserves)
        fee = gross * FEE_BPS // 10_000
        state.cash += gross - fee - TX_FEE
        curve.virtual_quote_reserves -= gross
        curve.virtual_token_reserves += tokens
        curve.real_quote_reserves -= gross
        curve.real_token_reserves += tokens
        cost_out = int(holding.cost_lamports * tokens / holding.token_amount)
        self.sells.append((cost_out, gross - fee - TX_FEE))
        holding.token_amount -= tokens
        holding.cost_lamports -= cost_out
        if holding.token_amount == 0:
            del state.positions[mint]
            if self.buy_cost[mint] >= 10_000_000:
                self.round_trips.add(mint)
        return self._fill(order, "filled", slot, gross, tokens)

    def run(self):
        state = self.state
        seq = 0
        for slot in self.slots:
            if slot < self.start:
                continue
            if slot > self.end:
                break
            state.slot = slot
            events = self.by_slot[slot]
            for event in events:
                mint = event["mint"]
                if event["event"] == "CreateEvent":
                    curve = Curve(mint, slot)
                    curve.virtual_quote_reserves = int(event["virtual_quote_reserves"])
                    curve.virtual_token_reserves = int(event["virtual_token_reserves"])
                    curve.real_token_reserves = int(event["real_token_reserves"])
                    state.curves[mint] = curve
                elif event["event"] == "TradeEvent":
                    curve = state.curves.get(mint) or Curve(mint, None)
                    state.curves[mint] = curve
                    curve.virtual_quote_reserves = int(event["virtual_quote_reserves"])
                    curve.virtual_token_reserves = int(event["virtual_token_reserves"])
                    curve.real_quote_reserves = int(event["real_quote_reserves"])
                    curve.real_token_reserves = int(event["real_token_reserves"])
                    curve.trades += 1
                else:
                    curve = state.curves.get(mint) or Curve(mint, None)
                    state.curves[mint] = curve
                    curve.complete = True
                    if mint in state.positions:
                        self.fills.append(self.execute(
                            {"side": "sell", "mint": mint, "client_id": "_complete",
                             "token_amount": state.positions[mint].token_amount}, slot))
            due = [q for q in self.queue if q[0] <= slot]
            self.queue = [q for q in self.queue if q[0] > slot]
            for _, order in due:
                self.fills.append(self.execute(order, slot))
            batch = {"seq": seq, "slot": slot, "events": events,
                     "fills": self.fills, "marks": [],
                     "account": {"cash_lamports": str(state.cash), "positions": []}}
            self.fills = []
            for order in (self.decide(state, batch) or [])[:16]:
                state.pending[order["client_id"]] = Pending(order, seq, slot)
                self.queue.append((slot + LATENCY, order))
            seq += 1
            if seq % 50 == 0:
                equity = state.cash + sum(
                    (state.curves[m].virtual_quote_reserves
                     / state.curves[m].virtual_token_reserves * h.token_amount)
                    if m in state.curves and state.curves[m].virtual_token_reserves else 0
                    for m, h in state.positions.items())
                self.peak_equity = max(self.peak_equity, equity)
                self.max_dd = max(self.max_dd, 1 - equity / self.peak_equity)
        for mint in list(state.positions):
            self.execute({"side": "sell", "mint": mint, "client_id": "_flatten",
                          "token_amount": state.positions[mint].token_amount}, self.end)
        wins = sum(1 for cost, proceeds in self.sells if proceeds > cost)
        return {"pnl_sol": (state.cash - 10 * SOL) / SOL,
                "round_trips": len(self.round_trips),
                "win_rate": wins / len(self.sells) if self.sells else 0.0,
                "max_dd": self.max_dd}


def load(kit_dir):
    events = []
    for path in sorted(glob.glob(os.path.join(kit_dir, "dataset", "events", "*.ndjson.gz"))):
        with gzip.open(path, "rt") as handle:
            for line in handle:
                events.append(json.loads(line))
    events.sort(key=lambda e: (int(e["slot"]), int(e.get("chain_seq", 0))))
    by_slot = collections.OrderedDict()
    for event in events:
        by_slot.setdefault(int(event["slot"]), []).append(event)
    return by_slot, sorted(by_slot)


def equal_weight():
    """Buy 0.05 SOL of each coin once it can, then hold (baseline shape)."""
    seen = set()
    cid = [0]

    def decide(state, batch):
        orders = []
        for event in batch["events"]:
            if event["event"] != "TradeEvent":
                continue
            mint = event["mint"]
            if mint in seen:
                continue
            cap = state.max_buy_lamports(mint)
            if cap >= 5_000_000:
                seen.add(mint)
                if state.committed_position_count() < 5 and state.cash > 60_000_000:
                    cid[0] += 1
                    orders.append({"side": "buy", "mint": mint,
                                   "quote_lamports": min(cap, 50_000_000),
                                   "max_slippage_bps": 10_000,
                                   "client_id": f"ew{cid[0]}"})
        return orders

    return decide


def report(label, make_decide, by_slot, slots):
    span = slots[-1] - slots[0]
    quarter = span // 4
    rows = []
    for i in range(4):
        sim = Sim(make_decide(), by_slot, slots,
                  slots[0] + i * quarter, slots[0] + (i + 1) * quarter)
        rows.append(sim.run())
    pnls = [r["pnl_sol"] for r in rows]
    print(f"{label:22s} slices(SOL)={[round(p, 3) for p in pnls]} "
          f"total={sum(pnls):+.3f} median={statistics.median(pnls):+.3f} "
          f"round_trips={[r['round_trips'] for r in rows]} "
          f"win={[round(r['win_rate'], 2) for r in rows]} "
          f"max_dd={[round(r['max_dd'], 3) for r in rows]}")
    return rows


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    by_slot, slots = load(sys.argv[1])
    print(f"dev window: {len(slots)} slots with events, "
          f"{slots[0]}..{slots[-1]} (4 slices of ~6h)")
    report("this bot", lambda: bot_main.Bot().on_batch, by_slot, slots)
    report("equal-weight hold", equal_weight, by_slot, slots)
    print("hold cash              slices(SOL)=[0, 0, 0, 0] total=+0.000 "
          "round_trips=[0, 0, 0, 0] (fails the 20-coin guardrail)")
