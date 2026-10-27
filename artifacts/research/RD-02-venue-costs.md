# RD-02 — Execution-cost comparison across venues at our order sizes

**Date checked:** 2026-10-27 (UTC). **Spec:** `SPEC-W2-10` (`specs/WAVE-2-stop-bleed-and-replay.md`).
**Covers:** `RD-02`; feeds `FBOT-03(b)` (retire Alpaca crypto spot churn), `FBOT-08` (Polymarket
paper/calibration gym), `FBOT-09` (Hyperliquid paper/testnet track).
**Machine-readable table:** `research/rd02_cost_table.json`. **Recomputation + consistency gate:**
`research/rd02_analysis.py` (`.venv/bin/python -m research.rd02_analysis --print-markdown`).

Every number below is either captured from a live/documented source on 2026-10-27 (endpoint, values
and capture timestamp are recorded in each row's `source`/`evidence` block) or derived from the
SPEC-W2-07 cost formula. Nothing is a remembered or assumed fee. What could **not** be verified is
listed in §9 and marked `lower bound` in the table.

---

## 1. Bottom line — the three owner questions

**(a) Is Alpaca crypto spot too expensive? Yes — by a wide margin, and churn makes it worse.**
All-in round trip at our small-profile size ($100) is **69.15 bps**, of which **50 bps is pure taker
fee** (25 bps/side, Alpaca crypto Tier 1), 3.68 bps is the measured BTC/USD quote spread, 10.47 bps
is slippage (0.10 × the measured 1h ATR of 52.3 bps, per side) and 5 bps is the live decision buffer.
At the growth profile ($5,000) the cost **rises to 79.62 bps** because a $5,000 order is **2.5 % of
Alpaca's own BTC/USD 20-day ADV ($199,833/day)** and needs two hourly clips to stay inside
`MAX_PARTICIPATION_PCT = 0.02`. For ETH/USD it is worse: $5,000 is **13.0 %** of a $38,458/day venue
ADV (seven clips). On the realised book the retired hourly loop paid **14.47 bps/day** of churn drag
(9 BTC round trips in 43 days; median holding period 14.0 h) — against a model edge of roughly
10–20 bps/day. That is a structurally negative-expectancy route, which is exactly why `FBOT-03(b)`
retires it.

**(b) The cheapest credible crypto route is Hyperliquid perps — maker-limit at ~1.5 bps/side, and the
funding-arbitrage leg when annualised funding clears the fee+spread hurdle.** All-in at $100 is
**8.00 bps** for a maker/maker round trip (3.0 bps of Tier-0 maker fees + 5 bps buffer; **14.00 bps**
if both legs take), i.e. **8.6× cheaper than Alpaca crypto** and **3.0× cheaper than Alpaca equities**
(24.32 bps). Hyperliquid has a *cost headroom* of **61.15 bps** of unmeasured spread before it stops
being the cheapest crypto route — so the recommendation survives the missing book measurement by a
wide margin. The funding leg is the real prize: Hyperliquid quotes funding as **0.01 % per 8 h = 1 bp
per 8 h = 0.125 bps/h = 3.0 bps/day = 10.95 % simple APR** (interest component paid to shorts) at zero
premium, so a delta-neutral short-perp + long-spot position costs **11.0 bps** to put on and take off
(1.5+1.5 bps perp maker + 4.0+4.0 bps spot maker) — cleared by **11.0 / 3.0 = 3.67 days** of baseline
carry. Conversely, *holding a long perp* costs **3.0 bps/day** of carry: 11 bps for a 1-day hold, 23 bps
for 5 days, 68 bps for 20 days. → `FBOT-09` must measure live funding and book depth on testnet before
any capital decision.

**(c) Two markets deserve a Wave 6 track, and only in a specific shape.**
`FBOT-08` (Polymarket CLOB calibration gym): the measured geopolitics market is genuinely **fee-free**
(protocol `base_fee = 0`, and geopolitics/world-events are documented fee-free), but the all-in round
trip is still **545.54 bps at $5/$100** and **1,103.35 bps at $5,000** because a 1-cent bid/ask on an
18.5-cent contract is 540.54 bps of notional (midpoint convention) and the $5,000 walk adds 145 bps of
depth impact. Fee-bearing categories are worse: the measured politics market (rate 0.04, p = 0.385) adds
**246 bps/side of taker fee** on top of 311.69 bps of spread+depth → **808.69 bps** at $100. The gym is
therefore only credible as a **maker-only or geopolitics-only, paper-only** track, and any claimed
edge below ~500 bps of
notional is untradable there.
`FBOT-09` (Hyperliquid paper/testnet): cheapest crypto execution (§b) *and* the only venue where
carrying a position can **pay** instead of cost.

---

## 2. What "our order sizes" means

`SPEC-W2-10` asks for `MAX_POSITION_SIZE` per profile. The code's actual profile caps
(`src/guardrails.py::_RISK_PROFILES`, `config.MAX_POSITION_SIZE`) are:

| Size key | Profile | Cap |
|---|---|---|
| `$5` | `research` / `soak` (paper defaults, `config.MAX_POSITION_SIZE = 5.00`) | $5 |
| `$100` | `micro_live` | $100 |
| `$5,000` | `growth_live` (`max_position_size_abs = 5000`, and `min($5000, 0.12 × equity)`) | $5,000 |

`small_live` ($1,000) interpolates between the `$100` and `$5,000` columns; it is omitted from the
table to match the three sizes the spec names. Note the naming drift in the spec shorthand
("micro / small / growth" = $5 / $100 / $5,000): in code, the $5 tier is the `research`/`soak` paper
default and `micro_live` is $100. The **sizes** are what the comparison depends on, and those are
$5, $100 and $5,000.

**Cost formula (SPEC-W2-07, one implementation):**

```
round_trip_bps = spread_bps                     # FULL quoted spread, paid once
               + 2 × commission_bps_per_side
               + 2 × slippage_bps_per_side
               + 2 × venue_fee_bps_per_side
               + safety_margin_bps              # 5.0 bps live decision buffer
round_trip_usd = round_trip_bps × notional / 1e4 + ai_cost_per_decision_usd
```

implemented once in `src/edge.py::all_in_round_trip_cost_bps`, shared by the live net-edge hurdle and
`src/replay.py::CostModel` (SPEC-W2-07 I3). This artifact recomputes each row from its per-side inputs
through that function (`research/rd02_analysis.py::size_cost_bps`) and fails the check on any
mismatch.

For Polymarket rows, `spread_bps` is derived from the captured best bid/ask with the same midpoint
convention as `src/edge.py:404-405`: `(ask - bid) / ((ask + bid) / 2) * 1e4`. Dividing by the ask is
wrong and understated the geopolitics row (526.316 instead of 540.540541 bps); the regression test
`test_raw_captured_quote_to_spread_bps_matches_midpoint_formula` recomputes every captured quote.

---

## 3. Comparison table at $5 / $100 / $5,000

All-in live-hurdle cost (includes the 5 bps safety buffer). `(lower bound)` marks a row where one
input could not be measured on this host (§9).

| venue | instrument | all-in $5 | all-in $100 | all-in $5,000 | $5 cost | $100 cost | $5,000 cost | break-even (bps @ $100) | verification |
|---|---|---|---|---|---|---|---|---|---|
| alpaca_equities | US equities & ETFs, fractional (SPY/QQQ/IWM/AAPL/TLT/HYG/LQD/GLD sample) | 24.32 | 24.32 | 24.32 | $0.0122 | $0.2432 | $12.1588 | 24.32 | verified_schedule_and_quotes |
| alpaca_crypto_spot | Alpaca crypto spot, BTC/USD (ETH/USD comparable) | 69.15 | 69.15 | 79.62 | $0.0346 | $0.6915 | $39.8090 | 69.15 | verified_schedule_and_quotes |
| hyperliquid_perps | Hyperliquid perps (BTC-USD perp; funding-arb = short perp + long spot) | 8.00 | 8.00 | 8.00 | $0.0040 | $0.0800 | $4.0000 | 8.00 (lower bound) | schedule_documented_live_book_unverified |
| polymarket_clob_geopolitics | Polymarket CLOB, geopolitics/world-events (measured market: Will the U.S. invade Iran before 2027?) | 545.54 | 545.54 | 1103.35 | $0.2728 | $5.4554 | $551.6733 | 545.54 | verified_fee_and_book |
| polymarket_clob_fee_bearing | Polymarket CLOB, fee-bearing category (measured market: Will J.D. Vance win the 2028 Republican presidential nomination?) | 808.69 | 808.69 | 953.01 | $0.4043 | $8.0869 | $476.5052 | 808.69 | verified_fee_schedule_and_book |

**Venue costs only** (the 5 bps decision buffer removed, so this is the honest fee+spread+slippage
comparison):

| venue | venue cost $5 | venue cost $100 | venue cost $5,000 |
|---|---|---|---|
| alpaca_equities | 19.32 | 19.32 | 19.32 |
| alpaca_crypto_spot | 64.15 | 64.15 | 74.62 |
| hyperliquid_perps | 3.00 | 3.00 | 3.00 |
| polymarket_clob_geopolitics | 540.54 | 540.54 | 1098.35 |
| polymarket_clob_fee_bearing | 803.69 | 803.69 | 948.01 |

### 3.1 Measured inputs behind the rows

| input | value | how measured (2026-10-27) |
|---|---|---|
| Equity quoted spread | **1.02 bps** median of 8 liquid tickers (SPY 0.39, QQQ 0.70, IWM 0.72, AAPL 2.03, TLT 1.23, HYG 1.29, LQD 0.96, GLD 1.09) | Alpaca `get_stock_quotes`, IEX feed, 2026-10-26 16:00–16:05Z samples (1k–62k quotes/ticker) |
| Equity ATR20 (slippage input) | median **91.47 bps** of price | Alpaca daily IEX bars, 20-day mean (high−low)/close |
| Equity ADV | median **$362.0 M/day** → $5,000 is 0.0014 % of ADV | same bars (IEX volume is a lower bound on consolidated volume) |
| Crypto quoted spread | **3.68 bps** BTC/USD (bid 79520.60 / ask 79549.90); ETH/USD 2.82 bps | Alpaca `get_crypto_latest_quote`, live at 2026-10-27 07:43Z (BTC samples: 1.99, 2.49, 3.68 bps) |
| Crypto 1h ATR | **52.34 bps** BTC/USD, 66.45 bps ETH/USD | Alpaca 1h crypto bars, last 24 bars |
| Alpaca crypto venue ADV | **$199,833/day** BTC/USD, **$38,458/day** ETH/USD | Alpaca daily crypto bars × close (venue-internal volume, not global) |
| Hyperliquid fee tier | Tier 0 base: **taker 4.5 bps, maker 1.5 bps**; spot maker 4.0 bps | `hyperliquid.gitbook.io/hyperliquid-docs/trading/fees` (captured 2026-10-27, table quoted in the JSON row) |
| Hyperliquid funding | interest component **0.125 bps/hour** = 3.0 bps/day = 10.95 % simple APR to shorts (venue quotes **0.01 % per 8 h = 1 bp/8 h**) | `.../trading/funding.md` (captured 2026-10-27). **Live premium not measured** |
| Polymarket fees | geopolitics **0**; Politics/Finance/Tech/Mentions taker rate **0.04** of `shares × p × (1−p)` | `docs.polymarket.com/trading/fees` (captured 2026-10-27) + `GET clob.polymarket.com/fee-rate` per measured market (`base_fee` 0 for geopolitics, 1000 for the fee-bearing one) |
| Polymarket depth | Iran (p≈0.185): bid 0.18 / ask 0.19, 76 ask levels; Vance (p≈0.385): bid 0.379 / ask 0.391, 142 ask levels | `GET clob.polymarket.com/book`, VWAP depth walk for $5/$100/$5,000 with the exit sold into the bid book |
| Minimum order size | equities: fractional (Alpaca's $1-notional fractional rule; `get_asset` confirms `fractionable=true` for SPY/AAPL/TLT and `false` for SETH), crypto ~$1 (BTC/USD min order 1.2504e-05 BTC ≈ $1 at the measured price), Hyperliquid ~$10, Polymarket 5 shares ($0.95 at the measured price) | Alpaca `get_asset` metadata; Hyperliquid contract docs; CLOB `minimum_order_size` |

---

## 4. Size sensitivity — where cost actually changes

| venue | size behaviour | driver |
|---|---|---|
| `alpaca_equities` | **flat** 24.32 bps at every size | participation ≤ 0.0014 % of ADV, so the ATR slippage floor dominates; the cost is size-invariant in our range |
| `alpaca_crypto_spot` | **+10.47 bps from $100 → $5,000** (69.15 → 79.62) | participation crosses `MAX_PARTICIPATION_PCT`: $5,000 = 2.5 % of BTC ADV (2 clips), 13.0 % of ETH ADV (7 clips) |
| `hyperliquid_perps` | **flat** 8.00 bps (no depth data to price size) | maker fill at the limit price; the CLI shows 0.0 spread as an explicit *lower bound* |
| `polymarket_clob_geopolitics` | **+557.8 bps from $100 → $5,000** (545.54 → 1,103.35) | depth walk: 2.6e4 shares at $0.19 exhausts the top level (1.88e4) and walks into 0.20; the exit walk into bids is thinner still |
| `polymarket_clob_fee_bearing` | **+144.3 bps from $100 → $5,000** (808.69 → 953.01) | smaller spread contribution (priced deeper), but the 246 bps/side taker fee stays |

Read the Polymarket rows in *probability points*, not just bps: 540.54 bps at p = 0.185 is a 1-cent
bid/ask (midpoint convention, `(ask - bid) / mid`), and 311.69 bps at p = 0.385 is a 1.2-cent
bid/ask. The venue's zero protocol fee does not make a 1-cent-wide book cheap.

---

## 5. Holding costs the fill table cannot show

| route | trade cost | carry | cost of a 1-day hold | 5-day | 20-day |
|---|---|---|---|---|---|
| Alpaca crypto spot (BTC) | 69.15 bps | **+14.47 bps/day measured churn drag** (9 round trips / 43 days) | 83.62 bps | 141.52 bps | 358.62 bps |
| Hyperliquid perp, **long** | 8.00 bps | **−3.0 bps/day** funding (interest component, zero premium) | 11.00 bps | 23.00 bps | 68.00 bps |
| Hyperliquid perp, **short** (funding arb) | 11.00 bps incl. spot hedge | **+3.0 bps/day** funding income | 8.00 bps (still net cost) | −4.00 bps (net income) | −49.00 bps (net income) |
| Alpaca equities | 24.32 bps | 0 (no borrow, long-only) | 24.32 bps | 24.32 bps | 24.32 bps |

The retired `FBOT-03(b)` behaviour re-decided crypto **every hourly loop**: one hourly round trip is
69.15 bps, so a loop that flipped every hour would have paid **1,659.6 bps/day**. The realised book
did not flip hourly (median BTC hold 14.0 h) and still paid 14.47 bps/day for −$8.58 (BTC) and −$56.51
(ETH) of realised PnL across 30 crypto fills.

---

## 6. Ranking (recomputed; the artifact must match this block)

<!-- RD02:RANKING -->

| rank | venue | all-in bps at $100 | lower bound | verification |
|---|---|---|---|---|
| 1 | hyperliquid_perps | 8.000 | yes | schedule_documented_live_book_unverified |
| 2 | alpaca_equities | 24.318 | no | verified_schedule_and_quotes |
| 3 | alpaca_crypto_spot | 69.151 | no | verified_schedule_and_quotes |
| 4 | polymarket_clob_geopolitics | 545.541 | no | verified_fee_and_book |
| 5 | polymarket_clob_fee_bearing | 808.688 | no | verified_fee_schedule_and_book |

<!-- /RD02:RANKING -->

---

## 7. Answers, with the numbers that carry them

### (a) Alpaca crypto spot is too expensive — yes

* **69.15 bps** all-in at $100: 50 bps taker fee (72 % of the cost), 3.68 bps spread, 10.47 bps
  slippage, 5 bps buffer. **79.62 bps** at $5,000.
* **8.6×** the Hyperliquid maker round trip (8.00 bps) and **2.8×** the equity round trip
  (24.32 bps) at the same size.
* Venue liquidity is thin: $5,000 = 2.5 % of Alpaca's BTC ADV (needs 2 clips), $5,000 = 13.0 % of ETH
  ADV (needs 7 clips) — so the growth profile cannot even express the order in one loop without
  breaching `MAX_PARTICIPATION_PCT`.
* Measured churn drag is 14.47 bps/day against a 10–20 bps/day model edge, and realised crypto PnL is
  negative (BTC −$8.58, ETH −$56.51).
* Conclusion: the spec's estimate of "30–55 bps round-trip + spread + 1h churn" is if anything
  **optimistic**. Retiring `FBOT-03(b)` is justified by measurement, not taste.

### (b) The cheapest credible crypto route is Hyperliquid perps maker-limit / funding arb

* Maker/maker round trip **8.00 bps** all-in (**3.00 bps** venue cost only); taker/taker **14.00 bps**.
* **Cost headroom 61.15 bps**: Hyperliquid can absorb that much *unmeasured* round-trip spread and
  still be cheaper than Alpaca crypto at $100. (BTC perp spreads are historically 1–3 bps, so the
  conclusion is not fragile.)
* The spec's planning estimate of "~1.0 bp maker / 3.5–4.5 bps taker" is optimistic on the maker leg:
  the captured fee table documents **Tier 0 maker 1.5 bps / taker 4.5 bps** (the 1.5 bps maker rate is
  what this artifact uses). Even at 1.5 bps the maker round trip is 3.0 bps of fees — 17× cheaper than
  Alpaca crypto's 50 bps taker round trip.
* **Funding arbitrage**: short perp + long spot costs **11.0 bps** round trip and earns the interest
  component of funding (**0.01 % per 8 h = 1 bp/8 h = 0.125 bps/hour = 3.0 bps/day = 10.95 % simple
  APR**) → break-even **11.0 / 3.0 = 3.67 days**. The trade is only valid while annualised funding
  clears the fee + spread hurdle, and the premium component can flip it negative, so `FBOT-09` must
  record funding distributions on testnet before sizing.
* Caveat: this row is a **lower bound** — see §9.

### (c) Which markets deserve a Wave 6 track

* **`FBOT-08` — Polymarket CLOB calibration gym:** run it **paper-only, maker-only or
  geopolitics/world-events only**. Fee-free geopolitics still costs **545.54 bps** at $5/$100 and
  **1,103.35 bps** at $5,000 (spread + depth). Fee-bearing categories add **246 bps/side** at
  p = 0.385 (492 bps round trip), i.e. **808.69 bps** all-in at $100; at p = 0.5 the taker fee alone
  is 200 bps/side. A "calibration gym" that pays 800 bps round trip is a calibration gym for
  market-making, not for taker alpha — that is a scope statement, not an obstacle.
* **`FBOT-09` — Hyperliquid paper/testnet:** the cheapest crypto execution route (8.00 bps all-in as a
  maker, 61.15 bps of headroom) and the only route where carry is income rather than cost. Wave 6 must
  (i) capture live L2 depth at our sizes, (ii) record hourly funding for 30+ days, (iii) prove the
  margin/liquidation accounting on testnet, and (iv) re-verify the $10 minimum order value.
* **Not** a Wave 6 track: Alpaca crypto spot (69–80 bps all-in, thin venue ADV, negative realised PnL).

---

## 8. What is verified vs what is not

**Verified on 2026-10-27 (values captured in the JSON `evidence` blocks):**

* Alpaca equity quotes (IEX feed) and daily bars; Alpaca crypto quotes, 1h ATR and venue ADV.
* Alpaca fee schedules (crypto Tier 1 maker 15 / taker 25 bps; equities commission-free) and asset
  metadata (fractional flags, crypto minimum order sizes).
* Hyperliquid perps/spot **fee tiers** and the **funding formula** (docs, quoted).
* Polymarket **fee schedule + formula** (docs, cross-checked against the docs' own 100-share table),
  per-market `fee-rate`, `minimum_order_size`, `minimum_tick_size`, and live L2 books for two markets.

**Not verified (explicitly marked `lower bound` / `unverified_fields`):**

* **Hyperliquid live book depth and live funding premium.** The `/info` endpoint is POST-only and this
  analysis host has no public read access. `spread_bps = 0` and `slippage_bps = 0` are therefore
  optimistic by construction; the 61.15 bps headroom in §7(b) is the precise sensitivity. This is the
  one number that could move the ranking, and it is why the Hyperliquid track is **testnet/paper only
  in Wave 2** and must be re-measured before `FBOT-09` is accepted.
* **Consolidated (SIP) equity spread.** Measured on the IEX feed — the same feed the live bot reads —
  so it is the *executable* spread for this bot, but it is not the consolidated NBBO.
* **Polymarket fee-bearing `base_fee` unit.** The venue field returns `1000` for fee-bearing markets
  and `0` for geopolitics; its documented meaning is not stated, so the documented category formula
  (`rate × p × (1−p)`) was used and validated against the docs' published dollar table.
* **Hyperliquid $10 minimum order value** is a venue contract observed in error responses, not
  restated on the captured docs page; Wave 6 testnet must confirm it.
* **No slippage was measured from our own fills** (we have no crypto fills on Hyperliquid/Polymarket).
  Equity and crypto slippage are model outputs (`0.10 × ATR`, floored at 2 bps/side), not
  fill-calibrated.

---

## 9. What would change the conclusion

1. **Hyperliquid L2 depth at $5–$5,000 is materially worse than 61 bps of round-trip spread** (i.e.
   > ~30 bps per side). Then Alpaca crypto becomes competitive on cost — but still not on carry,
   because the funding leg is a structural income source Alpaca spot does not have.
2. **Alpaca re-tiers crypto fees** (e.g. to the $10 M+ 30-day volume tier: maker 5 / taker 15 bps
   per side → maker/maker round trip 23 bps, taker/taker 43 bps all-in). Even 23 bps is 2.9× the
   Hyperliquid maker round trip, and re-tiering does not fix the 2.5 %-of-ADV participation problem
   at $5,000.
3. **Polymarket introduces maker rebates that exceed the spread** for the sizes we trade. The docs
   already describe a Maker Rebates Program (25 % of fees for most categories), which could make a
   maker-only gym cheap; it cannot make taker entries cheap.
4. **Our order size drops below ~$50.** At $5 the per-venue ranking is unchanged, but the absolute
   costs stop mattering versus fixed costs (AI spend per decision), so the comparison shifts to
   SPEC-W2-07's fixed-cost term.

---

## 10. Reproduce

```bash
.venv/bin/python -m research.rd02_analysis --print-markdown   # recompute + print table/ranking
.venv/bin/python -m research.rd02_analysis                    # schema + arithmetic + report consistency
.venv/bin/python -m pytest tests/test_research_rd02.py -q
```

Exit code is non-zero if any row fails schema, any stored cost disagrees with the recomputation, or any
report claim disagrees with the table.
