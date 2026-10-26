# financeBot, Explained Like You're 5

This is the "no scary words" version of the README. If you want every detail,
go read `README.md`. If you want to understand what this robot *does*, read
this.

Every morning (before the stock store opens), a smart helper reads the news and
writes a mood card for every toy: "SPY feels 7/10 happy today." The robot reads
that card all day. If the helper oversleeps, the robot doesn't panic -- no
feeling written just means "play normally," but a genuinely bad feeling still
makes it buy umbrellas instead.

Two more tiny store rules the robot obeys:

- Some candies sell only in WHOLE pieces. If one piece costs more than the
  allowance, the robot skips that candy instead of begging.
- If the umbrella shop is closed, the robot WAITS for it to open. No leaving
  notes to buy an umbrella at yesterday's price.

And here's the clever bit about umbrellas: they're only rented, never hoarded!
If the mood card turns good again for your candy, the robot hands the umbrella
back and buys the candy instead. And if you own candy but the card suddenly
turns grumpy, it swaps back to the umbrella. One flip per day max -- no dizzy
back-and-forth because the weather can't make up its mind.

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

## The umbrella trick (hedging)

Sometimes the turtle wants to own Apple, but the daily news feels scary. A
fail-safe robot would just... do nothing. Ours does something smarter:

> If the signal says BUY but the news says "meh", don't sit flat -- buy an
> **umbrella** instead. An umbrella is a special fund that goes UP when the
> market goes DOWN.

Which umbrella? The one that historically moved most opposite to what we
wanted to own. And the fancy dual engine checks with math (a covariance
matrix -- think: a table of "who dances with whom") whether the umbrella
actually helps enough. If not: no umbrella, stay inside.

Umbrellas we don't need anymore are sold automatically. No forgotten umbrellas
rotting in the closet.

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

There is a small practice hurdle (`backtest.py`) that lets the robot take the
old pop quiz without downloading a fresh newspaper. It is a smoke test, not a
time machine: it still buys at the same bar's closing price and invents the
mood scores. The honest time machine is the offline research replay
(`src/replay.py`, driven by the `research_replay.py` CLI);
that path waits for the next real opening price, charges fees and slippage,
and refuses to borrow.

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
| Hedge | Umbrella for rainy market days |
| FIFO | Notebook rule: oldest cookies sell first |
| Point-in-time | Never peeking at news before it existed |
| Sharpe ratio | Report card: reward earned per unit of worry |
| Circuit breaker | The big red UNPLUG button |
| Quarantine | The forced time-out after the red button: one day, two, four, then a week |
| Operator clear | The grown-up's signed note that ends a time-out early (`models/breaker_clear.json`) |
| Watchdog | A separate alarm clock that checks the robot is still awake and says so |
| Paper trading | Full-speed practice with pretend money |
| Regime | The weather report: sunny, stormy, or "inflation!" |
| Reconciliation | "Robot, count your toys" vs "Store, count his toys" |
| Bank statement (ledger) | The store's own list of what it really sold us -- the only thing that can approve a bigger allowance |
| Order ACK | "The store heard my order". Not a purchase, and it never gets a profit number written next to it |
| Fresh price tag | A price young enough to shop with today, not yesterday's close |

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
   price is rejected.
3. **Forward paper evidence.** The change then runs in paper mode against the
   live venue and must keep its edge through real fills, spreads and latency --
   reconciled against the broker ledger (`models/account_ledger.db`), with
   arrival reference prices on the fills -- before any allowance grows.

Until all three are green, "it worked in the past" stays a hypothesis. That is
also why the robot is designed to be *boring*: small sizes, many alarms, slow
moods, honest notebooks. Boring is what lets it still be here next year while
the evidence accumulates -- never unscrewing the safety belt to go faster.
