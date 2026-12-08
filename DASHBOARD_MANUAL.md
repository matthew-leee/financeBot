# financeBot V16 Dashboard Manual (Explained Like You're 5)

Welcome! This is the complete, step-by-step picture-book guide to **https://finance.lickjai.date** — written as if you have **never touched stocks, crypto, or finance in your entire life**.

Every single tab, box, button, slider, chart, badge, subtitle, and table column on the screen is explained below in plain everyday English.

---

## Before You Click Anything: The 30-Second Big Picture

Imagine you built **5 little helper robots** and want to see if any of them are actually good at making money **before** you ever hand them real cash.

1. **Right now, EVERY robot is using Monopoly money ("paper trading").**
   - Zero real dollars are at risk.
   - The robots watch **real live prices** from real markets, write down what they *would* buy and sell in their notebooks, and keep score honestly.
2. **This dashboard is a glass window — NOT a steering wheel.**
   - It is strictly **read-only**.
   - You **cannot** accidentally buy a stock, sell a coin, move money, or break the bot by clicking anything on this page. Even the sliders on Tab 02 are just a pretend "what-if" calculator.
3. **The 3 "stores" your robots watch:**
   - **US Stock Market (Alpaca):** Big everyday companies like Apple (`AAPL`), Meta (`META`), or bundles of companies like `SPY` (the 500 biggest US companies). Open Monday–Friday, 9:30 AM – 4:00 PM New York time.
   - **Crypto Market (Hyperliquid):** Digital coins like Bitcoin (`BTC`), Ethereum (`ETH`), Solana (`SOL`), and `HYPE`. Open 24 hours a day, 7 days a week.
   - **Prediction Markets (Polymarket & Kalshi):** Giant online "Yes or No" question shops (for example: *"Will it rain in NYC tomorrow?"* or *"Will Team A win?"*). You buy a **YES** or **NO** ticket for somewhere between `$0.01` and `$0.99`. If you're right, the ticket pays **`$1.00`**. If you're wrong, it pays **`$0.00`**.

---

## Part 1: The Left Sidebar (Control Deck)

This is the vertical strip on the left side of your screen.

### 1. Top Box: `FINANCEBOT V16` / `READ-ONLY CONTROL DECK`
- **Subtitle:** *"Cannot place trades or mutate disk state."*
- **What it means:** Reassurance that this webpage can only *read* the robots' notebooks — it has zero ability to place trades or edit files.

### 2. Button: `↻ REFRESH SNAPSHOT`
- **What it does:** Re-reads all the robots' notebooks right now and updates every number on the page.
- **When to click it:** Anytime you've left the page open for a few minutes and want the freshest numbers (just like refreshing a scoreboard during a game).

### 3. Text Box: `DATA DIRECTORY`
- **Default value:** `/opt/financebot`
- **What it does:** Tells the dashboard which folder on your server holds the live robots' notebooks.
- **Should you change it?** **No** — leave it at `/opt/financebot`. That's where the live bot lives.

### 4. Checkbox: `CHECK LIVE SYSTEMD` (checked by default)
- **What it does:** Tells the dashboard to knock on the server's door and ask, *"Hey, are all 9 background robot programs awake and healthy right now?"*
- **Should you leave it checked?** **Yes!** Without it, the dashboard can't warn you if a background helper (including the 10-minute live news collector) stops or fails.

### 5. Checkbox: `SHOW RELOAD NOTE` (unchecked by default)
- **What it does:** Simply shows a tiny reminder sentence telling you that reloading your browser fetches fresh data. Purely cosmetic.

### 6. Panel: `SYSTEMD DAEMONS`
Think of your server as a kitchen with **9 staff members** working in the background. Each row shows one worker and a colored square next to their status:
- **Green `■ ACTIVE`** — An always-on worker who is awake and running right now.
- **Green `■ OK`** — A scheduled worker (who only wakes up on a timer) whose **last shift succeeded** with zero errors.
- **Red `■ FAILED`** — **Problem!** That worker crashed or reported a failure on their last shift.
- **Gray `■ UNKNOWN`** — Couldn't check that worker (usually only happens offline).

Here are all 9 workers:
| Worker name | Who they are (ELI5) | Healthy status |
|---|---|---|
| `financebot` | The main US stock-trading robot (runs every ~2.5 minutes). | `ACTIVE` |
| `financebot-venues-runner` | The side-arena robot that watches Hyperliquid, Polymarket, and Kalshi 24/7 and logs paper trades. | `ACTIVE` |
| `financebot-venues` | The scorekeeper who grades all the side-arena notebooks and checks if any notebook got corrupted. | `ACTIVE` |
| `financebot-intel.timer` | The kitchen alarm clock that rings every **10 minutes** to go fetch fresh live news and economic data. | `ACTIVE` |
| `financebot-intel.service` | **The live news collector's report card.** Pulls real-time GDELT world news, Alpaca Wall Street headlines, SEC filings, geopolitical risk, US economic numbers, and government press releases. | `OK` |
| `financebot-watchdog.timer` | The kitchen alarm clock that rings every 5 minutes to tell the safety inspector to do a checkup. | `ACTIVE` |
| `financebot-watchdog.service` | **The safety inspector's actual report card.** Checks if the main stock robot is awake, reading fresh prices, and talking to the broker. | `OK` |
| `financebot-curate.service` | The Sunday-night librarian who reads live news and picks which stocks (default 120 liquid US stocks) are allowed on the shelf for the week. | `OK` |
| `financebot-sentiment.service` | The weekday-morning mood reader who reads live news and scores how happy or gloomy each stock looks. | `OK` |

### 7. Panel: `QUICK DECODER`
A mini cheat sheet for the 6 weirdest abbreviations on the site:
- **PM** = **Polymarket & Kalshi** (the Yes/No bet shops).
- **HL** = **Hyperliquid** (the 24/7 crypto trading site).
- **TSMOM** = **Time-Series Momentum** (fancy words for *"ride a trend: if a coin has been climbing steadily, hop on; if it's falling, get off"*).
- **PEAD** = **Post-Earnings Announcement Drift** (when a company announces great profits, its stock often keeps drifting higher for several days afterward — this robot tries to catch that wave).
- **BSS** = **Brier Skill Score** (a grade for how good your guesses are compared to the crowd: **above 0** = you beat the crowd; **below 0** = the crowd beat you).
- **SGOV** = A super-boring, ultra-safe fund of short-term US government IOUs ("T-bills") that pays steady interest on leftover cash — like a high-yield savings jar.

---

## Part 2: The Top of the Page (Always Visible Above Every Tab)

No matter which of the 5 tabs you click, this top section stays right above them so you can see the overall health in 3 seconds.

### 1. The Masthead Banner (`FINANCEBOT V16`)
- **`FEED #01 // WAVE 7 MULTI-VENUE PAPER CONTROL ROOM`** & **`FINANCE.LICKJAI.DATE // READ-ONLY TELEMETRY`**: Just the retro-styled title banner.
- **The 5 little badge pills:**
  - **`PAPER-ONLY · $0 AT RISK`** (Yellow = safe!) — Confirms zero real money is connected. If this ever turns **Red (`ALERT · X ARMED`)**, stop and inspect Tab 05 immediately.
  - **`PROFILE: OFFENSIVE_MICRO`** — The safety rulebook being used (sets hard ceilings on how big any single order can be and how much the bot is allowed to lose in 24 hours before shutting itself down).
  - **`NEWS: HEALTHY · 4m ago`** (Green = live news flowing! Orange = **`STALE`** over 30 minutes old! Red = **`UNHEALTHY`**, **`EMPTY STORE`**, **`CORRUPT`**, or **`MISSING`**!) — Your 1-second check that real live news is being collected on schedule.
  - **`DIR: /opt/financebot`** — Which folder the numbers came from.
  - **`SNAP: Dec 07, 22:28 UTC`** — The exact time (in UTC / London winter time) when this snapshot was read.

### 2. The Operational Health Banner (Your #1 Traffic Light!)
Right under the masthead is a full-width strip that tells you in plain English if anything is broken:
- **Green strip: `OPERATIONAL HEALTH // ALL CHECKS PASSING` (`HEALTHY`)** — Everything is running smoothly! All 9 workers are healthy, live news is fresh (under 30 minutes old) with all required feeds delivering articles, stock prices are fresh, no emergency stops, and no recent venue errors.
- **Orange strip: `OPERATIONAL HEALTH ALERTS (N)` (`ATTENTION`)** — Something needs a look (for example, the live news feed is older than 30 minutes, the 10-minute news timer stopped, new buys are temporarily paused, stock prices went stale, the weekly stock-picker failed, or a side venue hit an error on its last loop). Each alert explains *what* happened in plain English.
- **Red strip: `OPERATIONAL HEALTH ALERTS (N)` (`ACTION NEEDED`)** — Urgent issue (the live news collector failed, the live news store is empty/unhealthy/unreadable, the main stock bot stopped, the 5-minute health inspector failed, or an emergency stop triggered).

### 3. The 3 Big Hero Cards (`01 / 03`, `02 / 03`, `03 / 03`)

#### Card `01 / 03` (Big Yellow Box): `REAL MONEY AT RISK?`
- **Big text:** `DISARMED`
- **Plain English:** None of the 5 robots can spend a penny of real money.
- **Bottom badge:** `DUAL-LATCH: LOCKED` — Imagine a bank vault that needs **two separate keys** turned at the same time to open. Neither key is turned, so real-money trading is physically locked shut.

#### Card `02 / 03` (Middle Grid Box): `STRATEGIES PROVEN?`
- **Label:** `GRADUATION DYNO GATE`
- **Big number:** `0/5` (`ALL IN PAPER SOAK`)
- **Plain English:** Out of your 5 practice robots, how many have passed their full "driving test" (enough practice days, enough trades, real profit after fees, zero safety mistakes) to be *eligible* for real money? Right now `0/5` — they are all still practicing ("paper soak").
- **Bottom pill:** `TAB 01 // DYNO` — Tells you to open Tab 01 to see each robot's test progress.

#### Card `03 / 03` (Right Dark Box): `LIVE DATA PULSE`
- **Big text:** e.g. `196 CYCLES // 388/500 HL`
  - **CYCLES:** How many times the side-arena robot has checked Hyperliquid, Polymarket, and Kalshi since it started.
  - **`388/500 HL`:** How many hourly crypto interest-rate readings it has collected so far out of the **500** needed (~21 days) before it can be graded.
- **Subtitle:** e.g. *"58 open paper PM bets · 50 blind-diary entries logged (odds_seen=False)."* — How many pretend Yes/No bets are open right now, and how many "blind guesses" are shown in the diary.
- **Bottom stamp (`ALPACA GUARDRAIL`):**
  - **Green `NORMAL`** — Main stock robot is allowed to both buy and sell normally.
  - **Orange `FREEZE_NEW_ENTRIES`** — Safety mode: new buys are paused (it can only sell/reduce what it already owns). Often happens temporarily if prices go stale or after a bumpy drop.
  - **Red `KILL_PROCESS`** — Emergency stop! Everything is halted until a human inspects and clears it.

### 4. The 6-Box Scoreboard Strip (KPI Tape Strip)
Six quick-glance boxes sitting side by side:

1. **`ALPACA PAPER EQUITY`**
   - **Big number:** e.g. `$99,403.19` — Total pretend money in your US stock practice account (started around `$100,000`).
   - **Subtitle:** e.g. `24h: +$244.95` — How much your practice stock account went up or down over the last 24 hours.
2. **`RISK STATE`**
   - **Big text:** `NORMAL` (green) or `FREEZE_NEW_ENTRIES` (orange).
   - **Subtitle:** `entries allowed` (buys + sells OK) or `exits only` (only selling allowed).
3. **`CYCLES // HL TICKS`**
   - **Big number:** e.g. `196 // 388/500` — Same counter as Card 03.
   - **Subtitle:** e.g. `77.6% of 21d sample` — How close the Hyperliquid funding test is to collecting 500 hourly data points.
4. **`OPEN PM POSITIONS`**
   - **Big number:** e.g. `58` — How many pretend Polymarket Yes/No bets are currently open waiting for their events to finish.
   - **Subtitle:** `paper event contracts` — Just reminds you these are simulated event tickets.
5. **`AI SPEND TODAY (C_INTEL)`**
   - **Big number:** e.g. `$0.0077 / $2.00` — How much real money your AI helpers spent reading news and picking stocks **today**, compared to your owner-configured daily spending cap (default $2.00/day).
   - **Subtitle:** e.g. `1.5% of cap · total $0.0077` — Percentage of today's cap used, plus total AI spend across all recorded days.
6. **`LIVE NEWS PIPELINE`**
   - **Big text:** e.g. `HEALTHY · 81 HL` (green), `STALE` (orange), or `UNHEALTHY` / `EMPTY STORE` / `MISSING` (red).
   - **Subtitle:** e.g. `4m ago · GDELT 12 · Alpaca 50` — How long ago the 10-minute news collector finished its last run and how many live articles came back from GDELT and Alpaca News. Open **Tab 05D** to inspect every feed and read the latest real headlines.

### 5. Collapsible Box: `DECODER // PLAIN-ENGLISH JARGON GLOSSARY`
Click this bar to open a built-in dictionary right inside the dashboard (3 columns: *Engines & Venues*, *Metrics & Math*, *Safety & Risk*). Click again to fold it away.

---

## Part 3: Tab `01 // GRADUATION DYNO` (The 5-Robot Driving Test)

> **What does "Dyno" mean?** Car mechanics put a new car on a test machine called a *dyno* (dynamometer) to test the engine safely indoors before letting it onto the highway. This tab is the **driving test** for your 5 trading strategies.

### Top Header (`01 // DYNO` — `5-ENGINE PAPER DRIVING TEST`)
- **`SOURCE: models/graduation_inputs.json → OK`** — Shows that the test scorecard file loaded cleanly.
- **Yellow `NOTE:` (when shown):** Explains that historical backtest files exist on Tab 04, even if they haven't been wired into the live driving-test file yet.

### The 3 Possible Verdict Stamps on Every Card
- **Blue `CONTINUE_PAPER`** — *"Still practicing."* Not enough time/trades yet, or hasn't passed all bars yet. Keep watching with pretend money.
- **Yellow `GRADUATE_LIVE`** — *"Passed the driving test!"* Every single bar is 100% met. Eligible for a human to review and potentially arm for real money.
- **Red `KILL_AND_REBUILD`** — *"Failed a safety or profit rule."* Stop this strategy and redesign it.

### The 5 Engine Cards (and Every Single Progress Bar Inside Them!)
Hover over any progress bar on the dashboard to see a quick tooltip. Here is what every single bar means:

#### Card `01 / 05`: **1A · PM Structural Arb** (`POLYMARKET + KALSHI`)
*What this robot tries to do:* **Find free math mistakes.** Suppose a "Yes" ticket costs `$0.45` and a "No" ticket on the same event costs `$0.50`. Buying both costs `$0.95`, and one of them is **guaranteed** to pay `$1.00` — locking in `$0.05` risk-free! (That's called "arbitrage" or "arb".)
- **Confirmed Arb Chances (target `≥ 20`):** How many real guaranteed-profit mismatches it has actually spotted on live order books.
- **Paper Days Observed (target `≥ 14d`):** Must watch for at least 14 days so we aren't fooled by one lucky afternoon.
- **Maker Fill Integrity (target `≥ 90%`):** When the robot pretends to leave a patient "wait for my price" order, did real people actually trade through that price later? Must be honest ≥ 90% of the time (no fake imaginary fills!).
- **Net Paper Profit (target `> $0.00`):** Must actually make pretend money **after** subtracting all fees and AI costs.
- **Broken Arb Legs (target `= 0`):** Buying YES without successfully buying NO leaves you exposed! Must stay strictly **0**.

#### Card `02 / 05`: **1B · PM Lag + Blind Kelly** (`POLYMARKET`)
*What this robot tries to do:* **Make honest predictions without peeking.** Before looking at what the crowd thinks the odds are, the robot writes down its own probability guess (`odds_seen=False`). Only *after* locking in its guess does it check the price — if the crowd is way off, it bets a carefully sized amount ("Kelly sizing" = bet small so one loss never wipes you out).
- **Settled PM Contracts (target `≥ 40`):** At least 40 bets must actually finish (resolve YES or NO) so we can grade them for real.
- **Brier Skill Score (BSS) (target `≥ 0.02`):** Accuracy score vs. the market crowd. `0.00` = tie; `> 0.02` = genuinely smarter than the crowd.
- **Net Paper Profit (target `> $0.00`):** Must make positive pretend profit after all fees and AI costs.

#### Card `03 / 05`: **2A · HL Spot+Perp Carry** (`HYPERLIQUID`)
*What this robot tries to do:* **Collect interest without caring if crypto goes up or down.** On Hyperliquid, it buys `$200` of a real coin (say `HYPE`) AND bets `$200` *against* the exact same coin using a perpetual contract. If `HYPE` rockets up or crashes down, one side gains what the other side loses — **zero price gamble!** Meanwhile, excited crypto traders pay a tiny hourly "funding fee" to the robot just for holding the opposite side.
- **Paper Days Observed (target `≥ 21d`):** Must run at least 3 weeks.
- **Hourly Funding Ticks (target `≥ 500`):** Needs 500 distinct hourly funding-rate readings (~21 days of data).
- **Net Annualized Yield (target `≥ 12%`):** If you stretch its net interest earnings (minus trading fees) across a full year, does it beat 12%/year? *(Note: On Day 1 this looks negative because you pay the entry fee up front on hour 1, and it takes a few days of hourly funding payments to earn that entry fee back!)*
- **Liquidations (target `= 0`):** A "liquidation" is getting forced out of a leveraged trade with a huge loss. Must stay strictly **0**.
- **Max Drawdown (target `≤ 8%`):** Biggest dip from peak to bottom. Must never drop more than 8%.

#### Card `04 / 05`: **2B · HL Carry-Aligned TSMOM** (`HYPERLIQUID`)
*What this robot tries to do:* **Surf big crypto waves — but skip overcrowded beaches.** Rides multi-week trends in BTC, ETH, SOL, and HYPE, only entering when funding rates show the trade isn't dangerously crowded.
- **Replay 95% CI Lower Bound (target `> $0.00`):** In a 1-year historical test, even the *pessimistic* end of the profit range must be above `$0` (proving it wasn't just luck).
- **Real-History Replay Done (target `YES`):** Confirms the real historical test finished cleanly.
- **Live Paper Round-Trips (target `≥ 25`):** At least 25 completed buy-then-sell practice trades in real time.
- **Net Expectancy / Trade (target `> $0.00`):** Average profit per finished trade after fees.
- **Max Drawdown (target `≤ 12%`):** Worst peak-to-trough drop must stay under 12%.

#### Card `05 / 05`: **3 · Alpaca Catalysts (PEAD)** (`ALPACA · US EQUITIES`)
*What this robot tries to do:* **Catch stock jumps after big news.** Watches official US government filings (earnings reports, executives buying their own company's stock) and trades the multi-day drift that follows.
- **Historical Replay Events (target `≥ 100`):** Must test at least 100 real past earnings/news events.
- **Replay 95% CI Lower Bound (target `> $0.00`):** Conservative end of backtest profit must be above `$0`.
- **Live Paper Round-Trips (target `≥ 15`):** At least 15 live buy-then-sell paper trades.
- **Paper Days Observed (target `≥ 21d`):** At least 3 weeks of live paper tracking.
- **Mean Slippage (bps) (target `≤ 25 bps`):** "Slippage" is the tiny gap between the price you saw when you clicked Buy and the price you actually got (`25 bps` = `0.25%`). Lower is better.
- **Net Paper Profit (target `> $0.00`):** Must make positive pretend profit after costs.

### Bottom of Tab 01
- **`01B // CHART` — `OVERALL GRADUATION READINESS BY ENGINE`:** A horizontal bar chart averaging how far along each of the 5 robots is from `0%` (just started) to `100%` (ready!).
- **Collapsible Box: `CANONICAL RECEIPT SHA-256 // AUDIT FINGERPRINT`:** A tamper-proof digital fingerprint (long string of letters/numbers). If even one number in the driving test changed, this fingerprint would change completely — proving nobody doctored the results.

---

## Part 4: Tab `02 // CAPITAL ROUTER` (The "What-If" Piggy-Bank Playground)

> **Remember:** Nothing you slide or click here touches any real or paper bot! This tab is a **pretend calculator** showing how your money *would* be split up across the 3 arenas if you put in `$1,000` to `$30,000`.

### Top Controls (Interactive Sliders & Checkbox)
1. **Slider: `SIMULATED BANKROLL — EQUITY (USD)` (`$1,000` to `$30,000`)**
   - Slide this to test different starting budgets! The robot uses 4 size tiers:
     - **Tier 1 (`$1k–$3k`):** Focuses on Polymarket + Hyperliquid (small bankrolls get eaten alive by US stock minimums).
     - **Tier 2 (`$3k–$10k`):** Adds Alpaca US stocks *if* Engine 3 has graduated.
     - **Tier 3 (`$10k–$25k`):** Balanced across all three arenas.
     - **Tier 4 (`$25k+`):** Full multi-arena split **plus** automatically parks leftover reserve cash in `SGOV` (US Treasury bills) to earn safe interest.
2. **Slider: `DUAL-HORIZON REGIME THROTTLE (0.70x–1.20x)`**
   - Think of this like a **weather dial**:
     - Slide **below `1.00x`** (stormy market) → the router pulls money out of risky trades and moves more into safe Reserve cash.
     - Slide **above `1.00x`** (sunny trending market) → leans a bit more into active strategies (while never breaking safety ceilings!).
3. **Checkbox: `ALPACA GRADUATED (LIVE)`**
   - Pretend that Engine 3 (US stocks) has passed Tab 01's driving test. Turn it ON above `$3,000` and watch the Alpaca slice appear in the donut chart!

### Collapsible Box: `STRESS-TEST // PER-SLEEVE 28D GROWTH (g_hat) & DRAWDOWN DEMOTION`
Open this to torture-test the money splitter! For each of the 5 strategies ("sleeves"), you get 2 sliders:
- **`g_hat` (`-0.20` to `+0.20`):** Pretend that strategy grew (`+20%`) or shrank (`-20%`) over the last 28 days. Watch the router gently tilt more money toward winners and away from losers — *without* ever putting all eggs in one basket.
- **`Drawdown` (`-0.35` to `0.00`):** Pretend a strategy lost money from its peak. **Try sliding any sleeve to `-0.30` (`-30%`) or lower!** Instantly, the router enforces **Shadow-Only Demotion** — slashing that strategy to **`0%` money** automatically so a broken strategy can't sink the ship!

### The 3 Status Boxes
- **`ACTIVE TIER`:** Which of the 4 bankroll tiers (`TIER 1`..`TIER 4`) your slider is in.
- **`SGOV IDLE-CASH BUFFER`:** `ACTIVE ($25k+)` or `INACTIVE (<$25k)` — whether leftover cash would earn Treasury-bill interest.
- **`SHADOW-ONLY DEMOTION`:** Lists any strategy you knocked down to `-30%` (normally `0 SLEEVES DEMOTED`).

### The 2 Charts
1. **Left Donut Chart — `BANKROLL SPLIT BY VENUE`:** Pie/donut showing what percentage of your simulated bankroll goes to **PM (red)**, **HL (blue)**, **Alpaca (yellow)**, and **Cash / SGOV Reserve (gray)**.
2. **Right Bar Chart — `VENUE CAP UTILIZATION (DASHED = CEILING)`:** Shows your actual allocation bars against the **red dashed hard ceilings**:
   - **Polymarket + Kalshi:** Never allowed above **60%**.
   - **Hyperliquid:** Never allowed above **45%**.
   - **Alpaca US Stocks:** Never allowed above **50%**.
   - Even if you crank every slider to the max, the bars can never break past those red dashed lines!

### Bottom Table (`02B // SPEC` — `EXACT SLEEVE-BY-SLEEVE BREAKDOWN`)
Shows the exact dollar and percentage split for all 6 buckets (`Polymarket`, `Kalshi`, `HL Carry 2A`, `HL TSMOM 2B`, `Alpaca Catalysts`, and `Cash / SGOV Reserve`) with columns:
- **`SLEEVE` / `KEY` / `VENUE`:** Name, internal code, and which market arena it belongs to.
- **`WEIGHT`:** Percentage of your total bankroll (with a mini progress bar).
- **`ALLOCATION`:** Exact dollar amount at your chosen simulated bankroll.
- **`PLAIN-ENGLISH ROLE`:** One-sentence reminder of what that bucket does.

---

## Part 5: Tab `03 // VENUES TELEMETRY` (Live Crypto & Prediction-Market Activity)

This tab shows what the 24/7 side-arena robot (`financebot-venues-runner`) is **actually doing right now** on Hyperliquid, Polymarket, and Kalshi.

### Section `03A // HYPERLIQUID` (Crypto Practice Arena)
- **`DB STATUS: OK`:** Confirms the Hyperliquid notebook (`hl_paper.db`) is healthy and readable.
- **Top-Left Table (3 Sleeves: `2A`, `2B`, `2C`):**
  - **`SLEEVE` / `STRATEGY`:** `2A` (market-neutral funding carry), `2B` (trend following), `2C` (experimental shadow-only — always `$0` capital).
  - **`CAPITAL`:** Pretend dollars assigned to that sleeve (`$500` each for `2A` and `2B`).
  - **`REALIZED PNL`:** Profit/loss from trades that have **already closed** (stays `$0.00` while a trade is still open!).
  - **`FEES` / `FUNDING`:** Closed-trade fees and funding recorded at the sleeve level.
  - **`TRIPS`:** Number of finished round-trip (open + close) trades.
  - **`UPDATED`:** Last time the robot updated that row.
- **Top-Right Card: `2A SAMPLE GATE` (`500 TICKS ≈ 21D`)**
  - Big percentage gauge showing how many of the 500 hourly crypto funding readings have been collected so far (e.g. `388 / 500` = `78%`).
- **Line Chart: `HYPERLIQUID PAPER EQUITY CURVE BY SLEEVE`**
  - Tracks each sleeve's pretend balance over time (`$500` starting line). Hover over any dot to see the exact date and balance.
- **Positions Table (Open/Closed Hyperliquid Trades):**
  - **`SLEEVE`:** Which strategy (`2A` or `2B`) opened it.
  - **`COIN`:** Which cryptocurrency (e.g., `HYPE`).
  - **`SIDE`:** `LONG` (betting price goes up / holding spot) or `SHORT` (betting price goes down).
  - **`STATUS`:** `OPEN` (still active) or `CLOSED` (finished).
  - **`NOTIONAL`:** Total dollar size of the position (e.g., `$200.00`).
  - **`ENTRY`:** Price of the coin when the position opened.
  - **`FUNDING`:** **Hourly interest collected so far** while open (e.g., `$0.0108` — grows every hour funding is positive!).
  - **`FEES`:** Simulated exchange fee paid to open the trade (e.g., `$0.1100`).
  - **`NET PNL`:** Final profit/loss once closed (`$0.00` while still open).
  - **`OPENED`:** Timestamp when the trade started.

### Section `03B // POLYMARKET & KALSHI` (Yes/No Bet Shops)
- **4-Box Strip:**
  1. **`MAKER FILL INTEGRITY` (`Target: >= 90%`):** When the robot tests a patient "limit order" (asking for a better price instead of paying immediately), what percentage of those orders *genuinely* would have filled in real life?
  2. **`CHECKED / TRADE-THROUGH`:** Raw count behind that percentage (total passive quotes checked vs. how many real market prices actually crossed through them).
  3. **`ARB VERIFIED (1A)`:** How many guaranteed-profit Yes+No or Polymarket-vs-Kalshi price mismatches were confirmed on live order books.
  4. **`PENDING MAKER ORDERS`:** How many passive pretend limit orders are currently sitting in line waiting to see if the market crosses their price.
- **Table: `OPEN PAPER POLYMARKET POSITIONS`**
  *Example:* Imagine the question *"Will X happen?"* has a `NO` ticket selling for `$0.39` (`39%` crowd odds). The robot spends `$20.00` to buy `51.3` tickets (`$20 / $0.39`). If the answer turns out to be `NO`, those `51.3` tickets pay `$51.30` (a `+$31.30` pretend profit!). If `YES`, they pay `$0`.
  - **`MARKET QUESTION`:** The exact real-world Yes/No question being bet on.
  - **`SIDE`:** Green **`YES`** or Red **`NO`** badge — which outcome the robot picked.
  - **`CONTRACTS`:** How many `$1`-payout tickets it bought.
  - **`NOTIONAL`:** How many pretend dollars it spent on that bet (typically ~$20).
  - **`ENTRY VWAP`:** Average price paid per ticket (e.g. `$0.3900` means 39 cents per `$1` payout).
  - **`MKT PROB`:** What the market crowd thought the chance was when the robot bought (e.g. `39.0%`).
  - **`OPENED`:** When the pretend bet was placed.
- **Table: `BLIND-BEFORE-ODDS DIARY (odds_seen=False AUDIT TRAIL)`**
  - **Why this exists:** Humans (and AIs!) love to cheat with hindsight (*"Oh yeah, I totally knew that would win!"*). To stop cheating, the robot MUST write down its guess **before** it is even allowed to look at the market price.
  - **`MARKET QUESTION`:** The question being judged.
  - **`BLIND PROB`:** The robot's honest probability guess (e.g. `50.0%`).
  - **`LOWER BND`:** The robot's conservative "worst-case" probability estimate (e.g. `40.0%`) used to stay extra cautious.
  - **`ODDS_SEEN`:**
    - **Yellow `FALSE · VERIFIED BLIND`** = Good! Proven it guessed *before* seeing prices.
    - **Red `TRUE · VIOLATION!`** = Bad! Cheating detected (never supposed to happen).
  - **`MODEL / RULE`:** Which brain or rule made the guess (e.g. `blind_prior_v1`).
  - **`DECIDED AT`:** Exact timestamp the guess was locked in.
- **Collapsible Box: `PENDING MAKER ORDERS`** (only appears when resting quotes exist) — Lets you peek at the individual passive quotes waiting in line.

### Section `03C // SCORING & ERRORS` (`SETTLED FORECAST SCORING & VENUE API HEALTH`)
4-box strip:
1. **`RESOLVED SCORES`:** How many Polymarket bets have officially finished and been graded (`0` until events reach their end date!).
2. **`SETTLED PAPER PNL`:** Total pretend profit/loss from those finished bets.
3. **`AVG BRIER SKILL (BSS)`:** Average forecast grade across finished bets (`> 0` beats the crowd).
4. **`VENUE API ERRORS (LAST / TOTAL)`:**
   - **Big text (`NOW HL:0 · PM:0 · K:0`):** Errors that happened on the **most recent check** (Green when all `0`! Orange if any venue just threw an error!).
   - **Subtitle (`lifetime HL:0 · PM:0 · K:224`):** Total errors ever recorded since the very beginning (includes old errors from before bugs were fixed — so if `NOW` is all `0`, everything is healthy right now!).

---

## Part 6: Tab `04 // ALPACA & REPLAYS` (US Stock Bot & Time-Machine Backtests)

This tab has two halves: **today's live paper US stock bot** on top, and **historical time-machine tests ("replays")** on the bottom.

### Section `04A // ALPACA EQUITIES` (Live US Stock Practice Account)
- **Subtitle:** Shows whether the 3 stock-bot files (`risk_state.json`, `portfolio_state.json`, `equity_curve.jsonl`) loaded `OK`.
- **5-Box Strip:**
  1. **`RISK STATE`:** `NORMAL` (green = buys & sells allowed) or `FREEZE_NEW_ENTRIES` (orange = exits only).
  2. **`STOCK PRICE FRESHNESS`:** How old the newest live stock prices are (e.g. `16s · FRESH` in green, or `10.5h · STALE` in red). Must stay under **15 minutes** during market hours to trade; overnight/weekends it stays green as long as the bot keeps checking in on schedule.
  3. **`HIGH-WATERMARK (HWM)`:** The highest peak balance your practice stock account has ever reached (e.g. `$99,462.33`). Used to measure how far down you are from your best day ("drawdown").
  4. **`24H BREAKER ANCHOR`:** What your account balance was 24 hours ago (your safety baseline).
  5. **`DAILY-LOSS BREAKER LATCH`:** `CLEAR` (green = safe) or `TRIPPED` (red = emergency shutoff!). If your account ever drops **-6%** in 24 hours, this safety breaker flips shut, saves a lock file to disk, cancels open orders, and stops the bot immediately.
- **Line Chart: `ALPACA PAPER ROLLING EQUITY CURVE (ZOOMED)`**
  - **Yellow line:** Your pretend stock account balance over the last 24 hours (zoomed in closely so you can see even small `$20` moves).
  - **Red dotted line:** Your **High-Watermark** (your best balance so far).
- **Table: Open US Stock Holdings**
  - Lists every real stock or ETF your bot currently holds (automatically hiding closed `$0` positions):
    - **`SYMBOL`:** Stock ticker (e.g., `META`, `UNH`, `XLC`, `XLF`, `SETH`).
    - **`QUANTITY`:** Number of shares held (can be fractional, like `1.7456` shares of Meta).
    - **`AVG PRICE`:** Average price the bot paid per share.
- **Collapsible Box: `RAW ARTIFACT // models/risk_state.json`** — For techies/debugging: lets you read the raw safety-machine file directly.

### Section `04B // REAL-HISTORY REPLAYS` (Time-Machine Tests)
Before trusting a strategy live, we run it through a **time machine** on 1 to 2 years of **real historical market data** (never fake/made-up data) to see how it *would* have done after realistic fees.

Two side-by-side cards:
- **Left (`REPLAY 01 / 02`): `ENGINE 2B · 1-YR HL TSMOM`** — 1 year of real Hyperliquid crypto trend-following.
- **Right (`REPLAY 02 / 02`): `ENGINE 3 · 2-YR ALPACA PEAD`** — 2 years of real US stock earnings-announcement filings + stock prices.

Inside each card:
- **Stamps:**
  - **`PROVENANCE: real_market_history`** (Green) — Confirms real historical prices were used, not fake synthetic numbers.
  - **`REAL_MARKET_VERIFIED: TRUE`** (Yellow) — Independently verified as real market history.
  - **Date pill** (e.g. `2024-12-07 -> 2026-12-06`) — The exact time window tested.
- **Confidence Interval Verdict Bar (`95% BOOTSTRAP CI ...`):**
  - Imagine testing a lemonade stand 1,000 times under slightly different random combinations of days. The **95% Confidence Interval** gives you the range from *unlucky* (`low`) to *lucky* (`high`).
  - **Green (`STRICTLY > $0`)** — Even in the unlucky case, it still made money! Statistically positive.
  - **Yellow (`CROSSES $0 — KEEP IN PAPER`)** — The range includes negative numbers, meaning we can't be sure yet it wasn't luck. Keep practicing with pretend money!
- **Stat Grid (4 mini boxes per card):**
  - **`TRADES` / `REPLAY EVENTS`:** How many historical trades or earnings events were tested.
  - **`NET EXPECTANCY / TRADE`:** Average dollar profit per trade after fees.
  - **`TRADING NET PNL`:** Pure stock-trading profit/loss (strictly excluding Treasury-bill interest).
  - **`SGOV CARRY (SEPARATED)`:** Interest earned on idle cash parked in `SGOV` — kept strictly separate so safe savings-account interest never disguises a bad trading strategy!
  - **`SHARPE (ANN.)`:** "Smoothness of profits" score (higher = steadier profits with less rollercoaster stress; `> 1.0` solid, `> 2.0` strong, `< 0` lost money).
  - **`MAX DRAWDOWN`:** Worst peak-to-bottom drop during the entire historical test.
  - **Footer line:** Shows overall net return % or average slippage in `bps` (`10 bps = 0.10%`).
- **Collapsible Boxes:**
  - **`HONESTY NOTES // WHAT REMAINS UNPROVEN`** — A brutally honest checklist of everything the backtest *cannot* prove (like real-world liquidity or future market changes).
  - **`REPRODUCIBILITY SHA-256 HASH`** — Tamper-proof digital fingerprint of that backtest run.

---

## Part 7: Tab `05 // SAFETY & LEDGERS` (The Locks, Notebooks & Engine Room)

This is your **audit room** — where you verify the locks are closed, every database file is healthy, all 9 server helpers are running, and every live news feed is actively delivering real headlines.

### 1. Big Safety Poster (Top of Tab 05)
- **Yellow Banner (`ALL 5 ENGINES DISARMED // $0 AT RISK`) + Green `DUAL-LATCH: LOCKED`:** Everything is locked safely in pretend-money mode.
- **Red Banner (`LIVE ARM DETECTED — INVESTIGATE NOW`):** Emergency warning — would only ever appear if real-money trading were unlocked.

### 2. Section `05A // DUAL-LATCH` — `LIVE-ARM SAFETY AUDIT`
Table checking all 5 engines (`1A`, `1B`, `2A`, `2B`, `3`):
- **`ENGINE` / `VENUE`:** Which strategy and which market.
- **`STATUS`:** Green **`DISARMED · SAFE`** (pretend money) or Red **`ARMED`** (real money!).
- **`DUAL-LATCH CHECK`:** Lists the two missing "launch keys" that keep real money safely blocked:
  1. *"Env flag off (...)"* — The server's master switch for real money is OFF.
  2. *"No signed arm file on disk"* — No owner-signed permission certificate exists on disk.
  - **Both** keys must exist simultaneously before a single real dollar can move.

### 3. Section `05B // LEDGERS` — `READ-ONLY TOURNAMENT SQLITE LEDGER HEALTH`
Every database ("notebook") on disk, opened strictly read-only (`?mode=ro`):
- **Green `OK`** — Notebook exists, is uncorrupted, and lists how many rows are inside each table.
- **Gray `MISSING`** — Notebook doesn't exist yet. **Important:** Some notebooks are *supposed* to be `MISSING`! For example:
  - `account_ledger_live` = **Expected `MISSING`** (because we aren't trading real money yet!).
  - `account_ledger` / `positions` = Old legacy filenames replaced by newer notebooks — **Expected `MISSING`**.
  - `system1_budget` = Only created once fast System-1 AI calls are turned on — **Expected `MISSING`** for now.
- **Red `CORRUPT`** — **Problem!** A database file is damaged and needs inspection.
- **Collapsible Box: `SCORECARD SHA-256 FINGERPRINT`** — Digital fingerprint of the entire ledger health report.

### 4. Section `05C // DAEMONS` — `BACKGROUND SERVICES & SCHEDULED JOBS (SYSTEMD)`
A full-width table showing the exact same 9 server workers from the left sidebar (`financebot`, `financebot-venues-runner`, `financebot-venues`, `financebot-intel.timer`, `financebot-intel.service`, `financebot-watchdog.timer`, `financebot-watchdog.service`, `financebot-curate.service`, `financebot-sentiment.service`) with big **`ACTIVE`** / **`OK`** (green) or **`FAILED`** (red) stamps and their plain-English job descriptions.

### 5. Section `05D // LIVE NEWS PIPELINE` — `REAL-TIME NEWS QUERY PIPELINE HEALTH`
This section lets you prove in 5 seconds that your AI helpers are reading **real live news** (never empty lists or stale files):
- **4-Box Summary Strip:**
  1. **`PIPELINE STATUS`:** Green **`HEALTHY`** ONLY when the last collector run passed all required feeds, happened less than **30 minutes ago**, and wrote real data into `news.jsonl` (not 0 bytes). Turns orange (**`STALE`**) if over 30 minutes old, or red (**`UNHEALTHY`** / **`EMPTY STORE`** / **`CORRUPT`** / **`MISSING`**) if anything broke.
  2. **`LAST COLLECTED`:** How many minutes ago the 10-minute news collector (`financebot-intel.service`) last finished, plus the exact UTC timestamp.
  3. **`STORED HEADLINES`:** Total deduplicated real headlines saved on disk (and how many were added on the last pass), plus the file sizes of `news.jsonl` and `live_headlines.jsonl`.
  4. **`AI & INTEL STORE`:** Shows `OK` and how many quality-filtered events are stored in `models/intel_store.db` (opened strictly read-only), how many spam/junk items were filtered out, and how many live Polymarket markets have been scored with real news by the AI (`PM AI cached`).
- **Red Error Box (only shown when something fails):** Lists the exact plain error messages from any news feed that failed on the last pass.
- **6-Source News Table (`NEWS / DATA SOURCE`, `STATUS`, `ITEMS LAST RUN`, `WHAT IT FETCHES`):**
  - **Real-Time GDELT (Context 2.0):** Live global macro, policy, and world events (required — red `FAILED · 0` if empty).
  - **Alpaca Live News:** Live Wall Street & crypto breaking headlines (required — red `FAILED · 0` if empty).
  - **SEC EDGAR 8-K Filings:** Official US company announcements (`OK` when filings arrive; gray `QUIET · 0` is normal overnight or on weekends).
  - **Geopolitical Risk Index (GPR):** Daily global conflict & tension index (required — red `FAILED · 0` if empty).
  - **US Economic Data (FRED):** Interest rates, inflation, and credit spreads.
  - **Gov Policy Feeds (Fed / BLS / SEC):** Official central-bank and government press releases (required — red `FAILED · 0` if empty).
- **Collapsible Box: `RECENT LIVE HEADLINES (LATEST 10)`:** Click to read the 10 newest real headlines on disk (timestamp, source, and headline text) so you can confirm live news with your own eyes.

### 6. Page Footer
`FINANCEBOT V16 // READ-ONLY COMMAND CENTER (ProtectSystem=strict · ?mode=ro) · ZERO WRITES · ZERO LIVE ORDERS · ZERO FABRICATED EVIDENCE`
Reminds you that Linux itself locks this dashboard app into a read-only sandbox so it physically cannot alter your trading files.

---

## Part 8: Your 60-Second Daily Check Routine (Cheat Sheet)

You don't need to study every chart every day! Here is all you need to glance at in **under 1 minute**:

1. **Look at the Operational Health Banner at the top:**
   - Green **`ALL CHECKS PASSING`**? You're 90% done — everything (including live news) is healthy!
   - Orange or Red? Read the plain-English bullet right inside the banner; it tells you exactly what went wrong.
2. **Check Card `01 / 03` (Yellow box):**
   - Still says **`DISARMED`** (`DUAL-LATCH: LOCKED`)? Good — zero real money at risk.
3. **Glance at the 6-Box Scoreboard Strip:**
   - `ALPACA PAPER EQUITY`: See your 24-hour gain/loss.
   - `RISK STATE`: Should say **`NORMAL`** (if `FREEZE_NEW_ENTRIES`, check Tab 04's `STOCK PRICE FRESHNESS`).
   - `AI SPEND TODAY`: Should be tiny (pennies out of your daily cap).
   - `LIVE NEWS PIPELINE`: Should say green **`HEALTHY`** and be under 15–30 minutes old (if orange or red, open **Tab 05D** to see which feed failed).
4. **Glance at the Left Sidebar (`SYSTEMD DAEMONS`):**
   - All 9 lights green (`ACTIVE` or `OK`)? Everything on the server is humming.
5. **Once a week, check Tab `01 // GRADUATION DYNO`:**
   - Watch the progress bars creep toward `100%` over the next 2–3 weeks as the robots gather real live practice evidence (`14–21 days`, `500 HL ticks`, settled Polymarket bets, and completed round trips). Until an engine proves itself there, **let it keep practicing safely with pretend money!**
