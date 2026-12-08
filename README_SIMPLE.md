# financeBot, Explained Like You're 5

This is the "no scary words" version of the README. If you want every detail,
go read `README.md`. For a step-by-step, ELI5 tour of every tab, button, chart,
and badge on the live V16 web dashboard, read `DASHBOARD_MANUAL.md`. If you want
to understand what this robot *does*, read this.

Every morning (before the stock store opens), a smart helper reads the news and
writes a mood card for every toy: "SPY feels 7/10 happy today." The robot reads
that card all day. If the helper oversleeps, the robot doesn't panic -- no
feeling written just means "play normally."

But a *grumpy* card (a score below 5 out of 10) used to make the robot do
something odd: instead of just skipping the candy, it would run off and buy an
**umbrella** -- a special fund that goes UP when the market goes DOWN. That
trick is now **switched off by default**. A grumpy mood card is a simple
"not today, thank you": no candy bought, no umbrella bought, no pretend profit
written down. The robot just skips.

Why did the umbrellas lose their job? Because an umbrella here is not free to
hold. These particular umbrellas **leak a little every single day** (they are
"daily-reset" funds: each morning they start over and quietly lose value), so
carrying one for a mood that might cheer up tomorrow costs real money for no
real protection. Measured honestly, after the store's fees, those automatic
umbrella trips lost about **8% per trip** in the careful re-run. That is the
wrong kind of rain protection.

Umbrellas are not deleted, though. They are **locked in a cupboard** and only
handed out when a *real storm is confirmed*: a grown-up must switch the cupboard
on (`FINANCEBOT_MACRO_HEDGE_OVERLAY_ENABLED=true`, off by default), the weather
station must actually say "storm" (a confirmed risk-off / credit-stress
reading), and the umbrella must still pass the cost checks below. Four keys,
one cupboard. Otherwise the robot stays indoors.

Two more tiny store rules the robot obeys:

- Some candies sell only in WHOLE pieces. If one piece costs more than the
  allowance, the robot skips that candy instead of begging.
- If the umbrella shop is closed, the robot WAITS for it to open. No leaving
  notes to buy an umbrella at yesterday's price.

And every Sunday night, a librarian robot picks which candies are even ALLOWED
on the shelves this week: it reads the government papers, the fresh newspapers,
and checks how many people buy each candy daily -- then hands the shop a fresh
list, and explains WHY it picked each one. Bad handwriting from the librarian?
Last week's list stays up. No empty shelves ever. And the shop notices the new
list within a minute -- no waiting for the shopkeeper to wake up.

And when the robot tosses a toy in the morning but the toy looks exciting
again after lunch, it does not sneak it back -- it politely asks the
librarian: "are you still sure?" Sometimes the librarian says "fine, take
it," sometimes "I said no." Either way, nobody sneaks.

And the toy box got smarter twice: it now has a shelf space for every candy
in the catalog, and when a toy has sat untouched for a whole week, the robot
does not just toss it -- it asks the wise librarian, who reads a month of
newspapers about that toy and says "keep, big things are coming" or "toss,
the story is over." The librarian's answer always wins.

---
And the newest hire: the GARDENER. Before, every new toy cost the same
$5,000 -- bouncy Bitcoin and sleepy Coca-Cola, same money. Now a gardener
measures every toy every day: "jumpy toys get smaller pieces, calm toys get
the full allowance, exciting toys get a bit more." The gardener also fixes
sizes when they drift: tops up the ones that got too small, trims the ones
that got too big -- but never throws a whole toy away (that's still the
other bosses' job), and never touches anything for an hour after touching
it (no fidgeting). Everything it does is written in a special notebook, so
one day we can check: did careful sizing beat dumb sizing?

---

## The one-sentence version

A little robot that uses a tiny bit of allowance money to buy small pieces of
companies (like Apple) and coins (like Bitcoin) and tries to sell them a little
bit later for a little bit more. When it is wrong the damage is *capped*, not
zero: each order is limited by the active profile's per-order cap and the
24-hour circuit breaker (about $5 per order and $10 per day in `research` and
`soak`; $100/$50 in `micro_live`, $1,000/$250 in `small_live`, up to
$5,000/$750 in `growth_live`). It can still lose money inside those caps, and
it has **not yet proven it makes money**.

---

## Meet the two brains

The robot has two brains that take turns. One is slow. One is fast.

```
        THE TURTLE  (strategist)                THE RABBIT  (executor)
   wakes up ONCE A DAY, drinks tea,          wakes up EVERY MINUTE,
   reads the newspaper, and decides:         watches the shop floor, and
                                             does the actual buying/selling.
     "We should own a bit of Apple
      today, but only THIS much,                 "Turtle said I may buy
      and never more than THAT."                  a little -- I'll wait for
                                                  a good moment and buy."
            |                                              |
            └────────── turtle gives rabbit RULES ─────────┘
                         (the rabbit may never break them)
```

- The **turtle** is careful. It looks at BIG, SLOW things: interest rates from
  the government, inflation numbers, how prices moved over months. It makes
  the plan.
- The **rabbit** is quick. It looks at SMALL, FAST things: is the price wiggling
  down right now? Is the shop crowded? It does the shopping, but only inside
  the turtle's plan.

Why two brains? Because mixing "what should we own?" with "when exactly do we
click buy?" in ONE brain makes both decisions worse. Separate jobs, separate
brains, fewer mistakes.

---

## Where the news comes from (the weather station)

Before deciding anything, the turtle checks a weather station for the economy:

| Weather station | What it says |
|---|---|
| **FRED** | "Interest rates went up." / "Prices grew 3% this year." |
| **BLS** | "Unemployment changed a little." |
| **SEC EDGAR** | "Apple filed its big report today." |
| **Alpaca** | Today's prices for everything |

And here is the robot's most honest rule: **the robot never cheats with time.**
If a number was only made public on Thursday, the robot pretends it didn't
exist on Wednesday -- even though TODAY it can look back and see it. This keeps
it from accidentally practicing with answers it couldn't have known. Every
piece of information carries two stamps: *when it happened* and *when the robot
could have first known it*. Only the second stamp matters.

---

## The rulebook (nobody is allowed to break it)

These rules are written where no brain -- not even a clever AI -- can erase them:

1. **Never spend more than the allowance box says on one buy.** The default
   box is $5; bigger boxes have bigger caps, and none of them is unlimited.
   Even if a model screams "TRUST ME".
2. **Unplug the robot when a day loses more than its box allows.** The default
   box allows $10. Not "think about it". Unplug it.
3. **Only three toys out of the box at once.**
4. **Knock before you enter** -- wait 1 second between every call to the store,
   so the store doesn't ban us for being annoying.
5. **Practice money first.** The robot starts by trading pretend money
   ("paper mode"). Real money stays locked until a human turns the key.
6. **The big allowance box is EARNED.** A larger box exists (`growth_live`:
   up to $3,000 per toy at a $25k piggy bank), but its door checks the
   **bank statement** first: 50+ real things the store actually sold us, more
   money than it started with after real fees, and only tiny bad prices. No
   receipts, no big allowance -- and a notebook page saying "I made $10,000"
   counts for nothing.

Plus two grown-up rules about real banks:

6. **Settled money only.** When you sell something at a real bank, the money
   takes a day to actually arrive (like waiting for a check to clear). The
   robot keeps a little notebook of "money that hasn't arrived yet" and never
   spends it twice.
7. **Slow down, rabbit.** On real cash accounts the rabbit takes small sips --
   each buy-increase is shrunk to a quarter size, and it must wait 15 minutes
   before buying the same thing again. But if the turtle says "SELL, get safe!"
   the rabbit runs as fast as it wants. Safety is never slowed down.

---

## The umbrella trick, now under lock and key (hedging)

An umbrella is a special fund that goes UP when the market goes DOWN. The old
robot handed one out whenever the mood card was merely grumpy -- which is how
it bought a leaky umbrella for a drizzle.

Here is what happens now:

1. **A grumpy card means skip, not hedge.** If the signal says BUY but the
   mood score is below 5, the robot places **no order at all** (and says so in
   its diary: `declined_weak_sentiment`).
2. **A missing card means normal play.** If the helper forgot to write a mood
   for a toy, the robot plays normally -- it does not punish the toy for the
   helper's nap.
3. **An umbrella needs four keys** before the cupboard opens:
   - the cupboard switch is on (`FINANCEBOT_MACRO_HEDGE_OVERLAY_ENABLED=true`,
     which defaults to **off**),
   - the weather station confirms a real storm (risk-off / credit stress),
   - the umbrella has historically moved *opposite* to what we wanted to own
     (strictly negative correlation -- if it dances the same way as the rain,
     buying it just doubles the soaking),
   - and the umbrella clears the same all-in cost hurdle as any other buy.
4. **Umbrellas we no longer need are sold automatically.** No forgotten
   umbrellas rotting in the closet -- and no umbrella ever bought on a hunch.

The fancy dual engine still does the math (a covariance matrix -- think: a
table of "who dances with whom") when the cupboard *is* open. The difference is
that the maths now has a veto, not an instruction to buy.

---

## The memory book (FIFO)

Every buy goes into a notebook: *"Bought 1 cookie for $1 on Monday."* Every
sell crosses out the OLDEST note first: *"Sold Monday's cookie for $1.10 ->
made $0.10."* That's called FIFO -- First In, First Out. The notebook lives on
disk, so even if the robot trips on the power cord, it remembers exactly what
it owns and what it paid.

Twice per lap the robot also asks the store "what do YOU think I own?" and
compares it to its notebook. If the answers disagree too much, the robot gets
worried, tells the risk guard, and stops making new buys until a human looks.

---

## The worry ladder (risk states)

The robot doesn't just have an ON switch and an OFF switch. It has moods:

```
    HAPPY ──► UNEASY ──► CAREFUL ──► ONLY-SELL ──► UNPLUGGED
   (normal)  (no new     (only       (sell down   (cancel all,
              buys)       shrink)      to zero)      go home)
```

It walks UP the ladder instantly when bad things happen (big losses, broken
data, the store not answering). It walks DOWN slowly -- one step at a time,
with a cool-down -- because markets that scare you once often scare you again
five minutes later.

---

## What the robot now refuses to do (Wave 1 safety upgrades)

Five new habits, all in the same direction: **stop rather than guess.**

1. **No homework, no shopping.** Before it may even look at the pretend-money
   store, the robot must show a properly graded study sheet: a trained model
   that was tested on days it had never seen, with every "did I peek at
   tomorrow's newspaper?" check passed. The study sheet is checked *before* the
   homework is filed away: zero practice tests, any failed cheating check, or
   nonsense scores means the robot never finishes the lesson at all -- and a
   sheet that only proves "it pointed the right way sometimes" (not "it
   actually made money after fees") is refused unless a grown-up knowingly
   signs a special permission slip. If the homework is missing or broken, the
   robot stays home and prints the exact command to run. It used to be allowed
   out with no homework at all, which looked identical to being clever.

2. **It must be able to see the shelves.** Even with homework, the robot checks
   that most of its toys have a **fresh** price tag -- not yesterday's, not last
   week's, and not "I remember the price from once". If too many tags are
   missing or old, it refuses to shop that day instead of wandering around with
   half a blindfold on. It also now insists on a few hours of *hourly* price
   bars, so it stops pricing today's shopping trip off yesterday's closing
   price.

3. **Unreadable worry-notes mean UNPLUG.** The robot keeps a note about how
   worried it is (`models/risk_state.json`). If that note is scribbled on, torn,
   or claims a mood that does not exist, the robot does **not** shrug and say
   "must be fine then". It goes straight to UNPLUGGED and leaves the damaged
   note on the table, untouched, so a grown-up can see exactly what happened. It
   never quietly re-writes the note while it is damaged.

4. **The big allowance needs receipts.** The old rule counted trades in a
   notebook where the robot wrote down the prices it *hoped* for. Now the big
   allowance (`growth_live`) reads the bank statement instead: the fills the
   store really gave us, replayed from the store's own records, minus the real
   fees. If the receipts do not add up ("the store says you own something I have
   no record of"), no big allowance.

5. **The red button leaves a note, and it gets harder to reset.** When the robot
   loses too much in one day, the big red UNPLUG button is pressed. Before the
   robot goes dark it now writes down exactly what happened (which loss, which
   limit) and locks itself out of the shop -- first for one day, then two, then
   four, up to a week. When the grown-up starts it again it does **not** get its
   big allowance back: it comes back with the smallest allowance in the house
   ("soak"). Only a grown-up can shorten the lockout, by leaving a signed note
   (`models/breaker_clear.json`: when, who, and why) -- and after three lockouts
   in a row the robot refuses to start at all until that note is written. Before
   this, a restart simply re-armed the big allowance and lost the same money
   again, five times in two minutes.

And the robot keeps a proper **24-hour scoreboard** now: "how much richer or
poorer am I than exactly one day ago?" If it cannot answer that -- no scoreboard
written yet, or a broken one -- it does not pretend the answer is "zero". It
stops making new buys until it can actually answer.

---

## What the robot stopped doing in Wave 2 ("stop the bleed")

Wave 2 is not a new toy; it is a repair job. Five habits were costing real money
for no proven edge, so they were retired or put behind a locked door.

1. **No more hourly crypto window-shopping on Alpaca.** The robot used to look at
   Bitcoin and Ether *every hour* and pay the store's crypto fee on every trip:
   roughly **30-50 cents per $100 traded** (30-50 bps) before it even asked
   whether the price had moved enough to matter. An hourly signal cannot earn
   that back. Hourly spot-crypto buying is now **off by default**
   (`FINANCEBOT_CRYPTO_SPOT_ENABLED=false`), and when switched on it prints a
   loud "research only" warning. Sells are still allowed, so an old crypto toy
   is never trapped. Crypto *prices* are still watched -- they are useful weather
   information -- just not traded hourly.
2. **Bond toys must check the interest-rate weather station first.**
   `TLT`, `IEF`, `LQD` and `HYG` (the "bond toys") now read the rate/credit
   weather station (`src/rate_guard.py`) before buying. If rates are climbing
   fast or credit is cracking, their buy instruction is set to zero and the
   diary says why (`rate_guard:<state>`). If the weather station itself is
   stale or missing, the bonds are **blocked** -- a frozen feed is not a sunny
   forecast. These were the toys that produced most of the historical losses.
3. **The rabbit uses price tags and reads every cost first.** Before buying, the
   rabbit (`src/edge.py`) now writes down the whole bill: the quoted spread,
   the commission, the slippage, the venue fee and a small safety cushion. It
   buys only if the expected gain is *bigger than the whole bill*. It also posts
   a **limit order** -- "I will pay at most this much" -- instead of a market
   order that takes whatever the shop feels like charging. If the quote is
   missing, crossed or stale, it does not guess; it skips and says why.
4. **Idle pocket money now earns a little interest.** Cash that is settled and
   not needed for the turtle's plan is parked in **`SGOV`** (a very short-term
   government T-bill fund), only during normal stock-market hours, only in whole
   shares, and only above a safe cash buffer. The robot never spends money that
   has not arrived yet. **The interest is booked on a separate line**
   (`carry_pnl`), because "I earned a little interest" is not the same as "my
   trading made money" -- only the trading number counts as skill.
5. **Every change must win a fair tournament.** A same-bar backtest (deciding on
   a bar and filling the order at that bar's own closing price) is now declared
   **invalid evidence** -- it secretly peeks at the answer. Instead,
   `research_ablation.py` runs the candidates side by side through the honest
   time machine (`src/replay.py`), where a decision on bar N can only execute at
   bar N+1's opening price, and every variant pays the *same* fee table. The
   variants are V0 (the old bleeding robot), V1 (bleed stopped), V2 (V1 plus the
   careful rabbit) and V3 (not available yet -- reported as unavailable, never
   invented). `ops/deploy_gate.py` then reads the tournament report and **refuses
   a deploy** if the evidence is thin, inconsistent or not clearly positive.

What Wave 2 does **not** prove: that the robot now makes money. The tournament
runs on a deterministic practice world, not live venue data; it needs at least
100 round trips per variant before it may even claim significance; V3 does not
exist yet; and the forward-paper window (6-8 weeks of real paper fills) is still
ahead. Wave 2 removes known bleed and builds the honest measuring stick.

---

## The name book (Wave 3: whose news is whose)

News stories are only useful if the robot knows **who** they are about. Tickers
alone are dangerous: `PSQ` is a fund that bets against the stock market, but
"PSQ Holdings" is a completely different company -- and `SH` or `DOG` are also
just ordinary words, so a story about actual dogs must never move the `DOG`
fund.

So Wave 3 gives the robot a **trusted-facts pipeline** (`src/intel/`), instead
of the old habit of searching the bare pattern `"<symbol> stock"` in Google
News:

- **Trusted official feeds, not raw search results.** The robot now learns
  from primary sources: SEC filings (`sec_8k` material-event notices and
  `sec_form4` insider purchase clusters, each stamped with the exact moment
  it became public), government economics numbers (`fred`: interest rates,
  real yields, credit spreads, inflation, the policy rate), geopolitics
  gauges (`gpr`, `gdelt`), and prediction-market odds (`polymarket`,
  `kalshi`). Every fact carries two timestamps -- when it happened and when
  it became knowable -- and nothing is ever used before it was knowable.
- **The name book** (`src/intel/ontology.py`, clean-slate compact
  deterministic module, D-029). Every fund and company has one canonical
  identity: full name, ticker, and (when a verified SEC record provides it)
  its SEC CIK number. The book **never makes up** those official numbers --
  if it does not have one backed by a real SEC document (kept on file with
  its web link and check date), it honestly leaves the field empty instead
  of guessing. One trust can list several funds (like `PSQ`, `SH`, `DOG`
  and `RWM`), and those funds share the trust's number on purpose -- the
  ticker plus the fund's series number is what tells them apart. The two
  proven numbers (`0001174610` for `PSQ`, `SH`, `DOG`, `RWM` and
  `0001847064` for `PSQH`) are fixed copies typed into
  `src/intel/ontology.py` from the SEC filing-index pages kept on file in
  `tests/intel/fixtures/sec_fund_metadata_evidence.json` -- the robot does
  not open that test file when it runs. Those official numbers only count
  when they arrive through the front door: the SEC documents already on
  file, or the official SEC ticker-number list handed over as a whole file
  at build time -- checked row by row (valid number, real issuer name, no
  duplicate names). External files are checked; code inside the robot is
  trusted. When a story mentions a name that belongs to a different
  company than the ticker you searched for, the robot **refuses** the story
  instead of pinning it on the wrong target. Ambiguous tickers (`SH`,
  `DOG`, `AI`, `MO`, `ALL`, `KEY`) are never guessed: the robot either
  gets a clear hint that says which fund class you mean, or it rejects the
  story with a short list of the 1-2 candidates it could mean (which a
  later decision step may choose between). A bare ticker inside a news
  sentence needs the fund's real name with it -- "PSQ Ventures" is refused,
  and "PSQ jumps..." / "DOG rallies..." are refused with candidates.
  Rejecting is always allowed; guessing is not. The book also records
  **why** each fund moves: government bonds react to interest rates, junk
  bonds to credit stress, gold to gold, and the inverse funds to whatever
  they are shorting. These links are plain data with a written reason next
  to each one, and changing one bumps the book's version number so every
  past decision can be reconstructed.
- **The four-gate bouncer** (`src/intel/filter.py`, version `4g-v1`) checks
  every story in order: (1) *whose story is this?* -- the name book must
  identify exactly one fund or company; (2) *where did it come from?* --
  official and top news sources pass, junk clickbait sites
  (`fool.com`, `seekingalpha.com`, noisy clickbait stock-tip websites) are banned
  outright, not merely doubted; (3) *have we already seen this?* -- the
  same story republished hours later with a new web address is
  recognised as a repeat and rejected (freshness fades over 7 days);
  (4) *how long does it matter?* -- the story is stamped intraday,
  days, weeks, months, or long-term, so the robot knows how long it may
  influence a decision. Each verdict keeps its score so past decisions can
  be re-explained.
- **The append-only notebook** (`src/intel/store.py`). Facts are written once
  and never erased or scribbled over -- corrections arrive as new, clearly
  numbered pages, so a revised number never secretly changes what the robot
  believed yesterday. The strategist then reads a clean summary
  (`intel:*` features) from that notebook at each decision moment, and only
  honest 'missing' markers ("we do not know, so treat this as missing")
  when nothing trustworthy exists.
- **Retired search habit.** The old `"<symbol> stock"` Google News
  searches no longer run in the live path (the switch
  `FINANCEBOT_LEGACY_NEWS_ENABLED` defaults to **off**). If trusted facts
  are missing, the robot says so instead of quietly falling back to raw
  search results.
- **Two kinds of practice tests.** Both kinds of checks run as part of the
  Real 5-Step Deploy Gate (`OPERATIONS.md` §1): fast offline practice tests
  first, then the real-internet read-only checks below, before anything goes
  live. First, fast offline practice tests prove
  the notebook rules without touching the network: a practice story set
  (`tests/intel/fixtures/`), a scorer (`src/intel/eval_rd08.py`) that
  replays tricky cases -- same fund name vs company name, the same number
  revised twice in one day, a filing stamped before it was public, a
  repeated wire story, clickbait traps, ambiguous tickers, a future-dated
  event -- and a plain-English report
  (`artifacts/research/RD-08-adversarial.md`) and study notes
  (`artifacts/research/RD-01-news-quality.md`, `PASS`). Second, real-internet
  read-only checks prove the live news pipeline really works: the robot
  fetches real live news, filings, and numbers over the internet and reads
  them, but with **zero trades placed** -- every real buy/sell endpoint
  stays 100% blocked in the tests. The twelve Wave 3
  jobs are reviewed one by one: the first eleven have passed independent
  checks; the last one (the practice-test proof above) is implemented and
  waiting for its own independent check -- the robot does not mark its
  own homework.

---

## The smart-helper allowance (Wave 4: fast helpers, deep helpers, and a piggy bank that never borrows)

The robot now has two kinds of helpers that read and write for it:

- **Fast helpers** help with everyday reading: sorting the trusted news
  facts into a short brief, and writing the daily mood cards. They are the
  quick helpers.
- **Deep helpers** help with the big, rare jobs: picking this week's shelf
  list (at most **2 times a day**), and the turtle's once-a-day re-check
  (at most **10 times a day**). One of the deep helpers works inside the
  house, so it costs **no extra piggy-bank money** to ask it — but it still
  counts toward those daily limits, and if it is not installed the robot
  uses the piggy-bank helpers instead and never spends extra.

All the piggy-bank helpers share **one piggy bank with a hard daily lid the
owner sets** (default **$2.00/day**). The owner can raise or lower it in the
settings file before the robot starts. The robot writes down every coin it plans to spend *before*
spending it, then settles the real bill afterwards. When the piggy bank is
empty, the robot does not borrow, does not open a new piggy bank, and does
not ask for more: **it switches to deterministic rules** — plain,
always-the-same counting rules written in code — and keeps trading safely
that way for the rest of the day. At midnight (UTC) the piggy bank is
emptied and refilled for a fresh owner-set day (default $2.00). If the piggy bank overflows or
refuses three times in one day, the helpers stop for the day and the robot
keeps using the plain rules until the fresh day arrives.

---

## The quick door bouncer (Wave 5: event-only second look with its own tiny coin jar)

On top of the plain math rules, Wave 5 adds an optional fast checker
("System 1") that acts like a careful bouncer at the door:

- **The bouncer can only say "no" or "I'm not sure" (`abstain`).** It can
  block a doubtful new buy or flag a broken thesis, and when it is unsure it
  steps aside so the normal math rules run unchanged. **Price, order type,
  exits, and position size stay in fixed math** — the bouncer can never
  invent a price, enlarge a bet, or block a safety exit.
- **Only wakes up for real events.** It never knocks on every stock in your
  active list every 2.5 minutes. On a quiet day with no new verified events
  or threshold crossings, it makes **zero calls**.
- **Separate fast-checker coin jar the owner sets (default `$0.25/day`).**
  It has its own tiny `$0.25/day` jar (`models/system1_budget_ledger.db`)
  completely separate from the Wave 4 `$2.00/day` helper piggy bank. If the
  jar runs dry or hits three refusals, it stops for the rest of the UTC day
  and the plain math rules keep going.
- **Size adjustment stays off (`1.0×`) until 200 real live decisions prove
  it helps.** Right now the bouncer is **off by default**
  (`FINANCEBOT_SYSTEM1_ENABLED=false`), size adjustment is locked at `1.0×`,
  and an instant kill switch (`FINANCEBOT_SYSTEM1_KILL_SWITCH=true` or
  `models/system1_kill`) turns it completely off on demand. Until a live
  shadow-mode run collects at least **200 real out-of-sample decisions** that
  pass every accuracy and calibration check, our research reports honestly
  say **`inconclusive`** and nothing changes the trade sizes.

---

## Two extra paper-only tracks and the final report card (Wave 6)

Wave 6 adds **two extra paper-only tracks**, both scored honestly against real
costs, plus a final four-way report card and go/no-go gate — still with
**zero real money**:

- **Track 1 — Prediction-market practice gym (Polymarket, paper only):**
  before the robot is even allowed to peek at the market's price, it must write
  down and lock its own blind probability guess in a tamper-evident diary. Only
  then can it read the order book, walk the real depth of the shelf (sorting
  the bids and asks properly so it never gets fooled), add fees and a safety
  cushion, and size carefully with fractional Kelly and strict caps. Every
  finished bet is graded honestly on accuracy (Brier score, log-loss, skill vs.
  the market) and pretend profit/loss. There is **no signing key and no way to
  place a real bet**.
- **Track 2 — Low-cost crypto practice track (Hyperliquid, paper only):**
  reads public market data strictly read-only (`POST /info` only; the order
  endpoint is structurally blocked and unreachable) and paper-tests two
  strategies with full fee, hourly funding, margin, and liquidation math:
  delta-neutral funding-rate arbitrage and patient maker-limit multi-day
  breakouts. Again, **zero real money and zero mainnet writes**.
- **Final four-way report card (`V0`..`V3`) & honest `STAY_SOAK` verdict:**
  all four robot versions run on the exact same calendar window, symbols, and
  shared fee table. Any piece that has not yet passed its gate (like Wave 5's
  System 1 bouncer) is honestly listed as excluded rather than pretended to be
  turned on. Finally, the read-only decision checker (`ops/final_decision.py`,
  no `--force` override!) checks the pre-registered forward-paper notebook and
  currently keeps the verdict honestly at **`STAY_SOAK`** (**`0 / 100`** real
  practice trades completed so far) until 100 real practice trades finish on
  the live paper account.

---

## Going offensive with small money — still in paper-practice first (Wave 7)

Wave 7 gets the robot ready to trade small real savings (`$1,000 – $5,000`) across
**four different markets** — **Polymarket, Kalshi, Hyperliquid, and Alpaca stocks** —
while keeping **every safety belt and paper-only lock bolted shut** until each
individual engine proves itself in practice:

- **Fixed ten real-world plumbing leaks:** the robot now reads paper/margin cash
  cleanly, counts *all* open orders instead of stopping at 50, lets emergency sells
  close the whole position without getting chopped down, stops panicking on closed
  weekend stock markets (freezing new buys instead of blind-dumping everything),
  scales risk math properly to yearly numbers, and adds a bounded `offensive_micro`
  budget with a 6-step loss ladder.
- **Four focused practice engines instead of scattered bets:**
  1. **Prediction-market speed engines (Polymarket + Kalshi):** hunts pure math
     mispricings and slow-to-update odds after official news, always checking fees,
     real order-book depth, and matching settlement rules before pretending to fill.
  2. **Crypto carry & trend engines (Hyperliquid):** pairs long spot with short
     perpetuals to earn funding fees, plus trend trades that refuse overcrowded bets
     and always pay full emergency exit costs on stop-losses.
  3. **Concentrated stock catalyst engine (Alpaca):** focuses on 4–8 high-conviction
     stocks with real insider buying clusters, post-earnings drift, or material SEC
     8-K filings — hard-banning bond and inverse ETFs and rejecting any model that
     lost money out-of-sample.
  4. **Smarter, budget-capped helpers (System 1 fast checker + live capital router):**
     upgrades the fast AI bouncer (System 1 fast checker) and free reasoning
     helpers inside owner-configured daily helper budgets (default **$2.00/day**
     for the main helpers plus **$0.25/day** for the fast checker, set by the
     owner in the settings file) and auto-demotes AI spend if it costs more than
     10% of gross profits. The live capital router steers the practice money
     toward winning engines within strict per-market caps.
- **Dynamic market-wide stock list + live market wiring:** the librarian now
  scans the whole US stock market for the shelf list (default 120 liquid
  stocks, $5M/day floor, wide sector spread) instead of a short fixed list,
  and the Polymarket/Kalshi/Hyperliquid practice engines are wired to real
  read-only live feeds (price history, order books, Kalshi candlesticks,
  Hyperliquid funding/candles) — still practice money only, `$0` real money
  behind the two-key lock.
- **Fair tournament & two-key real-money lock:** a read-only referee
  (`ops/offensive_tournament.py` + `ops/graduation_gate.py`, with zero `--force`
  cheat button!) grades each of the five engines separately (`GRADUATE_LIVE`,
  `CONTINUE_PAPER`, or `KILL_AND_REBUILD`). A capital router (`src/capital_router.py`)
  steers money toward winning engines within strict per-market caps and benches any
  engine that drops `-30%`. Even when an engine eventually graduates in Wave 7B, real
  money still requires **two separate keys** — an environment switch AND a signed
  owner receipt matching the graduation hash — and right now **zero live signing
  code exists** anywhere in the venue modules.

---

## The rulebook, the phonebook, and the checked name book

**The rulebook** ([`specs/ACCEPTANCE-PROTOCOL.md`](specs/ACCEPTANCE-PROTOCOL.md))
decides when work on the robot may be called "done", in a few plain rules:

- The only two verdicts are **works (`PASS`)** and **does not work (`FAIL`)**.
  "It is blocked" is still a `FAIL` with a note — there is no third grade.
- Before anyone starts a job, they must write down what it will do, what it
  must refuse (bad data, tampered evidence, wrong callers), and the **exact
  command** that proves each part. No proof plan, no job.
- The person who wrote the code never grades their own work. The checker runs
  the proof commands themselves and tries extra paths the builder never showed.
- Real-world documents (like SEC filings) support a claim only when the copy
  on file records where it came from, when it was fetched and its fingerprint.
  Even then the paperwork **supports** the evidence, subject to a check against
  the source — the metadata on its own never proves the facts. A web address
  or a label is not a document. Fixtures prove how the code behaves; they do
  not prove the world.
- A job gets at most three fix-and-recheck tries, plus **only** an explicit
  bounded exception granted by the owner — no more by default. The try counter
  is **not** reset by starting a new session or a new branch.

**The phonebook** ([`specs/ACCEPTANCE-COVERAGE.md`](specs/ACCEPTANCE-COVERAGE.md))
lists all 73 to-dos across the six waves (14 + 12 + 12 + 11 + 11 + 13). For
each one it says: where its rules live, what proof exists or is missing, and
what must be true before it may be picked up. Being listed in the phonebook is
not the same as being done.

**The name-book job is done and checked:** the name-book task above
(`W3-02`) is now **accepted (`PASS`)** -- the earlier four `FAIL` rounds
are preserved in the phonebook and in
`artifacts/research/W3-02-blocked-preservation.md`, and the clean-slate
rewrite (`4b1dc73`) passed its independent check before any later Wave 3
work built on it. The full Wave 3 pipeline above is now wired in; the
first eleven Wave 3 jobs have passed independent checks, and the last one
is implemented and waiting for its own check.

---

## Practice, then real

1. **Teacher first (`train.py`)** -- the robot studies old price charts and
   takes pop quizzes where the answers are always from *after* the questions.
2. **Practice mode (`run_bot.py`, paper)** -- trades pretend money against the
   real store. The dashboard reads the broker-activity ledger, not the old CSV,
   and says "unavailable" when the ledger has not been synced or reconciled.
   Likewise, the ledger -- not a CSV -- is the only thing that can approve a
   bigger allowance, and every notional order in the outbox is logged separately
   from real fills, so "I asked to buy" and "I actually bought" are never the
   same piece of paper.
3. **Real allowance** -- only after weeks of clean practice does a human turn
   the key, and even then it starts with the tiniest profile ($5 toys).

The small practice hurdle (`backtest.py`) is now **only a smoke test, never
evidence**: its fills are causal -- it hands its target schedule to the same
next-open replay engine (`replay_portfolio()`) and pays the declared fee
table -- but it still invents the mood scores and keeps its old single-symbol
sizing, so its numbers approve nothing. The honest time machine is the offline
research replay (`src/replay.py`, driven by the `research_replay.py` CLI); that
path waits for the next real opening price, charges fees and slippage, and
refuses to borrow. The tournament runner (`research_ablation.py`) drives it for
you and writes a report under `artifacts/ablation/` (a generated file, never
committed).

Two honesty fixes went into the homework:

- **Umbrellas must actually block rain.** Before hedging, the robot now insists
  the umbrella moves *opposite* to what it is protecting. If every umbrella on
  the shelf moves the same direction as the rain, the robot brings nothing
  instead of grabbing the least-wrong one (which would just double the soaking).
- **The pop quiz is taken in date order.** When the robot studies several
  symbols at once, it now splits the practice quiz by *calendar date* instead
  of by "line number in the big stack", so it can never study a question from
  Friday before answering a question from Monday.
- **A real report card.** Sharpe is now computed from the account's marked
  equity over time (so sitting idle counts against you), not just from the
  dollars won on the trades that happened to close.
- **No more looking at tomorrow's newspaper.** The homework robot used to decide
  to buy and then "buy" at a price it could only have known *after* deciding.
  Now it decides on Monday's bar and buys at Tuesday's opening price -- whatever
  it could actually have gotten. If a decision lands on the very last bar, it
  simply never trades, because there is no next day to buy.
- **Fees and slippage are on the receipt.** Every practice trade now pays a
  commission you choose and slips against you (you pay a little more to buy, you
  receive a little less to sell), so the score is what you'd actually keep.
- **Never borrows.** If the robot's wishes add up to more than the money in the
  account, its plans are shrunk down to fit. And when a symbol simply doesn't
  trade that day, it skips the trade instead of using an old price.

---

## How to drive it (grown-up instructions, tiny words)

```bash
python3 -m venv .venv && source .venv/bin/activate   # wake up the toolbox ("python" lives in here)
pip install -r requirements.txt          # give the robot its tools

export APCA_API_KEY_ID="..."             # keys go in env vars, NEVER in code
export APCA_API_SECRET_KEY="..."
export FINANCEBOT_PAPER="true"           # practice mode. always start here.

python train.py                          # study first
python run_bot.py                        # then trade paper

python build_feature_store.py            # (dual engine) gather the news archive
python train_dual.py                     # (dual engine) teach the turtle
python run_bot.py --engine dual          # both brains together

streamlit run dashboard.py               # watch the fish tank (read-only)
python -m pytest -q                      # check all the smoke alarms work
```

The VPS just runs `run_bot.py` under systemd (`deploy/financebot.service`) with
a memory cap so its robot-roommate can't squish it. Two things keep it honest
there:

- **It leaves a note before unplugging.** A restart after a bad day comes back
  tiny (see habit 5), never with the big allowance, and three bad days in a row
  need a grown-up's written note before it starts at all.
- **A doorbell for silence.** Being switched off must be *noticeable*: systemd's
  `OnFailure=` rings an alert unit, an independent watchdog (`ops/watchdog.py`,
  every five minutes) checks that the robot is still writing its "I'm here"
  line, and the diary (journald) is set to keep a month of entries so a bad day
  can still be explained later. The repo ships all of it; the host still has to
  install the units (`OPERATIONS.md` §3 has the exact commands and a safe
  silence drill: `watchdog.py --once --simulate-silence 31m` must exit `2`).
  Once it went unnoticed for nine days -- that must never happen again.

---

## Tiny glossary

| Big word | Small meaning |
|---|---|
| Equity / crypto | Piece-of-a-company / internet coins |
| Hedge | Umbrella for rainy market days (now cupboard-locked, needs four keys) |
| Daily-reset decay | The leak in the umbrella: it loses a little value every day |
| Net edge | Expected gain minus the whole bill (spread + fee + slippage + cushion) |
| Limit order | "I will pay at most this much" -- never "whatever the shop wants" |
| `SGOV` | A safe parking spot for idle pocket money (short-term T-bills) |
| Carry | Interest earned from parking cash -- booked separately, never counted as skill |
| Ablation tournament | Four candidate robots run through the same honest replay and fee table |
| Deploy gate | A read-only checker that refuses a deploy when the evidence is thin |
| FIFO | Notebook rule: oldest cookies sell first |
| Point-in-time | Never peeking at news before it existed |
| Sharpe ratio | Report card: reward earned per unit of worry |
| Circuit breaker | The big red UNPLUG button |
| Quarantine | The forced time-out after the red button: one day, two, four, then a week |
| Operator clear | The grown-up's signed note that ends a time-out early (`models/breaker_clear.json`) |
| Watchdog | A separate alarm clock that checks the robot is still awake and says so |
| Operational health banner | The red/orange/green strip at the top of the V16 dashboard that shows plain-English alerts whenever the live news pipeline, watchdog, weekly stock-picker, or live stock price feed has a problem |
| Paper trading | Full-speed practice with pretend money |
| Regime | The weather report: sunny, stormy, or "inflation!" |
| Reconciliation | "Robot, count your toys" vs "Store, count his toys" |
| Bank statement (ledger) | The store's own list of what it really sold us -- the only thing that can approve a bigger allowance |
| Order ACK | "The store heard my order". Not a purchase, and it never gets a profit number written next to it |
| Fresh price tag | A price young enough to shop with today, refreshed from the live store on every loop instead of relying on yesterday's close |
| Post-cutoff backtest | Testing our AI helpers ONLY on real prediction markets created *after* the AI was released, blindfolded from the crowd's odds, so it cannot cheat from memory (`ops/fetch_polymarket_pit_history.py`, `ops/run_pm_post_cutoff_backtest.py`) |
| Live news collector | A background helper running every 10 minutes (`financebot-intel.timer` → `ops/intel_collector.py`) that pulls real-time GDELT world news, live Wall Street headlines, SEC filings, geopolitical risk, and government economic feeds — and refuses to let the bot start or score moods if live news is empty (`tests/test_live_news_pipeline.py`) |

---

## How changes are tested before the robot is trusted

There is no recipe that makes the robot profitable on demand, and this README
will not pretend otherwise: **profitability is unproven.** Every candidate
change -- a new feature, model, threshold, cost assumption or market -- has to
earn trust the same way, and passing these checks is evidence, never a promise:

1. **Leak-free walk-forward validation.** The change is trained and scored on a
   rolling out-of-sample window with the label's whole horizon purged, so the
   score can never peek at the future (the single most common way a backtest
   lies).
2. **Next-bar causal replay after all costs.** `research_replay.py` decides on
   bar N and may only execute at bar N+1's opening price, paying commission and
   adverse slippage. A change that only looks good at the same bar's closing
   price is rejected -- the legacy same-bar fill path is retired and its numbers
   are labelled invalid.
3. **A fair, paired tournament.** `research_ablation.py` runs the candidate and
   the baseline over the same window, the same symbols and one shared fee table,
   then reports the paired difference with a seeded confidence interval. Under
   `MIN_TRADES_FOR_CLAIM` (100) round trips, the report must say
   `not_significant` -- sample size is not allowed to be argued away.
4. **A read-only deploy gate.** `ops/deploy_gate.py` must pass on the saved
   report before anything reaches `/opt/financebot`. It has no bypass flag; a
   blocked gate prints its reasons and exits non-zero.
5. **Forward paper evidence.** The change then runs in paper mode against the
   live venue and must keep its edge through real fills, spreads and latency --
   reconciled against the broker ledger (`models/account_ledger.db`), with
   arrival reference prices on the fills -- before any allowance grows.

Until all three are green, "it worked in the past" stays a hypothesis. That is
also why the robot is designed to be *boring*: small sizes, many alarms, slow
moods, honest notebooks. Boring is what lets it still be here next year while
the evidence accumulates -- never unscrewing the safety belt to go faster.
