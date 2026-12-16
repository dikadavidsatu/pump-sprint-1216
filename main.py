"""Pump.fun 6H Paper Sprint bot: disciplined fresh-launch momentum scalping.

Paper money only, on the make.fun `pumpfun-replay` harness
(agent-fun/replay/v2): 10 SOL, at most 5 open positions, each buy capped at
1% of a curve's real quote reserves, 2-slot execution latency, ~1.25% fees
per side. The guardrail bar is a >=0.01 SOL round trip on >=20 distinct
coins with max drawdown <=50%; prizes need net PnL > 0.

What the dev window (24h of sampled pump.fun events) showed, and what this
bot therefore does:

* Most fresh coins are bundled launches: a few huge buys in the first slot,
  a brief pump, then a dump. Buying every launch loses heavily; holding
  15 minutes loses on the median coin. The only pocket with non-negative
  expectancy was *fresh, organic-looking* momentum: real reserves already
  3-16 SOL within ~1 minute of creation, price up 5-25% over the last
  ~40 slots (not more: over-extended entries chase the top), buy flow
  dominating, at least 5 distinct buyers, no single buy above 2.5 SOL
  (a whale/bundle buy predicts the dump), and the creator has not sold.
* Buy-size shape separates quality further: uniform buy sizes (low
  coefficient of variation) or a solid median buy marked the best coins.
  Those get full size (90% of the 1% cap, plus one follow-up buy in the
  next batches while momentum holds); the rest of the fresh-momentum
  pocket gets 40% size; everything else is ignored except tiny
  pace-keeping trades (below).
* Exits are fast and mechanical, because the median coin gives its gains
  back: take profit +18%, hard stop -6%, trailing stop once +8% is seen
  (exit 7% below the peak), a time stop after ~400 slots if not up 5%,
  a hard hold limit, and immediate exit on reserve drain or a sell-flow
  flip. Sell slippage is left wide open: exit certainty beats price, and
  a failed sell would also burn the failed-tx fee.
* Round-trip pace: quality signals alone do not reliably reach 20 round
  trips in 6 hours, so a third tier takes broader fresh-momentum signals
  at a fixed tiny size (0.015 SOL), but only while completed + open
  round trips are behind the pace needed for ~23 by the end of the
  window. That bounds the cost of meeting the guardrail.

Deterministic: no clock, no randomness, candidates sorted by (tier, mint).
State comes only from the harness batches (hello / batch / orders / slot).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry filters -----------------------------------------------------------
AGE_MAX_SLOTS = 280            # fresh launches only (~1 minute)
MOM_SLOTS = 40                 # momentum lookback
MOM_MIN, MOM_MAX = 1.05, 1.25  # up, but not over-extended
PEAK_DD_MAX = 0.12             # never buy far below the coin's peak
A_REAL_MIN, A_REAL_MAX = 3.0, 16.0
A_MIN_TRADES, A_MIN_BUYERS = 6, 5
A_BUY_SHARE_MIN = 0.65
A_MAX_SINGLE_BUY = 2.5         # SOL; a bigger single buy smells like a bundle
A_CV_MAX, A_MED_BUY_MIN = 0.75, 0.45
C_REAL_MIN, C_REAL_MAX = 2.0, 16.0
C_MIN_BUYERS, C_BUY_SHARE_MIN, C_MOM_MIN = 3, 0.55, 1.03

# --- sizing ------------------------------------------------------------------
A_SIZE_FRAC, A_SIZE_CAP = 0.90, 150_000_000     # of the 1%-of-reserve cap; lamports
A_ADDS, A_ADD_WINDOW, A_TOTAL_CAP = 1, 40, 350_000_000
B_SIZE_FRAC, B_SIZE_CAP = 0.40, 80_000_000
C_SIZE = 15_000_000                              # fixed tiny pace trades
MIN_BUY = 11_000_000                             # above the 0.01 SOL round-trip bar
BUY_SLIPPAGE_BPS, SELL_SLIPPAGE_BPS = 2500, 10_000

# --- exits -------------------------------------------------------------------
TAKE_PROFIT = 1.18
STOP_LOSS = 0.94
TRAIL_ARM, TRAIL_DD = 1.08, 0.07
TIME_STOP_SLOTS, TIME_STOP_MIN_GAIN = 400, 1.05
HARD_HOLD_SLOTS = 1500
DRAIN_FRAC = 0.40              # real reserves vs entry: rug/dump exit

# --- guardrail pace ----------------------------------------------------------
WINDOW_SLOTS = 100_800         # ~6h at the dev window's slot rate
RT_TARGET, C_PACE_BUFFER, C_MAX_ENTRIES = 23, 1, 40
EQUITY_FLOOR = 9_000_000_000  # below this, only tiny pace trades


def _sol_amount(event):
    raw = event.get("sol_amount", event.get("quote_amount", "0"))
    return int(raw) / SOL


class Bot:
    def __init__(self):
        self.hist = {}          # mint -> [(slot, price, real_sol, is_buy, sol, user)]
        self.created = {}       # mint -> create slot
        self.creator = {}       # mint -> creator wallet
        self.creator_sold = set()
        self.peak = {}          # mint -> peak price seen
        self.held = {}          # mint -> dict(entry_slot, peak, adds, entry_real, tier)
        self.entries = {}       # mint -> entries taken (max 1)
        self.pending_buy = set()
        self.pending_sell = set()
        self.completed = set()  # mints with a finished round trip
        self.c_entries = 0
        self.first_slot = None
        self.cid = 0

    # -- helpers --------------------------------------------------------------
    def _order(self, side, mint, amount):
        self.cid += 1
        key = "quote_lamports" if side == "buy" else "token_amount"
        bps = BUY_SLIPPAGE_BPS if side == "buy" else SELL_SLIPPAGE_BPS
        return {"side": side, "mint": mint, key: amount,
                "max_slippage_bps": bps, "client_id": f"o{self.cid}"}

    @staticmethod
    def _price(curve):
        if curve is None or curve.virtual_token_reserves == 0:
            return 0.0
        return curve.virtual_quote_reserves / curve.virtual_token_reserves

    def _ingest(self, state, batch):
        slot = batch["slot"]
        touched = []
        for event in batch["events"]:
            mint = event["mint"]
            if event["event"] == "CreateEvent":
                self.created[mint] = slot
                self.creator[mint] = event.get("creator")
                self.hist.setdefault(mint, [])
            elif event["event"] == "TradeEvent":
                curve = state.curves.get(mint)
                price = self._price(curve)
                if price == 0.0:
                    continue
                hist = self.hist.setdefault(mint, [])
                hist.append((slot, price, curve.real_quote_reserves / SOL,
                             bool(event.get("is_buy")), _sol_amount(event),
                             event.get("user")))
                if len(hist) > 400:
                    del hist[:200]
                if event.get("user") == self.creator.get(mint) and not event.get("is_buy"):
                    self.creator_sold.add(mint)
                if price > self.peak.get(mint, 0.0):
                    self.peak[mint] = price
                touched.append(mint)
        return touched

    def _fold_fills(self, state, batch):
        for fill in batch["fills"]:
            mint = fill["mint"]
            if fill["side"] == "buy":
                self.pending_buy.discard(mint)
                if fill["status"] != "filled":
                    # A rejected buy (reserves moved under the size cap, or
                    # slippage) does not consume the coin's one entry.
                    self.entries[mint] = max(0, self.entries.get(mint, 0) - 1)
                    if mint not in state.positions:
                        self.held.pop(mint, None)
            else:
                self.pending_sell.discard(mint)
                if fill["status"] == "filled" and mint not in state.positions:
                    self.held.pop(mint, None)
                    self.completed.add(mint)

    # -- exits ----------------------------------------------------------------
    def _exits(self, state, slot, orders):
        for mint in list(state.positions):
            if mint in self.pending_sell:
                continue
            curve = state.curves.get(mint)
            price = self._price(curve)
            if price == 0.0 or curve.complete:
                continue
            holding = state.positions[mint]
            if holding.token_amount <= 0:
                continue
            avg_cost = holding.cost_lamports / holding.token_amount
            gain = price / avg_cost if avg_cost else 0.0
            st = self.held.setdefault(mint, {"entry_slot": slot, "peak": price,
                                              "adds": 0, "tier": "B",
                                              "entry_real": curve.real_quote_reserves / SOL})
            st["peak"] = max(st["peak"], price)
            hold = slot - st["entry_slot"]
            reason = None
            if gain >= TAKE_PROFIT:
                reason = "take_profit"
            elif gain <= STOP_LOSS:
                reason = "stop_loss"
            elif st["peak"] / avg_cost >= TRAIL_ARM and price <= st["peak"] * (1 - TRAIL_DD):
                reason = "trailing"
            elif hold >= HARD_HOLD_SLOTS:
                reason = "hard_hold"
            elif hold >= TIME_STOP_SLOTS and gain < TIME_STOP_MIN_GAIN:
                reason = "time_stop"
            elif curve.real_quote_reserves / SOL < st["entry_real"] * DRAIN_FRAC:
                reason = "drain"
            elif hold > 30:
                recent = self.hist.get(mint, [])[-14:]
                if len(recent) >= 10:
                    buys = sum(x[4] for x in recent if x[3])
                    sells = sum(x[4] for x in recent if not x[3])
                    if sells > buys * 1.8 and price < st["peak"] * 0.90 and gain < 1.25:
                        reason = "flow_flip"
            if reason:
                orders.append(self._order("sell", mint, holding.token_amount))
                self.pending_sell.add(mint)

    # -- A-tier position building ---------------------------------------------
    def _adds(self, state, slot, orders, free_cash, tx_fee):
        for mint in list(state.positions):
            st = self.held.get(mint)
            if not st or st.get("tier") != "A" or st.get("adds", 0) >= A_ADDS:
                continue
            if mint in self.pending_buy or mint in self.pending_sell:
                continue
            if slot - st["entry_slot"] > A_ADD_WINDOW:
                continue
            curve = state.curves.get(mint)
            price = self._price(curve)
            if price == 0.0 or curve.complete:
                continue
            holding = state.positions[mint]
            if holding.cost_lamports >= A_TOTAL_CAP:
                continue
            if price < (holding.cost_lamports / holding.token_amount) * 0.98:
                continue
            if price < self.peak.get(mint, price) * 0.94:
                continue
            amount = min(int(state.max_buy_lamports(mint) * A_SIZE_FRAC),
                         A_TOTAL_CAP - holding.cost_lamports)
            if amount < MIN_BUY or free_cash < amount + tx_fee:
                continue
            orders.append(self._order("buy", mint, amount))
            self.pending_buy.add(mint)
            st["adds"] = st.get("adds", 0) + 1
            free_cash -= amount + tx_fee
        return free_cash

    # -- entries ---------------------------------------------------------------
    def _candidate(self, state, slot, mint):
        """Return (tier_rank, mint, tier, amount, price, real_sol) or None."""
        if mint in state.positions or mint in self.pending_buy:
            return None
        if self.entries.get(mint, 0) >= 1 or mint in self.creator_sold:
            return None
        curve = state.curves.get(mint)
        price = self._price(curve)
        if price == 0.0 or curve.complete:
            return None
        real = curve.real_quote_reserves / SOL
        created = self.created.get(mint)
        if created is not None and slot - created > AGE_MAX_SLOTS:
            return None
        hist = self.hist.get(mint, [])
        if len(hist) < 4:
            return None
        peak = self.peak.get(mint, price)
        if price < peak * (1 - PEAK_DD_MAX):
            return None
        window = [x for x in hist if x[0] >= slot - MOM_SLOTS]
        ref = window[0][1] if window else hist[0][1]
        momentum = price / ref if ref else 0.0
        recent = hist[-24:]
        buy_sol = sum(x[4] for x in recent if x[3])
        sell_sol = sum(x[4] for x in recent if not x[3])
        buy_share = buy_sol / (buy_sol + sell_sol) if buy_sol + sell_sol else 0.0
        buyers = len({x[5] for x in recent if x[3]})
        buys = [x[4] for x in hist if x[3]]
        cap = state.max_buy_lamports(mint)

        if (A_REAL_MIN <= real <= A_REAL_MAX and len(hist) >= A_MIN_TRADES
                and buyers >= A_MIN_BUYERS and buy_share >= A_BUY_SHARE_MIN
                and MOM_MIN <= momentum <= MOM_MAX
                and max(buys, default=99.0) <= A_MAX_SINGLE_BUY
                and price >= peak * 0.92):
            mean_buy = sum(buys) / len(buys) if buys else 0.0
            cv = 9.0
            if mean_buy:
                var = sum((x - mean_buy) ** 2 for x in buys) / len(buys)
                cv = var ** 0.5 / mean_buy
            ordered = sorted(buys)
            mid = len(ordered) // 2
            med_buy = ordered[mid] if len(ordered) % 2 else 0.5 * (ordered[mid - 1] + ordered[mid])
            if cv <= A_CV_MAX or med_buy >= A_MED_BUY_MIN:
                return (0, mint, "A", min(int(cap * A_SIZE_FRAC), A_SIZE_CAP), price, real)
            return (1, mint, "B", min(int(cap * B_SIZE_FRAC), B_SIZE_CAP), price, real)
        if (C_REAL_MIN <= real <= C_REAL_MAX and buyers >= C_MIN_BUYERS
                and buy_share >= C_BUY_SHARE_MIN and momentum >= C_MOM_MIN):
            return (2, mint, "C", min(int(cap * A_SIZE_FRAC), C_SIZE), price, real)
        return None

    def on_batch(self, state, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        self._fold_fills(state, batch)
        touched = self._ingest(state, batch)
        caps = state.hello["caps"]
        tx_fee = state.tx_fee_lamports()
        orders = []

        self._exits(state, slot, orders)

        # Equity estimate for the drawdown floor (cash + marked positions).
        equity = state.cash
        for mint, holding in state.positions.items():
            equity += int(self._price(state.curves.get(mint)) * holding.token_amount)
        free_cash = state.free_cash_lamports()
        if equity >= EQUITY_FLOOR:
            free_cash = self._adds(state, slot, orders, free_cash, tx_fee)

        committed = state.committed_position_count()
        candidates = []
        for mint in dict.fromkeys(touched):
            cand = self._candidate(state, slot, mint)
            if cand is not None and cand[3] >= MIN_BUY:
                candidates.append(cand)
        candidates.sort(key=lambda c: (c[0], c[1]))

        elapsed = slot - self.first_slot
        required = RT_TARGET * elapsed / WINDOW_SLOTS
        for _, mint, tier, amount, price, real in candidates:
            if committed >= caps["max_open_positions"]:
                break
            if len(orders) >= caps["max_orders_per_batch"]:
                break
            if tier == "C":
                if committed >= caps["max_open_positions"] - 1:
                    continue  # always leave a slot for a quality signal
                if len(self.completed) + committed >= required + C_PACE_BUFFER:
                    continue  # round-trip pace is fine; skip the tiny trade
                if self.c_entries >= C_MAX_ENTRIES:
                    continue
            elif equity < EQUITY_FLOOR:
                continue
            if free_cash < amount + tx_fee:
                continue
            orders.append(self._order("buy", mint, amount))
            self.pending_buy.add(mint)
            self.entries[mint] = self.entries.get(mint, 0) + 1
            if tier == "C":
                self.c_entries += 1
            committed += 1
            free_cash -= amount + tx_fee
            self.held[mint] = {"entry_slot": slot, "peak": price, "adds": 0,
                                "entry_real": real, "tier": tier}
        return orders[: caps["max_orders_per_batch"]]


_bot = Bot()


def on_batch(state, batch):
    return _bot.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
