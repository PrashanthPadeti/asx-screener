# Open findings from the source-to-target mapping

Findings surfaced while authoring the mapping documents, which are **not**
resolved and must not be treated as resolved because they are written down.

Each entry says what is established, what is not, and what would settle it.
A finding leaves this file when it is fixed or when it is deliberately
accepted with a reason — not when it stops being mentioned.

Nothing here has been changed in the pipeline. Authoring a mapping is a
read-only activity, and these are observations about code that is running in
production today.

---

## 1. Period metrics — window definitions, price watermark, adjustment basis

**Table:** `market.period_metrics` (23 columns)
**Writer:** `compute/engine/period_metrics_compute.py`
**Status:** OPEN — do not treat these metrics as production-ready

Three separate problems, all of which must be settled before any consumer
should rely on the values.

### 1a. Window names do not describe the windows

Every window is a count of **calendar days**, declared in `WINDOWS`:

| Column suffix | Calendar days | What the name suggests |
|---|---|---|
| `_1d`  | 3   | one day |
| `_1w`  | 7   | one week |
| `_1m`  | 35  | one month |
| `_3m`  | 100 | three months |
| `_6m`  | 185 | six months |
| `_1y`  | 365 | one year |
| `_52w` | 364 | 52 weeks |

`high_1d` is the highest high over roughly three calendar days, not today's
high. The 3-day choice is deliberate and commented ("catches Mon after a
weekend") — the **column name** is the problem, not the code.

`_1y` and `_52w` differ by a single calendar day, so they are near-duplicate
columns that will carry the same number except when that one day holds the
extremum, with nothing on the row saying which case applies.

**To settle:** decide, per window, whether the intended unit is calendar time
or trading sessions. If calendar, the names should say so. If sessions, the
implementation has to change — a calendar-day filter cannot express "the last
20 trading days" when sessions are missing.

### 1b. Windows anchor on the clock, not on the data

Each filter is `time >= CURRENT_DATE - <interval>` — measured from the day
the job runs, not from the newest price available.

When ingestion is behind, the short windows select no rows and the columns
are written `NULL`. That NULL is indistinguishable from "this instrument did
not trade", and the job still reports success because its population proof
counts **rows written**, not **columns populated**.

This is the same clock-versus-watermark shape as the incremental window
defect fixed in v11.2.77, in a different place.

**To settle:** anchor the windows on `MAX(time)` in `market.daily_prices`, or
refuse to compute when the watermark is behind, rather than emitting NULLs
that read as observations.

### 1c. Highs and lows are unadjusted

`high` and `low` come from `market.daily_prices` unchanged. A window spanning
a split mixes pre- and post-split prices, and the extremum is whichever side
is numerically larger. `market.splits` carries the ratio; nothing here
applies it.

This connects to the existing price-adjustment-basis work: returns already
run on unadjusted close.

**To settle:** as part of the adjustment-basis decision, not separately.

---

## 2. `market.short_interest` — no backend reader found

**Table:** `market.short_interest` (6 columns)
**Writers:** `scripts/asic/load_short_positions.py`,
`scripts/asic/transforms/transform_short.py`
**Status:** OPEN — **not** confirmed unused

### What is established

Every reference to `market.short_interest` in the **backend Python and SQL**
is a write or a comment. No module, route or SQL file selects from it.
Searched 9 November 2026.

Both surviving justifications for the table are stale:

- `transform_short.py` calls it *"the hypertable used by the existing
  short_pct join in build_screener_universe.py"*.
- `build_screener_universe.py` comments *"Prefer market.short_positions (has
  WoW change); fall back to short_interest."*

The lateral join beneath that second comment reads `market.short_positions`
and has **no fallback branch at all**.

### What is NOT established

- Whether anything outside the scanned Python/SQL reads it: database views,
  materialized views, grants, scheduled SQL, BI or notebook access, or a
  frontend path reaching it by another name.
- Whether it is retained deliberately for a reason not written down.

### Therefore

Do **not** present it as a user-facing feature — nothing serves it.
Do **not** remove it — the search covered backend code, not the database
catalog or the application surface.

**To settle:** check `pg_depend` / `information_schema.view_table_usage` for
database objects referencing it, and grep the frontend, before any decision
either way.

Contrast with the `market_snapshot.py` family, where all four tables have
verified consumers in `app/api/v1/routes/market.py`.

---

## 3. `market.capital_raises` — `DO NOTHING` means corrections never land

**Table:** `market.capital_raises`
**Writer:** `compute/engine/capital_raise_tracker.py`
**Status:** OPEN — write-correctness finding

The insert uses `ON CONFLICT ... DO NOTHING`. An existing row is left
untouched, so a corrected or re-parsed value for a key already present can
never replace what is stored. The first write wins permanently.

This matters more than usual here because the rows are parsed from
announcement **titles** by regular expression: a parser improvement cannot
repair history, only affect keys not yet seen.

**To settle:** decide whether first-write-wins is intended. If it is,
say so at the insert. If not, `DO UPDATE` on the fields that can legitimately
change, with the provenance of the correction recorded.

---

## 4. `market_cap` unit in the snapshot aggregates

**Tables:** `market.index_snapshots`, `market.sector_snapshots`,
`market.mover_snapshots`
**Writer:** `compute/engine/market_snapshot.py`
**Status:** CONFIRMED 9 Nov 2026. Display is correct; the labels and the
liquidity filter are not.

### Confirmed against production

```
 index_code | snapshot_date | stock_count | total_market_cap_bn
------------+---------------+-------------+---------------------
 ASX200     | 2026-11-08    |         189 |       3315282273.66
 ASX300     | 2026-11-08    |         277 |       3411784977.37
```

3,315,282,273.66 cannot be billions — that would be 3.3 billion billion. It
is **thousands of AUD**: x 1,000 = A$3.32 trillion, the right order for the
ASX200. So `screener.universe.market_cap` is raw AUD, `SUM(...)/1000.0`
yields thousands, and the `_bn` suffix is wrong by a factor of 1,000,000.

### What is NOT broken: the displayed figure

Both frontend formatters divide correctly for a thousands basis:

- `frontend/app/market/page.tsx` `fmtCap`: `v / 1e9` -> `$3.3T`
- `frontend/app/indices/[code]/IndexDetailContent.tsx` `fmtIndexTotalCap`:
  `v / 1e6` -> "billions", then `/1e3` -> `$3.32T`

Customers see an accurate number. **Do not "fix" the stored value without
changing both formatters in the same release** — correcting the column
alone would make every displayed total wrong by a million.

### What IS wrong

1. **The column name.** `total_market_cap_bn` holds thousands. Any new
   consumer that reads the API field at its name is out by 1e6.
2. **The frontend comment is also wrong, and differently.**
   `IndexDetailContent.tsx:67` says *"stored in millions of AUD despite the
   `_bn` suffix"*. It is thousands, not millions — and the comment is
   inconsistent with the formula directly beneath it, since millions to
   billions is a divide by 1,000, not 1,000,000. The arithmetic is right
   for the wrong stated reason, which is the most fragile state to leave it
   in: the next person to trust the comment over the code will break it.
3. **The liquidity filter is inert.** `liquid_filter` requires
   `market_cap > 20`. On a raw-AUD basis that is **twenty dollars**, not
   twenty million, so every mover panel (GAINER/LOSER/ACTIVE/BUYING/
   SELLING) has effectively no market-cap floor. This is the one finding
   with a behavioural consequence rather than a labelling one: micro-caps
   can occupy the top-gainer panels the filter exists to keep them out of.

   **CONFIRMED BY EFFECT, 9 Nov 2026.** Smallest constituent per panel on
   the latest snapshot:

   ```
   LOSER_3M / LOSER_1M        2,734,455    (A$2.7M)
   GAINER_1M / 1W / GAINER    5,060,275
   GAINER_3M                  6,342,829
   LOSER / LOSER_1W           8,877,334
   SELLING                   10,029,406
   BUYING                    12,201,436
   ACTIVE                    32,104,284
   ```

   Six of eleven panels contain a constituent below A$20M; the smallest is
   roughly seven times under the intended floor. If `market_cap > 20` were
   being read as twenty million, no `smallest` could fall below
   20,000,000. The filter is operating at twenty dollars.

   The same output independently confirms two properties this mapping
   derived from reading the code, which is worth recording because it
   means the document is describing the system that is running:
   - **11 snapshot types, none ending `_1D`** -- the 1D panels are
     declared in RETURN_PERIODS and never written.
   - `GAINER` matches `GAINER_1W` on both bounds (5,060,275 /
     4,464,807,936) and `LOSER` matches `LOSER_1W` (8,877,334 /
     637,415,808) -- the legacy aliases are exact duplicates.

### Also visible in that output, and not yet explained

`stock_count` is **189** for ASX200 and **277** for ASX300, against
nominal 200 and 300. The filter is `<flag> = TRUE AND status = 'active'`,
so the shortfall is either suspended/delisted constituents or stale index
membership. `compute/engine/asx_indices.py` writes those flags and is
listed as NOT INDEPENDENTLY OBSERVABLE in the output-freshness registry
because it writes no timestamp — so a stale membership set would produce
exactly this and nothing would report it.

**To settle:** compare the flag counts against the published index
constituent lists, and give `asx_indices` an observable output.

---

## 6. `market.yearly_metrics` — 64 of 188 columns are not written by its only writer

**Table:** `market.yearly_metrics` (188 columns)
**Writer:** `compute/engine/yearly_compute.py` (the only writer)
**Status:** CONFIRMED 9 Nov 2026 — it is BOTH findings at once

The INSERT statement names **124 columns**. The table has **188**. The 64
absent ones include `peg_ratio`, `pcf_ratio`, `p_fcf_ratio`, `ev_fcf`,
`ncavps`, `pe_5y_avg`, `tbvps`, `dps_grossed_up`, `fcf_per_share`,
`ocf_per_share`, `revenue_per_share`, `net_debt_per_share`, `roae`, `roaa`,
`croic`, `pretax_margin`, `tax_rate_effective`, `inventory_turnover`,
`inventory_days`, `payables_days`, `cash_conversion_cycle`,
`revenue_per_employee`, `quick_ratio`, `cash_ratio`, `debt_to_ebitda`,
`net_debt_to_equity`, `equity_multiplier`, `beneish_m_score`,
`ebit_growth_1y`, both `revenue_growth_median_*`, every `*_cagr_7y` and
`*_cagr_10y` for net income / EPS / EBITDA, all five `price_cagr_*`,
`avg_roe_7y/10y`, `avg_roce_7y/10y`, `avg_operating_margin_10y`,
`avg_net_margin_10y`, `avg_fcf_margin_3y/5y`, `avg_eps_growth_10y`,
`avg_ebit_5y/10y`, `beta_1y/3y/5y`, `volatility_3y`, `sharpe_3y`,
`sortino_1y`, `max_drawdown_3y`, `calmar_ratio`, `alpha_1y/3y`, and
`avg_current_ratio_3y`.

### Why this is not merely "unused columns"

The same file already names this hazard. For five retired price-return
columns it writes explicit NULLs, and says why:

> Written as NULL rather than simply dropped from the write. The columns
> still exist in market.yearly_metrics, and leaving them unwritten would
> freeze the last values this engine produced -- the exact mechanism that
> kept return_2y/4y/6y/8y/9y alive in screener.universe after their
> producer was removed.

The 64 columns above are omitted from the write entirely, which is the
mechanism that comment identifies as the defect.

### The two outcomes

```sql
SELECT count(*) AS rows,
       count(peg_ratio) AS peg, count(quick_ratio) AS quick,
       count(croic) AS croic, count(beta_1y) AS beta_1y,
       count(price_cagr_3y) AS price_cagr_3y,
       count(avg_roe_7y) AS avg_roe_7y,
       count(beneish_m_score) AS beneish,
       max(computed_at)::date AS last_write
FROM market.yearly_metrics;
```

### Measured

```
rows   33,864      max(computed_at)  2026-11-08
peg_ratio            0     dead
beta_1y              0     dead
price_cagr_3y    3,405     10.1% populated
beneish_m_score  3,772     11.1%
croic            4,384     12.9%
quick_ratio      6,261     18.5%
avg_roe_7y       6,424     19.0%
```

The 64 columns are **two different defects wearing one shape**.

#### 6a. Dead schema — `peg_ratio`, `beta_1y` (and others at zero)

Never populated by anything. A consumer reading them gets NULL on every
row of every year. This is at least honest, and it explains the
long-standing observation that `beta_1y` is barren: nothing writes it.

Fix: populate or drop. Low urgency, no wrong answers served.

#### 6b. Frozen values under a fresh timestamp — the real defect

##### MEASURED 13 Nov 2026 — served exposure, and the inversion re-checked

```
 screener.universe rows                     2,569
 serving a frozen price_to_fcf                580   (22.6%)

 market.yearly_metrics companies            1,879
 whose LATEST fiscal year carries a value     580   -- agrees

 rows 33,864   p_fcf_ratio present 7,656
 computed_at over the carriers    2026-11-08 .. 2026-11-08
```

**580 served rows, 22.6% of the universe**, each carrying a Price/FCF
produced by a code path that no longer exists.

The two independent counts agree exactly, which is what makes the chain
sound rather than assumed: 580 universe rows serve it, and 580 companies
have it on the latest fiscal year — the row the lateral takes. Had they
disagreed, the lateral would not be taking the row this analysis assumes
and neither number would mean anything.

`min(computed_at) = max(computed_at) = 2026-11-08` over the 7,656 carriers.
There is no population of untouched old rows to explain the values: every
one was rewritten by that run while the column it carries was not.

The inversion re-measured, rather than quoted from the 9 Nov census:

```
 avg_roe_7y    6,424  <  avg_roe_10y    6,429   INVERTED
 avg_roce_7y   6,404  <  avg_roce_10y   6,405   INVERTED
 avg_ebit_5y   6,502  <  avg_ebit_10y   6,504   INVERTED
```

All three still hold. A longer window is strictly harder to satisfy, so
`average_over` cannot produce this ordering; only the superseded `_avg`
helper can.

**The cost of the repair, stated plainly:** `price_to_fcf` coverage goes
from 580 rows to 0 until something computes it properly. That is the same
trade as finding 13's 519 ratios — an undatable number beside a current
timestamp is worse than an absent one — but it is a visible loss and
should be a decision, not a side effect.


`quick_ratio`, `croic`, `avg_roe_7y`, `beneish_m_score`, `price_cagr_3y`
and others hold values on 10-19% of rows, written by a code path that no
longer runs.

The upsert's `DO UPDATE SET` lists only the 124 INSERT columns, so these
survive every rewrite untouched. `max(computed_at)` is today, meaning rows
are being restamped as freshly computed while carrying columns no current
run produced. **A reader has no way to date those values** — the row's own
timestamp asserts they are current.

**Proven, not inferred.** Of the 6,261 rows carrying a `quick_ratio`:

```
with_quick   oldest       newest       stamped_today
     6,261   2026-11-08   2026-11-08           6,261
```

Every one was rewritten by today's run. `min(computed_at)` equals
`max(computed_at)` equals today, so there is no population of untouched old
rows to explain the values: the rows were restamped as freshly computed
while carrying a column that run did not produce.

This is precisely the mechanism `yearly_compute.py` describes when it
explains why it writes explicit NULLs for five retired return columns:
leaving a column unwritten freezes the last value the engine produced. The
protection was applied to five columns and not to these.

### Census complete — 9 Nov 2026, 33,864 rows

**27 columns never populated** (dead schema): `alpha_1y`, `alpha_3y`,
`avg_eps_growth_10y`, `beta_1y`, `beta_3y`, `beta_5y`, `calmar_ratio`,
`cash_conversion_cycle`, `dps_grossed_up`, `eps_cagr_7y`, `eps_cagr_10y`,
`ev_fcf`, `fcf_per_share`, `max_drawdown_3y`, `ncavps`,
`net_debt_per_share`, `ocf_per_share`, `payables_days`, `pcf_ratio`,
`pe_5y_avg`, `peg_ratio`, `pretax_margin`, `revenue_per_employee`,
`revenue_per_share`, `sortino_1y`, `tax_rate_effective`, `tbvps`.

**37 columns frozen**, 969 to 7,656 rows (2.9% – 22.6%). Largest:
`p_fcf_ratio` 7,656; `volatility_3y` 6,575; `equity_multiplier` 6,505;
`avg_ebit_10y` 6,504; `avg_roe_10y` 6,429; `cash_ratio` 6,327; `roaa`
6,292; `roae` 6,290; `quick_ratio` 6,261; `ebit_growth_1y` 6,017.

### The frozen values were computed by a method this codebase rejected

Three window-length pairs are **inverted**:

```
avg_roe_10y    6,429  >  avg_roe_7y    6,424
avg_roce_10y   6,405  >  avg_roce_7y   6,404
avg_ebit_10y   6,504  >  avg_ebit_5y   6,502
```

Under `average_over` — the exactly-*n*-named-fiscal-years contract the
written `avg_*` columns use — a longer window is strictly harder to
satisfy, so a 10-year count **can never exceed** a 7-year count. This
ordering is only producible by the superseded `_avg` helper, which took the
last *n* list entries and dropped Nones before averaging.

That helper's own docstring records what it was replaced for:

> a company reporting 2016, 2019, 2022 had its "3-year average" computed
> across seven years … `avg_roe_3y` could be a single year's ROE labelled
> as three

So these are not merely undated values. They are values produced by a
method the project identified as defective and replaced — still sitting on
rows restamped as freshly computed.

### Severity

The two populations need different handling:

- **Dead (27)** — a consumer reads NULL everywhere. No wrong answer is
  served. Populate or drop; low urgency.
- **Frozen (37)** — a consumer reads a number computed by rejected logic,
  on up to 22.6% of rows, with the row's own `computed_at` asserting it is
  current. This is the one to fix, and the fix is the one the file already
  applies to five retired return columns: write explicit NULLs.

Fix: write explicit NULLs for every retired column, exactly as the five
return columns already are — not a schema drop, because dropping loses the
record that the column was once produced and does nothing for the rows
already served.

**None of the 64 should be treated as current.** The partial population is
the trap: a column that is NULL everywhere is obviously absent, while one
populated on 18% of rows looks like a metric with coverage gaps.

---

## 7. `market.computed_metrics` — dynamic write leaves stale values; 103 dead columns

**Table:** `market.computed_metrics` (147 columns)
**Writer:** `compute/engine/daily_compute.py` (the only writer)
**Status:** 7a OPEN (correctness) · 7b CONFIRMED (dead schema)

### 7a. The dynamic write — OPEN, and the live one

`upsert_metrics` builds BOTH the INSERT column list and the
`ON CONFLICT DO UPDATE SET` clause from `metrics.keys()`:

```python
cols       = ["time", "asx_code"] + list(metrics.keys())
update_str = ", ".join(f"{c} = EXCLUDED.{c}" for c in metrics.keys())
```

A metric whose guard fails is not written as NULL — it is **absent from the
statement**. On a re-run against the same `(time, asx_code)` the column is
never touched and keeps whatever the previous run wrote.

The project already knows this class of bug. `dividends.py` carries the
docstring *"The five dividend fields, always all five, never partially
written"*, and `daily_compute.py` names the incident: an omitted field
*"is how OEL carried a 480% grossed-up yield against a zero dividend"*.

The repair reached six columns — the five dividend fields and
`dividend_payout_ratio`, which was given an explicit `else: None`.
**Twenty-nine conditional columns still carry the defect**, including
`market_cap`, `pe_ratio`, `pb_ratio`, `roe`, `roa`, `roce` and every
margin.

The trigger is ordinary, not exotic. `fetch_latest_price` takes the newest
price row, so **every run while price ingestion is behind lands on the same
`price_date` and upserts into the same row** — which is exactly the
30 Oct – 6 Nov window.

**To settle:** whether any row currently holds a value from an earlier run.
Harder to measure than the `yearly_metrics` case, because a stale value is
indistinguishable from a correct one by inspection — the evidence would be
a column inconsistent with the row's own inputs. The structural fix does
not need the measurement: emit every key on every run, as the dividend
module already does.

### 7b. 103 of 147 columns are dead — CONFIRMED

Census 9 November 2026: **all 103 unwritten columns are zero**. Nothing has
ever written them. Unlike `market.yearly_metrics`, this table carries no
frozen values — every unwritten column is honestly NULL.

Dead columns include `roic`, `earnings_yield`, `ev_sales`,
`asset_turnover`, `altman_z_score`, `beneish_m_score`, `quick_ratio`,
`working_capital`, `fcf`, `debt_to_assets`, `short_interest_pct`, all four
`roe_avg_*` and all four `roce_avg_*`, and every `*_growth_5y/7y/10y`.

So the table is 147 columns with 44 producers.

**Consumer note:** the covering index `idx_cm_screener` INCLUDEs
`altman_z_score` and `short_interest_pct`, both dead. The index carries
permanently-NULL columns, and any screen filtering on them matches nothing.
This connects to the standing "presets still unanswerable" item.

---

## 8. INCIDENT 9 Nov 2026 — a census query OOM-killed PostgreSQL

**Not a finding about the pipeline.** A defect in the inventory work itself,
recorded here because the artifacts that caused it were committed to this
directory.

### What happened

A generated census ran seventeen `count(column)` aggregates in one statement
against `market.daily_metrics`, a TimescaleDB hypertable of several million
rows, on a 4 GB host. The backend reached 3.5 GB resident and the kernel
killed it:

```
Out of memory: Killed process 3218641 (postgres)
total-vm:5287312kB  anon-rss:3532396kB
```

PostgreSQL was down until restarted. Recovery: `systemctl start postgresql`,
then `smoke_primary_features.py` — 13 ok, 0 failed, version 11.2.77.

### Why it was not caught

The same pattern had run safely twice, against `market.yearly_metrics`
(39,454 rows) and `market.computed_metrics`. It was reused without checking
the size of the third table.

And the obvious guard would not have helped: **`pg_class.reltuples` is −1 for
both `market.daily_metrics` and `market.computed_metrics`**, because a
hypertable's parent relation holds no rows. A row-count check is blind on
exactly the tables large enough to matter — the same blind-instrument shape
as findings 1b, 4c and 6.

### What changed

- The three generated `.sql` census files are **deleted**. A raw diagnostic
  file in a repository is a loaded gun for whoever runs it next.
- Replaced by `backend/scripts/stm/census_unwritten.py`, which sizes the
  relation **including its inheritance children**, refuses above a 2 GiB
  ceiling unless `--force` is passed, counts **one column per statement**,
  and sets a `statement_timeout`.
- `market.daily_metrics`' 17 unwritten columns are recorded as **population
  deliberately unmeasured**, with the reason. That statement is accurate and
  costs the mapping nothing.

### The rule, restated

An instrument must not consume the resources of the system it observes.
Read-only is not harmless. A measurement is optional; an outage is not.

This is the second occurrence — a read-only query also OOM-killed production
on 28 October 2026.

---

## 9. `market.halfyearly_metrics` — halves grouped by a CALENDAR year

**Tables:** `market.halfyearly_metrics` (28 cols), `market.quarterly_metrics`
**Writers:** `compute/engine/halfyearly_compute.py`,
`scripts/eodhd/load_fundamentals.py`
**Status:** MEASURED 9 Nov 2026 — smaller than predicted, and my prediction was wrong

### Established from the code

`load_fundamentals.py` derives both key fields from the balance date:

    def fy_quarter(d: date) -> tuple[int, int]:
        """(fiscal_year, quarter) using calendar quarters."""
        q = (d.month - 1) // 3 + 1
        return d.year, q

So `market.quarterly_metrics.fiscal_year` is the **calendar year of the
balance date** and `.quarter` is the **calendar quarter**. Neither is the
company's own fiscal period.

`_agg_halves` then groups by `fiscal_year` and branches on how many quarters
that group holds:

- 3 or more → Q1+Q2 = H1, Q3+Q4 = H2 (summed)
- 2 or fewer → **half assigned by row position**: the first row present
  becomes `half = 1` whatever its quarter number

### Predicted, and explicitly not yet asserted

For a June-year-end issuer reporting half-yearly, the half ending 31 Dec
falls in `(N, Q4)` and the half ending 30 Jun in `(N+1, Q2)` — different
groups, each alone, each labelled `half = 1`.

If the data looks like that, then `half = 2` is rare, `revenue_growth_hoh`
is NULL (its lookup is `(fy-1, half 2)`), and `revenue_growth_yoy` pairs
periods **six months apart** under a year-on-year name.

**None of that is claimed until measured.** An earlier draft of this finding
asserted "its second half is published as its first", which was wrong: in a
four-quarter year Q2 belongs to H1. The demonstrated defect is **assignment
by row position rather than from verified reporting periods** — the rest is
hypothesis.

### Measured — and the prediction above was WRONG

Three queries were run. Both halves of the hypothesis failed.

**Wrong 1: `half = 2` is not rare.**

```
half | rows   | companies | with_hoh | with_yoy
   1 | 32,263 |     1,797 |   21,480 |   21,064
   2 | 31,026 |     1,792 |   22,352 |   21,182
```

**Wrong 2: a June-year-end half-yearly reporter does NOT split across
groups.** Because `fiscal_year` is the *calendar* year of the balance date,
a Jun/Dec reporter has both halves in the same group. That is the `{2,4}`
pattern — 4,658 company-years, 1,544 companies — and the positional
assignment is **correct** for it (Q2→H1, Q4→H2).

The cadence query also contradicts the premise: this is genuine quarterly
reporting at calendar quarter-ends, with 1,603–1,768 companies at each of
March, June, September and December. `quarter` is derived correctly, since
calendar quarter-end months map cleanly onto calendar quarters.

### What IS wrong

```
company-years                     32,263
  take the positional branch       6,858   21.3%
  MISASSIGNED                      1,827    5.7%

  {4}    1,110 cy  1,024 companies   Q4 -> H1   (Q4 belongs to H2)
  {3,4}    636 cy    579 companies   Q3 -> H1   (Q3 belongs to H2)
  {1,2}     59 cy     54 companies   Q2 -> H2   (Q2 belongs to H1)
  {3}       22 cy     22 companies   Q3 -> H1
```

Correct by coincidence in the same branch: `{2,4}` 4,658, `{1,3}` 256,
`{2}` 68, `{1}` 37, `{2,3}` 7, `{1,4}` 5.

The dominant case is a **single December period labelled H1**: 1,110
company-years across 1,024 companies. A row holding Jul–Dec is published as
the first half of the year.

### Consequence, and why it is not a coverage problem

HoH is populated on 43,832 of 63,289 rows (69%), so values are being served
rather than withheld. For a misassigned row both lookups mis-pair:

- `revenue_growth_hoh` looks up `(fy-1, half 2)`
- `revenue_growth_yoy` looks up `(fy-1, half)`

A `{4}`-only year labelled `half = 1` therefore pairs its December figure
against the *prior year's* H2 for "half-on-half" — twelve months apart — and
against the prior year's H1 for "year-on-year" — eighteen months apart.
Neither interval matches its column name.

### Severity

5.7% of company-years, reaching the surfaces listed below. Not a reason to
withhold the whole column set; it IS a reason to fix the grouping before
anyone relies on HoH for screening.

**Still unmeasured:** how many companies' *latest* half row — the one the
universe's `ORDER BY period_end_date DESC LIMIT 1` actually serves — comes
from a misassigned company-year. That is the number that decides whether
the two starred screener filters need containment now or at the fix.

```sql
WITH latest AS (
  SELECT DISTINCT ON (asx_code) asx_code, fiscal_year, half, period_end_date
  FROM market.halfyearly_metrics
  ORDER BY asx_code, period_end_date DESC
), q AS (
  SELECT asx_code, fiscal_year, array_agg(quarter ORDER BY quarter) AS qtrs
  FROM market.quarterly_metrics
  WHERE fiscal_year IS NOT NULL AND quarter IS NOT NULL
  GROUP BY asx_code, fiscal_year
)
SELECT q.qtrs, count(*) AS companies
FROM latest l JOIN q USING (asx_code, fiscal_year)
GROUP BY q.qtrs ORDER BY companies DESC;
```

Small tables; safe.

### Latest-row exposure — MEASURED 11 Nov 2026

The 5.7% is a rate over company-YEARS of history. What reaches a customer is
the LATEST half row per company, and that is a different and much smaller
number:

```
 latest_matched | misassigned | in_universe | served_misassigned | served_with_a_value
           1797 |          19 |        1797 |                 19 |                  10
```

**Ten companies** serve an HoH value drawn from a misassigned company-year.
Not 5.7% of the customer base: ten rows.

The historical rate did not transfer because the misassigning patterns --
`{4}`, `{3,4}`, `{1,2}`, `{3}` -- are concentrated in older, sparser years.
A company reporting all four quarters today lands on `{1,2,3,4}` or `{2,4}`,
and the positional assignment is correct for those.

**What this measurement does NOT establish.** 1,797 of 2,567 universe rows
matched a quarter set for their latest half's fiscal year. The other 770
have no quarterly rows for that year, so their assignment is UNVERIFIED by
this method, not verified correct. The ten is a floor on exposure, not a
ceiling.

### Containment

Ten rows is small enough that withholding is cheap and large enough that
serving a mis-paired interval is not acceptable. The withholding rule must
be the general one, not a list of ten codes: derive the half from the
quarter number or the period end date, and withhold HoH wherever the derived
half disagrees with the stored one. A hardcoded list goes stale on the next
ingest; the rule does not.

### Acceptance criterion for any fix, restated

Derive the half from the **quarter number or the period end date**, never
from row position. A sparse quarterly reporter must stay classified as
quarterly: `{3,4}` is a year with no first half, not a year whose first
half is Q3.

### Customer exposure — traced, and it is broad

| Surface | Columns |
|---|---|
| Screener filters, sortable, starred | `revenue_growth_hoh`, `net_income_growth_hoh` |
| Company page half-yearly table | `period_label`, margins, HoH and YoY growth |
| Company detail payload | all three HoH columns |
| AI context string | Revenue HoH and Net Income HoH |

`screener.universe.revenue_growth_hoh` / `net_income_growth_hoh` /
`eps_growth_hoh` are fed by a lateral join taking the **latest**
`period_end_date` per company.

### The measurement that decides containment

1. **Cadence** — which months companies report, and the quarter assigned:

       SELECT EXTRACT(MONTH FROM period_end_date)::int AS end_month, quarter,
              count(*) AS rows, count(DISTINCT asx_code) AS companies
       FROM market.quarterly_metrics WHERE period_end_date IS NOT NULL
       GROUP BY 1,2 ORDER BY 1,2;

2. **Grouping** — how many company-years take the positional branch:

       WITH y AS (SELECT asx_code, fiscal_year, count(*) AS n_q,
                         array_agg(quarter ORDER BY quarter) AS qtrs
                  FROM market.quarterly_metrics
                  WHERE fiscal_year IS NOT NULL AND quarter IS NOT NULL
                  GROUP BY asx_code, fiscal_year)
       SELECT n_q, qtrs, count(*) AS company_years,
              count(DISTINCT asx_code) AS companies
       FROM y GROUP BY n_q, qtrs ORDER BY n_q, qtrs;

3. **Exposure** — does `half = 2` exist, and is HoH populated:

       SELECT half, count(*) AS rows, count(DISTINCT asx_code) AS companies,
              count(revenue_growth_hoh) AS with_hoh,
              count(revenue_growth_yoy) AS with_yoy
       FROM market.halfyearly_metrics GROUP BY half ORDER BY half;

Both tables are small — 111,632 and 63,289 rows — so these are safe, unlike
the scan that caused finding 8.

Query 3 is the containment answer. If `with_hoh` is near zero the two
starred screener filters match almost nothing: a coverage problem, not wrong
numbers served. If `with_hoh` is substantial while `half = 2` is rare, the
served values need withholding until the grouping is corrected and
recomputed.

### Acceptance criterion for any fix

A sparse quarterly reporter must stay classified as quarterly. Missing
quarters produce an **incomplete half**, not a change of reporting cadence.

Establish also whether the source figures are standalone-period or
cumulative year-to-date before summing them. `parse_quarterly_pnl` takes
EODHD's `Income_Statement.quarterly` entries as-is, and nothing in the code
settles that question — if they are cumulative, every half-year sum in
`market.halfyearly_metrics` double-counts.

---

## 10. Insufficient history written as FALSE

**Table:** `market.weekly_metrics`
**Writer:** `compute/engine/weekly_compute.py`
**Status:** OPEN — affected signals listed; consumer impact to confirm

Four boolean signals are built as `bool(g(series, False))`, and `g()` maps
NaN to None, so a signal that **cannot be computed** is written `FALSE`:

| Signal | Needs | False when |
|---|---|---|
| `golden_cross` | `sma_40w` and its prior | under 41 weekly bars |
| `death_cross` | `sma_40w` and its prior | under 41 weekly bars |
| `above_sma10w` | `sma_10w` | under 10 weekly bars |
| `above_sma40w` | `sma_40w` | under 40 weekly bars |

`market.daily_metrics` writes **NULL** in the identical situation,
deliberately, so that a short series is not reported as a bearish reading.
The two tables disagree about what an uncomputable signal means.

### FIXED 12 Nov 2026

The defect was deeper than the `False` default, and fixing only that would
have changed nothing. In pandas a comparison against NaN yields **False**,
not NaN, so `sma_10 > sma_40` had already collapsed unknown into false
before the default was ever consulted.

Each signal is now masked on its inputs being present, and converted with a
None-preserving helper rather than `bool()` — because `bool(None)` is False
and would restore the conflation one line later. All four columns are
nullable with no default, so the schema could always hold the answer.

Four mutants, four killed: the original `bool(g(..., False))` reinstated,
the mask removed, `bool()` reintroduced in the helper, and a mask made too
wide so that computable signals were withheld.

### Consumer question — ANSWERED: none of them reach the customer

`build_screener_universe.py` joins `market.weekly_metrics` as `wm`, and
**no column in the universe's SELECT reads from it**. The universe's own
`golden_cross`, `death_cross`, `above_sma50` and `above_sma200` all come
from `dm` — `market.daily_metrics`.

So no newly listed company was excluded from a bullish screen *by this
defect*. The false readings were real and were stored, but they stopped at
the Gold layer. That is luck rather than design: the weekly fallback that
would have carried them was removed for an unrelated reason (a 14-month
`rsi_14` being served as a 14-day one), and the join was left behind.

**Requirement, met:** unknown stays distinguishable from a measured false —
in `market.weekly_metrics`.

> #### CORRECTION, 13 Nov 2026
>
> The sentence above originally continued "…come from `dm` —
> `market.daily_metrics` — **which already writes NULL for an uncomputable
> signal**." That is **false**, and it was asserted without being checked.
>
> `technical_compute.py:570-578` writes the daily signals as plain pandas
> comparisons:
>
> ```python
> df["above_sma200"] = c > df["sma_200"]
> df["golden_cross"] = (df["sma_50"] > df["sma_200"]) & (...)
> df["new_52w_high"] = (h >= df["high_52w"]) & (h > h.shift(1))
> ```
>
> A comparison against NaN yields **False**, not NaN — the same trap this
> finding is about — and `_v()` converts `np.bool_(False)` to `False`
> rather than to None. So `market.daily_metrics` carries measured falses in
> exactly the situation `market.weekly_metrics` did, and unlike the weekly
> ones **these reach the customer**, because the universe reads four of
> them straight from `dm`.
>
> Recorded as finding 15. The claim was comforting, load-bearing, and
> wrong: it is what let this finding close as "none of them reach the
> customer" when a larger instance of the same defect sat one table over.

### The fix is forward-only, and that is acceptable here

`weekly_pipeline.py` step 6 computes weekly metrics **incrementally, last
week** (`0 21 * * 0`, Sunday 21:00 UTC). The conflict path does reassign all
four signals from `EXCLUDED`, so a recomputed week replaces a stored `false`
with `NULL` — but only the weeks a run recomputes.

Every company's early history therefore keeps its stored falses: roughly the
first 40 weekly rows per company for `golden_cross`, `death_cross` and
`above_sma40w`, the first 10 for `above_sma10w`. Deployed 12 Nov 2026; the
first corrected week is the run of Sunday 15 Nov 2026.

This is left as data hygiene rather than a repair because the exposure
answer above holds for the historical rows too: nothing under `app/`
references `weekly_metrics` at all, and the one statement that joins it
reads no column from it (finding 14). If any reader is ever wired to this
table, the backfill becomes a precondition, not an option.

## 11. `screener.universe` — ten columns that no statement writes

**Table:** `screener.universe` (376 columns)
**Writers:** nine, per the lineage graph — one INSERT, eight UPDATE-in-place
**Status:** MEASURED 10 Nov 2026 — nine are empty as stated, and the tenth is WORSE
**Guard:** `backend/tests/test_universe_column_has_a_writer.py` (9 tests)

### How the question was asked

Three writer populations were extracted independently and reconciled against
the table's own column list, taken from a dated snapshot:

| Population | Count | How |
|---|---|---|
| builder `INSERT` column list | 341 | position-paired with its `SELECT` |
| builder `ON CONFLICT DO UPDATE SET` | 342 | all 341 plus the two it revokes |
| `UPDATE screener.universe` in engine modules | 25 update-only | AST literals, 6 modules |
| canonical writer's governed registry | 80 | `persisted_governed()` at runtime |

The union covers 366. Ten columns are claimed by nothing:

```
adl                        analyst_upside           dps_fy0
dps_fy1                    franking_credit_per_share listing_date
pay_date                   price_to_52w_high         shares_float
short_name
```

### Why none of them looked wrong

Every one has a written sibling immediately beside it:

| Unwritten | Written, in the same statement |
|---|---|
| `price_to_52w_high` | `price_to_52w_low` — `CASE WHEN dp52.low_52w > 0 THEN ...` |
| `analyst_upside` | `analyst_upside_pct` — computed from `ar.target_price` |
| `dps_fy0`, `dps_fy1` | `eps_fy0`, `eps_fy1` — `COALESCE(pnl0.eps, ym.eps)`, `pnl1.eps` |
| `franking_credit_per_share` | `franking_pct`, `grossed_up_yield` |
| `shares_float` | `shares_outstanding` — `ss.shares_outstanding` |
| `pay_date` | `ex_div_date` — `div_latest.ex_date` |
| `adl` | `obv`, `cmf_20` — both `dm.*` |
| `short_name` | `company_name` — `c.company_name` |

A reader checking "are dividends mapped?" sees `dps_ttm`, `franking_pct`,
`grossed_up_yield` and `ex_div_date` all present and concludes yes.

### Exposure

`price_to_52w_high` is live on three surfaces:

- a registered filter field — `screener.py:457`, label "Price / 52W High",
  category "Market Data", `"col": "u.price_to_52w_high"`
- a sort column — `screener.py:705`
- a response field — `schemas/screener.py:183`

A filter over an all-NULL column returns zero rows and reports no error. A
sort by one orders every row by NULL, which after v11.2.76 means membership
is preserved and the ordering is arbitrary — the correct behaviour for a
sort, and still not a ranking.

The other nine are not registered filter fields. `franking_credit_per_share`
and `dps_fy1` appear nowhere under `app/` or `frontend/src/`; the rest are
referenced, but whether those references read THIS column or a same-named
column on another table is not established and must not be assumed.

### Why the suite could not see it

`test_universe_insert_alignment.py` asserts the INSERT column list and the
SELECT expression list have equal arity. That is the right guard for a
positional shift and it is structurally blind to this defect: a column
present in the table and absent from every statement changes neither count.

The new guard asserts each of the four populations **before** the property,
because an extraction that silently returns nothing reports full coverage.
Four mutants were run and all four were killed; the one that matters is the
parse breaking, which fails `test_the_updater_population_did_not_collapse`
and names the seven modules rather than passing.

`KNOWN_UNWRITTEN` holds the ten and may only shrink. A column added to it
needs its own finding, because adding one is shipping a column the product
cannot populate.

### Measured, 2,566 rows

```
rows  short_name listing_date fcps pay_date dps_fy0 dps_fy1
2566           0            0    0        0       0       0

      analyst_upside shares_float price_to_52w_high  adl
                   0            0              2290    0
```

Nine of the ten are empty for every company, as stated.

### `price_to_52w_high` — the claim above was WRONG, and the truth is worse

It is populated on 2,290 of 2,566 rows. No writer was missed: there is none.
`monthly_compute.py` writes a same-named column on `market.monthly_metrics`,
which is a different column.

Migration `052_screener_universe_tier3_inline_calcs.sql` adds six columns and
backfills none of them. The other five — `price_to_52w_low`, `fcf_per_share`,
`ocf_per_share`, `revenue_per_share`, `working_capital` — are all in the
builder's INSERT. `price_to_52w_high` is the one that was left out when the
batch was wired up.

The consequence follows from the builder's own comment:

> The upsert can only add or update — it never removes.

The statement is `INSERT ... ON CONFLICT DO UPDATE`, and this column is in
neither the insert list nor the SET list. An existing row's value is
therefore **never touched by any run**. It is frozen at whatever wrote it,
whenever that was, for as long as the row survives — and the only DELETE in
the job removes excluded security types, not ordinary companies.

2,290 frozen and 276 NULL is the shape that predicts: a population carried
from an older build, plus the companies listed since, which take the NULL an
omitted column gets on first insert.

So this is not a dead column. It is a **stale value served as current**
through a registered filter, a sort column and a response field — which is
strictly worse than empty, because empty is visible and stale is not.

A filter over it does return rows. They are ranked and selected on a ratio
computed against a 52-week high from an unknown earlier date, beside a
`price` and a `high_52w` in the same row that were refreshed today.

### FIXED 10 Nov 2026

Three lines in `build_screener_universe.py`: the column at position 247 of
the INSERT list, directly after `price_to_52w_low`; the SELECT expression at
the same position, since the two lists bind by position and nothing else;
and the conflict assignment.

```sql
CASE WHEN dp52.high_52w > 0
     THEN ROUND((dp.close / dp52.high_52w)::numeric, 4) END AS price_to_52w_high
...
price_to_52w_high       = EXCLUDED.price_to_52w_high,
```

The `CASE` yields NULL when the high is absent, and the assignment takes
`EXCLUDED` plainly, so a row whose high disappears has its stale ratio
REPLACED by NULL rather than keeping it. A `COALESCE` with the stored value
would have preserved the stale number whenever the new one could not be
computed — the same defect in a form that looks like care.

The guard is `test_universe_upsert_refreshes_every_column`, and it is
deliberately not about this column: it asserts over all 342 that every
inserted column is reassigned on conflict, that the only unlisted
assignments are the two the builder deliberately revokes, that every
assignment takes `EXCLUDED` plainly, that no column is assigned twice, and
that every ratio guards its denominator. Seven mutants, seven killed.

**Not yet proven in production.** A green test shows the statement changed;
it does not show a value changed. `RELEASE_EVIDENCE_price_to_52w_high.md`
carries the four acceptance steps, including the one that matters most: the
builder upserts `companies_current` minus excluded types, so a universe row
outside that population is touched by no run and keeps its frozen value.
That count must be zero or explained before this finding closes.

The other nine columns are unchanged and still unwritten.

### Why the guard still reported it correctly

`test_universe_column_has_a_writer` asserts that a statement writes each
column. It does not assert that the column is NULL, and it should not: those
are different properties and only the first is checkable from the code. The
measurement is what distinguishes "empty" from "frozen", and the finding was
written before the measurement came back.

This is the same lesson as the yearly_metrics census — 37 columns there were
not dead but frozen, restamped `computed_at` by a writer that no longer
produced them. A column with no writer and a non-zero count is a staleness
finding, not a coverage one.

### Pending

How far the frozen ratio has drifted from the row it sits in. `price` and
`high_52w` are refreshed every run, so recomputing the ratio from the same
row and differencing it measures the staleness directly:

```sql
SELECT count(*) AS have_stored,
       count(*) FILTER (
         WHERE abs(price_to_52w_high - (price / NULLIF(high_52w, 0))) > 0.01
       ) AS differs_gt_1pct,
       max(abs(price_to_52w_high - (price / NULLIF(high_52w, 0)))) AS max_diff
  FROM screener.universe
 WHERE price_to_52w_high IS NOT NULL
   AND price IS NOT NULL AND high_52w > 0;
```

2,566 rows, ordinary table, one statement: safe.

Containment is not a question of whether to fix it but of which fix. Wiring
the column into the INSERT and the SET list corrects every row on the next
run and is four lines. Until then the stored value should not be served:
a frozen ratio presented beside a current price is a wrong answer, where a
NULL would have been an honest one.

## 12. Market-cap tier flags report unknown as six measured falses

**Table:** `screener.universe`
**Writer:** `scripts/eodhd/v2/build_screener_universe.py` (INSERT)
**Status:** MEASURED 10 Nov 2026 — 641 of 2,566 rows (25.0%)

### The mechanism

The six tier flags and the tier label are computed from the same input and
disagree about what an absent input means:

```sql
COALESCE(vs.market_cap >= 50000000000, FALSE)  AS is_mega
COALESCE(vs.market_cap >= 10000000000
     AND vs.market_cap <  50000000000, FALSE)  AS is_large
...
CASE WHEN vs.market_cap >= 50000000000 THEN 'mega'
     ...
     WHEN vs.market_cap > 0            THEN 'nano'
     ELSE NULL END                             AS market_cap_tier
```

`market_cap_tier` returns NULL for an unknown cap, which is honest. The six
flags wrap the comparison in `COALESCE(..., FALSE)`, so a NULL market cap is
written as a measured `false` on all six.

The schema removes the alternative: all six are `NOT NULL DEFAULT false`, so
an honest unknown is not storable in them even if the expression wanted to
write one.

### Measured

```
rows  cap_null  cap_not_positive  tier_null  no_tier_flag
2566       639                 2        641           641
```

641 companies — 25.0% of the universe — carry six falses and a NULL tier.
The two counts agree exactly, which confirms the flags and the label are
computed from the same input and differ only in how they report its absence.

### Consequence, and why it is narrower than finding 10

Three consumers read these flags, and all three test `= TRUE`:

- `app/api/v1/routes/market.py:109-118` — cap-tier filter
- `app/api/v1/routes/market.py:326-331` — the same filter on a second endpoint
- `app/api/v1/routes/admin.py:1928-1929`

`= TRUE` is the safe direction. No company is reported as belonging to a tier
it does not belong to. What happens instead is that a quarter of the universe
is invisible to every tier filter, and there is no "unknown" tier to ask for,
so the omission is not visible from the API either. Asking for all six tiers
in turn returns 1,925 of 2,566 companies with nothing stating that 641 were
not classified rather than not matching.

None of the seven columns is a registered screener field in `ALLOWED_FIELDS`,
so the customer-facing screener does not expose them directly.

A consumer written as `NOT is_mega` — none exists today — would read all 641
as positively not-mega, and that is the shape finding 10 describes.

### Why market_cap is absent for 639 rows

Not established. `vs.market_cap` comes from `market.valuation_snapshot`,
joined on its primary key, so the absence is in the source rather than the
join. Whether those are suspended securities, recent listings, or companies
whose shares-outstanding never arrived is a separate question from how the
absence is reported, and is not answered here.

### FIXED 11 Nov 2026, and reconciled

All three consumers now read `market_cap_tier` from one declaration, and
`unknown` is a selectable tier so those companies are askable-for rather
than silently absent.

```
 tier      | count
 nano      |   993
 (unknown) |   642
 micro     |   449
 small     |   289
 mid       |   130
 large     |    48
 mega      |    16
                2567   = screener.universe
```

The seven partition the table exactly. No row is unaccounted for, and the
unknown group is 25.0% of the universe — the figure that was previously
reachable through no filter at all.

Found while fixing it, and recorded as its own defect: `asx300` in
`market.py` was `market_cap >= 300` with a comment reading "≥$300M".
`screener.universe.market_cap` is RAW AUD, so the predicate meant three
hundred dollars against a query that already required `market_cap > 0`. It
admitted essentially the whole universe while presenting as a large-cap
filter.

The screener route had it right all along: `ALLOWED_FIELDS["market_cap"]`
carries `"scale": 1_000_000` and `parsed_query` applies it, so its 22
presets using values of 50 to 500 are correct. Two routes over one column
disagreed about its unit, and only one of them scaled.

### Requirement

The same one finding 10 states: unknown must stay distinguishable from a
measured false. Here the type system is in the way, so the fix is either a
nullable flag or — more simply — consumers reading `market_cap_tier`, which
already carries the distinction, and the flags being documented as a
derived convenience that cannot express it.

## 13. A derived metric escapes the governance of its input

**Tables:** `screener.universe`, `market.daily_metrics`
**Status:** CONFIRMED in production 11 Nov 2026, 520 rows
**Source:** the acceptance run for finding 11

`week_52_high` is governed. It stores into `high_52w`, and when the series
is too short the canonical writer withholds it and records a reason:

> the series spans 196 days; a 52-week extreme needs 351

`price_to_52w_high`, `price_to_52w_low`, `new_52w_high` and `new_52w_low`
are **functions of that extreme and are not governed**, because assessing a
derived metric from its input's assessment needs a producer that does not
exist. `compute/engine/metric_states.py:383-397` already records this gap in
writing.

So the canonical commit nulls the extreme, the derivative keeps the
builder's number, and the row is published and served:

```
 week_52_high state                         | rows | high_present | ratio_present
 (supplied)                                 | 2047 |         1891 |          1891
 insufficient_data / insufficient_history   |  393 |            0 |           393
 … 9 further spans (195, 176, 154, 91 days) |   57 |            0 |            57
```

In every withheld group `high_present` is 0 and `ratio_present` equals the
row count. The derivative survives in **100%** of the rows where its input
was withheld. That is not a correlation.

### What the customer sees

The screener renders **52W High: —** beside **Price / 52W High: 0.9972**,
and that 0.9972 was computed from a `MAX(high)` over 196 days. A six-month
ratio labelled as a 52-week one, carrying a current run's attribution.

This is worse than the staleness it replaced. A stale value is at least a
real 52-week ratio from an earlier date; this is a ratio over a window
nobody named, presented as current and precise.

**The absence was established, stated, and destroyed one column over.**

### The mechanism was not what this finding said it was

Written as "a derived metric escapes the governance of its input", which
implied the fix was a derived-metric producer. Reading the statement on
13 Nov 2026 found something narrower and more fixable.

The builder computed the extreme a **second time**:

```sql
-- build_screener_universe.py, the dp52 lateral
SELECT MAX(high) AS high_52w, MIN(low) AS low_52w
  FROM market.daily_prices
 WHERE asx_code = c.asx_code
   AND time >= NOW() - INTERVAL '365 days'
```

`market.daily_metrics.high_52w` already existed and was governed. Two
definitions of one quantity, disagreeing three ways:

| | governed producer | `dp52` |
|---|---|---|
| coverage | blank until the series spans 365 days, reason recorded | `MAX` over whatever rows exist |
| price basis | split-**adjusted** (`*_adj` feed the indicators) | **raw** `high` — a real difference, measured to produce none |
| state | `window_states` entry | nothing |

So `high_present = 0` beside `ratio_present` = every row was never a
correlation to explain: **the two columns never came from the same
computation.** The canonical commit withheld one and had no opinion about
the other.

And the two flags were a hand-written `ELSE FALSE`, publishing "this stock
did not make a new 52-week high" wherever the high was unknown.

### MEASURED 13 Nov 2026, before the fix

```
 governed extreme PRESENT    1,895 rows   ratio present on 1,895
 governed extreme WITHHELD     674 rows   ratio present on 519
                                          new_52w_high FALSE on 659
                                          new_52w_high TRUE  on  15
                                          new_52w_high NULL  on   0
 the two producers, where both values exist
                                          0 rows differing by >1%
                                          max difference 0.0001
```

The coverage defect is real and sizeable. **519 ratios and 674 flags were
published from a window that did not span 52 weeks**, and 15 of those rows
claim a **new** 52-week high measured against a six-month maximum. `NULL`
appears zero times in 2,569 rows, which is the whole point: the column
could never say "we do not know".

#### The price-basis EXPLANATIONS are withdrawn; the basis is UNVERIFIED

An earlier version of this finding stated that the raw-vs-adjusted
difference was "the worse half", that `dp52` came out "ten times too
small", and that a stock at its 52-week high published at 10% of it. That
was written before measuring, and it is wrong.

The mechanism is real — `technical_compute`'s indicators are fed by the
`*_adj` columns and `dp52` read raw `high`. It produced no error.

When Q3 came back with 0 rows differing by more than 1% and a maximum
difference of 0.0001, I offered a second explanation: that the 112 split
companies might sit in the **withheld** group, which Q3 cannot see, so its
silence would say nothing. Q6 was added to test that rather than let it
stand.

```
 Q6   extreme_withheld   split_companies   publishing_a_ratio
      False                          106                  106
      True                             6                    6
```

**106 of the 112 are inside Q3's view.** The cohort was never hidden from
the measurement; the measurement looked straight at it and found the two
producers agreeing to rounding. The second explanation is refuted along
with the first.

#### What is withdrawn, and what remains open

Both explanations are **withdrawn**: that the basis difference produced a
large error, and that the cohort was hidden from the measurement. Each was
contradicted by a measurement taken to test it.

What is **not** established is that the price basis is correct.

Producer agreement is not basis verification. Q3 compares `dp52` against
`market.daily_metrics`, and two producers reading the same underlying
series will agree whether or not that series is the right one. If
`market.daily_prices` were restated in post-split terms in place, both
would read restated prices and agree — and both would also agree if the
restatement were wrong, or absent, or applied twice.

So the status is **price basis UNVERIFIED**, and it stays there until
ingestion or corporate-action evidence settles it: what
`market.daily_prices.high` actually holds for a date before a split, and
whether `high_adj` differs from it. That is a question about the ingestion
path, not about either consumer, and neither Q3 nor Q6 can reach it.

It does not block the repair. **Two producers for one quantity is a defect
because the row contradicts itself, not because the numbers diverge** —
the damage was done where one of the two did not exist and the row
published the other anyway. But it must not be recorded as "the basis was
fine", because nothing measured that.

### FIXED 13 Nov 2026

The lateral is **deleted**, not left unused. The extremes and all four
derived columns read `dm`, whose as-of predicate is already correct and
already fails closed. The flags return the comparison from the `CASE`, so
TRUE, FALSE and NULL stay three answers.

Deleting rather than orphaning is the point: a lateral computing a
plausible number nobody reads is how the next column acquires an ungoverned
source. It is already in scope and already looks right.

`test_one_producer_per_quantity.py` asserts the **class**, not these four
columns: no lateral may produce a quantity a joined producer already
publishes; a ratio must read its denominator from the alias that publishes
it; no boolean may fall back to a literal after guarding its input for
NULL. Five mutants, five killed.

Governing the four as a backstop is still worth doing and is **not** done
here — it needs a model-version decision (V3 is frozen the moment a
production run finalises under it) and the booleans need `BOOLEAN_METRICS`
entries. The source fix does not depend on it, and makes the governed and
published values agree by construction rather than by enforcement.

### Two defects found while fixing this one

`universe_joins.py` read line numbers from another generator's **cached**
output and never checked them. A stale `universe_pairs.json` pointed it at
a window ending three laterals early: 30 sources instead of 32, one
invented with alias `None` from the truncated tail — and
`test_universe_join_cardinality` passed all seven assertions on it. The
anchors are now verified against the file.

The join evidence recorded what every lateral **reads** and nothing about
what it **produces**, which is exactly why no guard could ask whether a
lateral shadows a producer. It now records outputs.

### Not yet proven in production

A green test shows the statement changed. `measure_shadow_52w_extreme.py`
carries the before-measurement above; the same script re-run after a
canonical run is the after.

The expected effect, stated before the run so it can be wrong:

| | before | after |
|---|---|---|
| `price_to_52w_high` present | 2,414 | **1,895** |
| `new_52w_high` NULL | 0 | **674** |
| `new_52w_high` TRUE | 83 | **68** |

Coverage falls by 519 ratios, and that is the fix working rather than a
regression: those 519 rows were answering a question nobody could answer.
The 15 lost TRUEs are the rows claiming a new 52-week high against a
six-month maximum.

If the after-run does not show roughly these numbers, the fix did
something other than what is claimed here.

### CLOSED 13 Nov 2026 — measured after canonical run 52

The acceptance criterion held exactly. On all **757** rows where the
governed extreme is withheld: `price_to_52w_high` present on **0**,
`new_52w_high` FALSE on **0**, NULL on **757**. The same for the low.
The second producer is gone; nothing derives a published answer from an
extreme the governed producer refused to publish.

The magnitudes missed. Predicted against measured:

| | predicted | measured |
|---|---|---|
| rows with the extreme withheld | 674 | **757** |
| `price_to_52w_high` present | 1,895 | **1,813** |
| `new_52w_high` TRUE | 68 | **45** |

Withholding is 83 rows wider and TRUE is 23 lower than predicted. The
prediction assumed the only change was removing the `dp52` fallback, with
the governed withholding population held constant. It did not stay
constant: the same canonical run recomputed `market.daily_metrics`, and
`technical_compute` withheld 9,506,805 values for unadjustable corporate
actions across 108 unreconciled splits. A wider withholding population
upstream is sufficient to explain all three numbers, and the direction of
every one of them is consistent with it.

**Sufficient is not established.** Attributing the 83 needs one query
comparing the withheld set before and after by instrument. Until that
runs, the closure rests on the acceptance criterion — which is a property
over the withheld rows and holds whatever their number — and not on the
magnitudes.

Q3 still reports `differs_gt_1pct = 0, max_diff = 0.0001` over the 1,813
rows where both existed, and Q6 still shows 17 of the 112 split companies
sitting in the withheld group where Q3 cannot see them. **The price basis
remains UNVERIFIED**; agreement between two consumers of one series is
not evidence about the series.

## 14. A dead join in the statement that publishes the universe

**Table:** `screener.universe`
**Status:** CONFIRMED from the statement, 12 Nov 2026

`build_screener_universe.py` carries a `LEFT JOIN LATERAL` over
`market.weekly_metrics` aliased `wm`, with an as-of predicate and an
`ORDER BY week_date DESC LIMIT 1`. **No column in the SELECT reads from it.**

It is a leftover. The weekly fallback it fed was removed after a 14-month
`rsi_14` was served as a 14-day one — the comment above the join still
explains that removal — and the join itself stayed.

Not a correctness defect: it contributes no value, so it corrupts nothing.
It costs one lateral per company per run, and it misleads a reader into
believing weekly data reaches the universe, which was exactly the question
finding 10 could not answer from the code.

Removing it is a one-line change to the publishing statement and should be
its own commit with its own gate, not a passenger on another fix. The
cardinality guard's `EXPECT_SOURCES`, `EXPECT_LATERALS` and
`EXPECT_LIMIT_1` move with it.

## 15. `market.daily_metrics` conflates unknown with false, and it is served

**Table:** `market.daily_metrics` → `screener.universe`
**Status:** CONFIRMED from the producer, 13 Nov 2026
**Source:** found while fixing finding 13; **corrects finding 10**

Finding 10 closed partly on the claim that `market.daily_metrics` "already
writes NULL for an uncomputable signal". It does not.

```python
# technical_compute.py:570-578
df["above_sma20"]   = c > df["sma_20"]
df["above_sma200"]  = c > df["sma_200"]
df["golden_cross"]  = (df["sma_50"] > df["sma_200"]) & (df["sma_50_prev"] <= df["sma_200_prev"])
df["new_52w_high"]  = (h >= df["high_52w"]) & (h > h.shift(1))
```

A pandas comparison against NaN yields **False**, and `_v()` converts
`np.bool_(False)` to `False` rather than None. Nine boolean columns —
`above_sma20/50/100/200`, `golden_cross`, `death_cross`, `new_52w_high`,
`new_52w_low`, `volume_breakout`, plus `obv_rising` — are written as
measured falses wherever their inputs do not exist.

**This one reaches the customer.** Finding 10's falses stopped at the Gold
layer because nothing read `weekly_metrics`. These do not: the universe
reads `above_sma50`, `above_sma200`, `golden_cross` and `death_cross`
straight from `dm`.

The warm-up filter (`df = df[df["rsi_14"].notna()]`, ~15 bars) removes the
most extreme cases and not the ones that matter: a stock with 100 bars has
an RSI and no `sma_200`, so its `above_sma200` and both crosses are
confident negatives drawn from nothing.

### FIXED 13 Nov 2026

All 15 boolean columns are nullable with no default, checked against the
schema snapshot rather than assumed — so the schema could always hold the
third answer.

Twelve signals now mask on their inputs being present: the four
`above_smaN`, both crosses, the three new-extreme flags, `obv_rising`,
`volume_breakout` and `above_vwap`. The mask is applied **after** the
comparison, which is the only order that works: changing a default would
have changed nothing, because the collapse happens inside the comparison
before any default is consulted. That is the subtlety that made finding 10
more than a one-word fix, and it is the same here.

`above_vwap` loses its `.astype(int)`. The column is `smallint` and an int
cast cannot represent the third state.

The previous bar is treated as an input like any other, so "did it make a
new high today" is unanswerable on the first row rather than no.

`test_daily_signals_withhold_unknown.py` runs the real `compute_indicators`
over real short series and reads what it produces, **including through
`_v()`** — the mask is worth nothing if the conversion that follows turns
NaN back into False. Six mutants, six killed, among them a mask applied to
too few inputs, which looks guarded and is not.

**Nothing downstream coerces.** The response schema already declares these
`Optional[bool] = None`, no API SELECT wraps them in `COALESCE`, and the
universe reads them plainly. Checked rather than assumed, because v11.2.32
fixed `is_reit` in the data and the API destroyed the distinction on the
way out — the same fix undone one layer later.

### MEASURED 13 Nov 2026, before the fix

```
 flag              TRUE   FALSE   NULL   input absent   conf. NEG   conf. POS
 above_sma50        869    1493    207            245          38           0
 above_sma200       496    1866    207            754         547           0
 golden_cross         6    2356    207            754         547           0
 death_cross          4    2358    207            754         547           0
 volume_breakout     11    2351    207            279          72           0
```

2,569 served rows. Read the third and fourth numeric columns together:

**`input absent` − `confident NEG` = 207 on every single row of this
table.** 245−38, 754−547, 279−72 — all exactly 207, and 207 is also the
`NULL` count for every flag. Those 207 are the rows where the `dm` as-of
join matched nothing, so every `dm` column is NULL and the flag honestly
has no value.

Which leaves no residue at all: **wherever a daily row existed and the
input was absent, the flag was FALSE.** 547 of 547, 38 of 38, 72 of 72.
The conflation was total, with no exceptions anywhere in the population.

#### CORRECTION: an inference was published as a measurement

An earlier version of this section said "**547 of 2,569 rows carried three
confident negatives each**". That was read off three flags sharing the
count 547, and **equal counts do not establish identical rows**: three
flags at 547 is equally consistent with 547 overlapping instruments and
with 1,641 distinct ones.

The conclusion does follow from these numbers, and the derivation is worth
writing down because it is not obvious:

- `absent(above_sma200)` is `sma_200 IS NULL`; `absent(golden_cross)` is
  `sma_50 IS NULL OR sma_200 IS NULL`. The first is a **subset** of the
  second, and both measured 754 — a subset of equal size is the same set.
- Inside that 754, TRUE was 0 and FALSE was 547, so NULL-inside-absent is
  207 — which equals the **whole-table** NULL count, so every NULL lies
  inside `absent`.
- The FALSE set is therefore `absent` minus those 207: the same 547 rows
  for all three flags.

#### MEASURED 13 Nov 2026 — the BEFORE-state; the derivation held,
#### the sentence did not

> Taken before any canonical run under v11.2.84, so these are the
> values the defect produced. They are not verification of the fix.

```
 flags affected   instruments
 --------------   -----------
              0         1,958
              1            64
              3           507
              4            34
              5             6

 instruments carrying at least one:  611
```

**611 instruments — 23.8% of 2,569 — carry at least one confident
negative**, and that is the number to quote.

The derivation was right about the 547: `507 + 34 + 6 = 547` instruments
carry **three or more**, exactly as the subset argument predicted. The
sentence was still wrong in two ways. Only **507** carry exactly three;
40 carry more. And 64 more instruments carry exactly one, so the affected
population is 611, not 547 — those 64 never appeared in the inference
because `volume_breakout` depends on `relative_volume` rather than on an
average, and nothing in three equal counts pointed at them.

Note the empty row: **no instrument carries exactly two.** That is the
subset relation showing up in the data — `above_sma200`, `golden_cross`
and `death_cross` all depend on `sma_200`, so they appear and disappear
together.

The lesson is not that the derivation was unsound. It is that a derivation
answers only the question it was built for: it reconciled the three equal
counts and was silent about a population it had no reason to consider.

Against the positives, which needs no overlap argument: `golden_cross` is
TRUE on **6 rows in the entire universe**, and 547 rows claimed FALSE
about an average that did not exist. Of the 2,356 rows asserting "no
golden cross", 23% were asserting it from nothing.

`confident POS = 0` everywhere. No flag was ever fabricated upward, which
is the one thing that could have been worse and is worth stating because
the measurement looked for it rather than assuming it.

### Expected after the fix

Recorded before the run so it can be wrong. `TRUE` counts should not move
at all — `confident POS = 0` means no TRUE depended on an absent input.

| flag | FALSE | → | NULL | → |
|---|---|---|---|---|
| `above_sma50` | 1,493 | 1,455 | 207 | 245 |
| `above_sma200` | 1,866 | 1,319 | 207 | 754 |
| `golden_cross` | 2,356 | 1,809 | 207 | 754 |
| `death_cross` | 2,358 | 1,811 | 207 | 754 |
| `volume_breakout` | 2,351 | 2,279 | 207 | 279 |

`confident NEG` must be **0** on every row. Anything else means the mask
missed a path.

### CLOSED 13 Nov 2026 — measured after canonical run 52

```
  flag                  TRUE   FALSE    NULL  input absent  confident NEG
  above_sma50            869    1455     246           246              0
  above_sma200           496    1319     755           755              0
  golden_cross             6    1808     756           755              0
  death_cross              4    1810     756           755              0
  volume_breakout         11    1738     821           280              0

  instruments carrying at least one confident negative: 0  (was 611)
```

**`confident NEG` is 0 on every flag, and 0 instruments carry one** —
down from 611. The five TRUE counts are 869, 496, 6, 4, 11, identical to
the before-state, which is what `confident POS = 0` predicted: no TRUE
ever depended on an absent input, so none could be lost.

For `above_sma50` and `above_sma200` the predicted FALSE counts (1,455
and 1,319) are exact, and NULL is one above prediction because the
universe grew 2,569 → 2,570.

**`volume_breakout` missed badly: NULL 821 against 279 predicted, FALSE
1,738 against 2,279.** 542 more rows withheld than forecast. The
prediction was built from `input absent` as the universe measures it, and
the universe measures only the inputs it stores. `volume_breakout`
compares against an average volume computed inside the engine and never
written to a column, so a row can be unknown for a reason the universe
cannot see. The lower-bound caveat was written for `golden_cross` and
`death_cross` and should have been written for this flag too — the
property it describes is a property of the measurement, not of those two
columns.

Over-withholding is the safe direction and `confident NEG = 0` says the
mask is not withholding rows whose inputs were present. But the size of
the gap is unexplained from the universe alone, and confirming it means
reading the engine's own input series rather than the stored columns.

### Why the measurement came from the universe

`measure_confident_negatives.py` reads
`screener.universe` and not `market.daily_metrics`. The hypertable
holds every trading day for every company, counting a predicate across it
is the shape that OOM-killed production on 28 Oct, and a false on a row
from 2023 is served to nobody. The universe holds the latest row per
company and carries both the flags and their inputs, so 2,569 ordinary
rows answer the question that matters.

`above_sma200 = false` beside `sma_200 IS NULL` cannot be anything but a
comparison against a value that was not there.

The counts for `golden_cross` and `death_cross` are a **lower bound**: they
also need the previous averages, which the universe does not carry.

## 16. Four boolean columns of `market.daily_metrics` have no writer

**Table:** `market.daily_metrics` → `screener.universe`
**Status:** CONFIRMED from the producer, 13 Nov 2026
**Source:** found while fixing finding 15

`technical_compute` is the **only** writer of `market.daily_metrics`, and
its `INSERT_COLS` does not contain:

```
rsi_overbought   rsi_oversold   macd_bullish_cross   macd_bearish_cross
```

All four exist in the table, all four are selected by the universe's `dm`
lateral, and all four are therefore NULL on every row. Finding 11's shape,
one layer down.

`rsi_overbought` is a **registered screener filter** — `screener.py:452`,
`"col": "u.rsi_overbought"`, label "RSI Overbought (≥70)", category
Technicals. A filter over an all-NULL column returns zero rows and reports
no error.

### The census: four working definitions, none of them the column

The exact metric, formula and consumers, before choosing a threshold.
**The metric is `rsi_14`** — a 14-period Wilder RSI on the split-adjusted
close, written by `technical_compute` into `market.daily_metrics.rsi_14`
and carried into `screener.universe`. "Overbought" is not a stored
quantity anywhere; it is a predicate over that one.

| consumer | expression | overbought | oversold | works? |
|---|---|---|---|---|
| preset "RSI Overbought (> 70)" `screener.py:2082` | `rsi_14 >= 70` | **70** | — | yes |
| preset "RSI Oversold (< 30)" `screener.py:2068` | `rsi_14 <= 30` | — | **30** | yes |
| `pros_cons.py:92-93` | `rsi >= T[...]` | **75** | **35** | yes |
| `anomaly_detect.py:94,108` | `rsi_14 > 75` / `< 30` | **75** | **30** | yes |
| filter field `rsi_overbought` | `u.rsi_overbought` (boolean) | 70 claimed | 30 claimed | **no — all NULL** |
| `ScreenerRow` comment `schemas/screener.py:244` | "RSI14 >= 70" | 70 claimed | 30 claimed | **no** |

Every consumer that works reads `rsi_14` and applies its own predicate.
Three different overbought cutoffs are live in shipped code — 70, 75, 75 —
and two oversold — 30, 35.

### Recommendation: withdraw the columns, do not write them

Adding a writer would create a **fifth** definition and make the drift
permanent in storage, where it is harder to see than in four readable
predicates. It would also be finding 13's defect performed deliberately: a
second producer for a quantity the system already derives, stored beside
the number it is derived from.

The right fix is the `beta_1y` mechanism from v11.2.81 — mark
`rsi_overbought` and `rsi_oversold` **withdrawn** with a reason a customer
can read, so a saved screen naming one gets "this filter is unavailable
because the metric was never populated; filter on RSI (14) directly"
rather than zero silent results. The presets already do exactly that and
are unaffected.

The separate, larger question is whether three overbought cutoffs in four
features is intended. It may be: a pros/cons narrative can reasonably be
more conservative than a screen. But it is currently **incidental rather
than declared**, and nothing would catch a fifth appearing. That is a
product decision and is recorded here rather than taken.

## 17. `fcf_yield` mixes AUD with the reporting currency, unguarded

Found while restoring Price/FCF in v11.2.86, by asking whether the
restored column could join applicability gate 1b. It could not — and the
same question revealed that its reciprocal, which **is** reachable by the
gate, was never added to it.

### The shape

`CROSS_CURRENCY` suppresses eight ratios when `reporting_currency` is
positively known to differ from AUD, on one stated principle: *an AUD
market capitalisation over a figure stated in another currency has no
unit until one side is converted*. `ev_ebitda` is in that list for
exactly this reason.

```
fcf_yield = free cash flow (reporting currency) / market cap (AUD)
```

Identical shape. Not in the list.

This is not a ratio of two statement figures — those are deliberately
absent from `CROSS_CURRENCY`, because `roe` and `gross_margin` are
currency-invariant and suppressing them would delete correct numbers. One
side of `fcf_yield` is a market price.

### Why it matters more than a display defect

`fcf_yield` is a declared constituent of the factor model's Value signal
(`factor_model.py:260`). A number with incoherent units does not merely
appear on a page; it contributes a z-score to a ranking that orders the
whole exchange.

It is also a registered screener filter, a sort column, a CSV column
labelled "FCF Yield %", a company-detail field, and the sort key of a
shipped example screen.

### Why it is reachable, and `price_to_fcf` is not

```
  fcf_yield      assessable=True   governed=False
  price_to_fcf   assessable=False  governed=False
```

`factor_applicability` assesses `governed | model_constituents`, so being
a model constituent is enough — gate 1b **would** fire on `fcf_yield` the
moment the entry exists. That is what makes this a one-line fix and also
what makes it not one.

### The fix needs a model version, which is the whole decision

Suppressing a constituent changes the Value signal, which changes
composite scores, under a version name that **13 finalised production
runs already reference**. The freeze rule exists for exactly that: two
runs labelled `FACTOR_MODEL_V3` that mean different things is the state
versioning prevents.

So the honest fix is `FACTOR_MODEL_V4`, carrying both this entry and
`price_to_fcf` into `GOVERNED_METRICS` so the producer-side guard added
in v11.2.86 can be deleted rather than lived with. That is a larger piece
of work than a register line, and it was explicitly deferred rather than
taken.

### Measure before deciding

`scripts/diagnostics/measure_fcf_cross_currency.py` answers how many rows
this is, how many are inside the scored population, **and** runs the eight
already-guarded ratios as a control on the same rows. The control is the
part that matters: a count of an unguarded metric means nothing without
evidence that the gate works where it is applied. If any of the eight
publishes on a foreign reporter, this finding is wrong before it starts.

### Not to be confused with the v11.2.86 guard

`price_to_fcf` **is** guarded, from the producer, because gate 1b cannot
reach it. `test_price_to_fcf_contract.py` fails the moment that column
becomes assessable, so the rule moves into `CROSS_CURRENCY` rather than
existing in two places. Until then the site declines Price/FCF for
foreign reporters while publishing its reciprocal for the same companies
— a real inconsistency, recorded here rather than hidden by withdrawing
the safer of the two.

| 21 | TOOLING. `scripts/stm/universe_prose.py` and `scripts/stm/universe_sidecars.py` read `market.companies` unbounded and are not in the frozen legacy set, so `test_no_new_ingestion_script_joins_the_base_table` fails at both `main` and every candidate. Both are STM documentation generators; the test's own docstring says an unbounded worklist read "costs a repeated download, not a wrong number" | `scripts/stm/` | **OPEN — separate tooling finding.** Pre-existing at the baseline, reproduced without introduced failures by gates 3–8 |
| 22 | TOOLING, AND A FALSE POSITIVE. `test_no_bind_parameter_is_followed_by_a_double_colon_cast` flags `scripts/stm/census_unwritten.py:85`, `SELECT %s::regclass::oid`. The matcher is `BAD = r':[a-zA-Z_]\w*::[a-zA-Z]'`, which matches `:regclass::o` inside a psycopg2 **double cast**; the script uses `%s` placeholders and has no named bind parameter at all. The executable AST-based property in the same file passes. The suite's own docstring warns about this exact class — "a matcher reading its own explanation as the offence it warns about" | `tests/test_no_bindparam_followed_by_cast.py` | **OPEN — separate tooling finding.** Fix the matcher (require a bind that is not preceded by `%s` or another `:`), not the script |

| 23 | An UNGOVERNED served column has no snapshot discipline. `app/core/row_projection.py` nulls a row's metrics by iterating `GOVERNED_METRICS[model_version]`, and `price_to_fcf` is not in it, so on a universe row with no `compute_run_id` the ratio is served **untouched** — no null, no metric state, no cause. Measured 16 Nov: 452 of 2,571 universe rows are unattributed, 279 of them have a `yearly_metrics` row, and **44 are a CANDIDATE population** — positive `fcf_yield` establishes none of the seven Price/FCF guards, so the published count will be lower and comes from the forecast, not from this proxy. Compounding it, `market.yearly_metrics` carries no run id at all — only `computed_at` — so these rows have no direct attribution **pointer**. That is NOT exclusion from the yearly input fingerprint: every `financials.*` and `staging_au.*` projection is whole-table (`""`, no WHERE), and the two bounded ones are bounded per company by date, so scoring coverage and yearly-computation coverage are simply different populations | `screener.universe`, `market.yearly_metrics`, `app/core/row_projection.py` | **OPEN** — v11.2.86 establishes provenance per publishing row by evidence (inputs in the run's fingerprint; exact `(asx_code, fiscal_year)` in the coverage proof, which is keyed at that grain; served value matching the independent expectation at storage precision). If that fails for any row, the safeguard is a **scoped publication rule**, not factor-model membership. Durable fix: a run id on `yearly_metrics` |

| 24 | A REUSING RUN RECORDS NO EVIDENCE OF ITS REUSE DECISION. `DAILY_CANONICAL` reuses `yearly_compute`, so it writes no `yearly_compute` stage — and it writes nothing else about the comparison either. Verified on run 56 (16 Nov, published the served universe): seven stage rows, none of them naming a fingerprint. The permission is logged to the driver's log and nowhere durable. So a published surface cannot be tied to an input fingerprint **by its own record**: the tie has to go through the earlier FULL run whose yearly output it reused (run 55, schema 2, `c7ae7124…`), and the reusing run's own comparison is unevidenced | `screener.compute_run_stages` | **OPEN** — v11.2.86's acceptance went through run 55's record plus a live-input match at verification time, which is stronger per row but does not close this. Fix: record the reuse decision (the compared fingerprint and the verdict) as a stage row on the reusing run |

| 26 | `piotroski_f_score` IS NOT COMPUTED, ANYWHERE. Measured 26 Nov 2026 across every table that declares the column: `market.yearly_metrics` **0 of 33,864 rows**, `screener.fundamentals` **0 of 2,585**, `screener.universe` **0 of 2,128 active companies**. Not sparse — zero. The metric is registered as a screener filter, a sort column, a CSV column, a company-page tile and a documented glossary/Learn entry, and `assert_presets_satisfiable.py` has reported the consequence since 30 Oct 2026: nine Pro/Premium presets filtered on it and therefore returned "0 stocks matched" to paying customers. The filters were **removed on 27 Nov 2026** (see below), which stops the symptom and does not touch the cause: nothing establishes WHY the producer writes no score, nor whether it ever did. Note this contradicts the v11.2.74 record, which reports Piotroski coverage rising 745 → 1,102 after the reported-zero fix — so either that gain never reached these tables or it has since regressed, and which of those is true is not established | `market.yearly_metrics`, `screener.fundamentals`, `screener.universe` | **OPEN — cause unexamined.** The nine paid presets no longer filter on it; the free `piotroski_strong` deliberately still does and is honestly empty, declared in `ACCEPTED_EMPTY` with a stale-exemption check that fails the moment the column gains values. Next step is to read `yearly_compute`'s Piotroski path and establish whether the score is computed-and-dropped or never computed — the same question, and the same two outcomes, as finding 11 |

| 27 | TWO PAID PRESETS RETURN NOTHING AND NO CHECK CAN SEE IT. `dividend_growth_machine` (pro) and `asx_dividend_aristocrats` (premium) matched **0 companies at both the baseline and the candidate** — they never filtered on Piotroski, so the 27 Nov removal neither caused nor fixed them. `assert_presets_satisfiable.py` passes them, correctly by its own definition: it flags a preset only when a criterion sits on a column that is empty for the whole population, and every column these two use is populated — `dividend_consecutive_yrs` 1,566 of 2,129, `payout_ratio` 561, `franking_pct` 452, `dividend_cagr_3y` 365, `dividend_cagr_5y` 327. They are empty because the **conjunction** of five or six thresholds matches nobody (aristocrats wants 7+ consecutive years AND 5y dividend CAGR >= 5 AND franking >= 50 AND payout <= 75 AND D/E <= 1 AND cap >= 500M). That may be an honest statement about the ASX, but the customer cannot tell it apart from a broken screen, and nothing measures it: "satisfiable" is not "returns a row", which is why `measure_preset_yields.py` now exists | `app/api/v1/routes/screener.py` | **OPEN — found by the instrument, not by a gate.** Needs a decision per preset: relax a threshold, or keep it and have the empty page say which criterion is the binding one. The measurement to make that decision is one filter-at-a-time yield per preset |

| 28 | ONE CORPORATE ACTION RECORDED TWICE IS APPLIED TWICE. Amcor's 1-for-5 consolidation reached `market.splits` under two dates — 2026-01-12 (from `AMC.AU_2026-08-30.json.gz`) and 2026-01-14 (from `AMC.AU_2026-04-28.json.gz`) — because EODHD gave a different date in two snapshots and the table is keyed on `(asx_code, split_date)`. `reconcile_splits` measured EVERY split against the same raw series, so both records straddled the single 14 Jan step (`_boundary_prices` reaches `SPLIT_WINDOW_DAYS` either side), both observed ~5.06 against an expected 5.0, both residuals ~1.012 — inside `RECONCILE_BAND` — and both were applied: 0.2 x 0.2 = 0.04, a **x25** restatement. Reproduced against production on 11 Dec 2026: anchor 12.24 -> 306.00, so `return_1y` served **-78.30%** against an actual **+8.48%**, with 3y/5y/10y wrong too (-81.8%, -83.6%, -81.6%). AMC sat at the top of admin Top Movers "Top Losers — 1Y" as a result. The existing SKIP branch already named this family ("the record is a duplicate") but could only fire when the series showed NO step, i.e. covered "two records, no step" and not "two records, ONE step", where two explanations claim the same evidence. **20 code/date pairs** have this shape; AMC is the only one whose 1-year window spans it, ~14 others corrupt multi-year returns (CMM, SPG, BSL, ZNO, NVA and more) | `market.splits`, `compute/engine/split_adjustment.py`, `market.daily_metrics`, `screener.universe` | **FIXED 11 Dec 2026** — `reconcile_splits` now reconciles SEQUENTIALLY, each split against the series as the already-accepted ones leave it, so the first record explains the step and the second takes the existing duplicate branch. No new verdict and no new threshold. Verified on the real series: x18.66 -> x4.00 and -78.30% -> +8.48%, the "before" figure reproducing the served value exactly. `market.splits` is deliberately NOT de-duplicated: which of the two dates is correct is unknown, and skipping at compute time is robust to the next snapshot disagreeing. **THE FIX TOOK TWO RELEASES, and the first was not enough.** v11.2.91 removed the double adjustment and AMC was still refused — the sidecar now said `an unreconciled corporate action falls inside this window`. The surviving record is dated 2026-01-12 and the price stepped on 2026-01-14, and `cumulative_adjustment` multiplies rows strictly BEFORE the date it is given, so restating at 01-12 left 01-12 and 01-13 in pre-event terms and produced 61.20, 12.82, 12.82, 64.86 across four bars — two artificial steps where there had been one real one. `raw_price_discontinuities` read the surviving 5x step and correctly called it unexplained, so the windows were withheld over an artefact of our own adjustment. **v11.2.92** closed it: the recorded date still decides WHETHER to adjust, the observed step now decides WHERE (`_step_date`), and only a nearby step that itself reconciles within `RECONCILE_BAND` is eligible — snapping to the largest nearby move would be deriving an event's date from ordinary trading. **Served and verified in production 17 Dec 2026** under run 86 (2,146 rows, 0 violations, read-back PASS): AMC `return_1y` -78.57% → **+0.05%** (63.08 against a 63.05 anchor), 3y -81.99% → -13.65%, 5y → -24.59%, no withholding reason, and AMC off the large-cap Top Losers panel. Codes withheld for an unreconciled corporate action **52 → 34**; `return_1y` coverage **1,501 → 1,517** of 2,150. Measured side effect of v11.2.91 alone, before v11.2.92: 3 codes lost a value (AMC, LVE, PKO) and 4 gained one |

| 29 | AI QUERY NEVER RESOLVED A RUN SCOPE, AND A PREMIUM FEATURE WAS DOWN FOR DAYS. `app/api/v1/routes/ai.py` called `build_screener_sql(req)` at both of its query sites with no `scope`, so `plan_screen` refused every governed read — `this query reads governed metrics and no validated run scope was resolved; an absent sidecar entry cannot be read as APPLICABLE outside a known contract`. A 503 with a precise meaning, flattened by a broad `except Exception` into **"Database error running the screen."**, a message naming the wrong subsystem. Any AI query touching a governed metric failed, which is most of them. Visible in `backend.log` from **13 Dec 2026** (the file does not go back further) and still failing on 18 Dec, across two releases. git history shows the route **never** passed a scope. The reason nobody noticed is finding 29b below | `app/api/v1/routes/ai.py` | **FIXED 20 Dec 2026 in v11.2.93.** Three parts, because the first alone would have been worse than the bug: (1) `scope_for_request()` resolves `(scope, snapshot)` exactly as the screener route does, through `for_filtering` and not the bare scope — an ungoverned query must not carry a `compute_run` predicate or a newly listed company vanishes from results it belongs in; (2) `Snapshot.project_dicts` projects governed values, applied BEFORE ranking so a withheld metric cannot decide an ordering it is not allowed to be shown for — with a scope and no projection the route would have served stored observations the screener withholds, trading a loud failure for a silent one; (3) `HTTPException` re-raised ahead of the broad handler so 503/400/422 keep their meaning. Verified in production: smoke `AI Query: ok, 24 rows` |

| 29b | THE SMOKE CHECK FOR THAT FEATURE EXISTED AND NEVER RAN. `smoke_ai_query` was opt-in behind `SMOKE_AI`, for a sound reason recorded in its own comment: it calls the Anthropic API, so running it every deploy spends money and makes a release depend on a third party. The consequence is that every deploy printed `smoke: NOT VERIFIED by this run — AI Query` and reported healthy while the feature was broken. A check that never runs is indistinguishable from one that does not exist, and the feature it covered is the one nobody watches | `backend/scripts/smoke_primary_features.py` | **FIXED 20 Dec 2026 in v11.2.93.** It now runs unless `SMOKE_AI` is explicitly falsy. The original reasoning is honoured rather than discarded: an upstream failure is matched on the route's own `AI generation failed` detail and reported as a SKIP, so a provider outage never fails a release, while our own 500 — including `Database error running the screen.` — does. The marker is pinned against the route by a test, because a matcher tied to a message drifts when the message is reworded. Deploy smoke went from `13 ok, 0 failed, 1 skipped` to **`14 ok, 0 failed, 0 skipped`** — the first deploy of this product to exercise every primary feature |

| 30 | THE AI SCREEN SAID 200 RESULTS AND ITS CSV HELD 2,147. The export button called `/screener/export` with `nlResult.filters` — the HARD filters alone. "give me the list of Monopoly Stocks" resolved **entirely to PREFERRED criteria**, which rank rather than restrict, so the request posted an empty filter list and the generic export matched the whole universe. Not a wrong limit: the 200 is a RANKED SLAB, every eligible row scored against the preferred criteria and then cut, and **a filter query cannot express an ordering** — so no better filter list would ever have fixed it. Same family as the v11.2.76 ordering-vs-membership work, inverted: there a sort wrongly filtered, here an export reproduced membership and lost the ranking that defined what was shown | `app/api/v1/routes/ai.py`, `frontend/app/screener/page.tsx` | **FIXED 20 Dec 2026 in v11.2.93.** `POST /ai/nl-screener/export` takes the RESOLVED PLAN the response already returned, never the natural-language query: re-sending the query would call Anthropic on a button press and, being non-deterministic, could hand back a file disagreeing with the screen it came from. `rank_candidates` was extracted from the handler and is **shared**, not copied — two implementations of one ranking drift the first time either is touched. Same `CANDIDATE_CAP`, client limit clamped to it, scope resolved, rows projected (`projected_values` semantics: a withheld metric exports as an empty cell, because a CSV is kept and analysed long after the contract that withheld it), and plan-gated like every other export. Verified live through HTTP on the deployed API with the exact shape that broke — no hard filters: **200 data rows**, against 2,150 active companies the old path returned |
| 31 | A STYLESHEET DECLARED A THEME NO COMPONENT IMPLEMENTED, AND EVERY FORM CONTROL ON THE SITE WENT UNREADABLE IN DARK MODE. A customer wrote in that the screener's filter dropdowns were blank boxes while the list one opened was perfectly legible. `globals.css` carried four lines of unremoved Next.js starter boilerplate — `@media (prefers-color-scheme: dark) { :root { --foreground: #ededed } }` — and `body` reads `color: var(--foreground)`. For any visitor whose device is set to dark, body inherited #ededed. **Nothing switched with it**: nothing consumes `bg-background` or `text-foreground` and every surface stays painted with its explicit light class, so #ededed landed on #ffffff — a contrast ratio of about **1.17:1**. Most text carries its own colour and shadowed the inherited value; form controls do not. **101 of 102** `select`/`input`/`textarea` elements set no colour, on 20-odd pages INCLUDING THE SIGN-UP AND CONTACT FORMS, so this was never a screener defect — that is only where it was noticed. The readable dropdown was the tell: that list is painted by the user agent, not by us. Same orphan styling existed a second way, 26 `dark:` utilities on the announcement badges in `app/news/page.tsx`, painting a dark badge on a card that stays white. Reported by a customer, not by any gate: the suite had no assertion about rendered colour at all | `frontend/app/globals.css`, `frontend/app/news/page.tsx` | **FIXED 21 Dec 2026 in v11.2.94.** The override is deleted rather than the 101 controls painted, because the override IS the defect: it declares a palette for a theme that does not exist. `color-scheme: light` declared on `:root` so the user agent paints its own chrome — scrollbars, autofill, date pickers, that popup list — in the scheme the page is built in. Measured on the deployed site with prefers-color-scheme: dark emulated: 7 of 7 controls on /contact resolve to a single colour, `rgb(23,23,23)`, where before they were `rgb(237,237,237)` on `rgb(255,255,255)`. `test_no_unimplemented_dark_theme.py` asserts the PROPERTY as one implication — if a dark block redefines a token `body` reads, nothing may be left inheriting it — so a real dark theme built later is not blocked by the guard. Parsed structurally by brace matching, which matters here: a textual grep for `prefers-color-scheme` still returns 1 against the FIXED file, because the comment explaining the rule names it. Six mutations against the live tree: historical block restored, `color-scheme` removed, one badge variant restored and the vacuity case all CAUGHT; a genuine dark theme PASSES. That last one found a real flaw in the first draft, whose population check asserted that colourless controls still exist and so would have blocked the legitimate fix |

**Finding 26 — the removal, verified against live production data.** Measured with `scripts/diagnostics/measure_preset_yields.py`, which hands each preset's filter list to `build_screener_sql` (the function the route itself calls) and runs only its COUNT query, so the number is the product's own. Baseline `9c5bd08` vs candidate `a84d57c`, same connection, run scope `FACTOR_MODEL_V4` runs 61-68, population 2,129 active companies:

| preset | tier | before | after |
|---|---|---|---|
| `franking_optimiser` | premium | 0 | 99 |
| `franked_income_shield` | premium | 0 | 91 |
| `quality_undervalued` | pro | 0 | 69 |
| `altman_safety_screen` | premium | 0 | 52 |
| `mining_value` | premium | 0 | 33 |
| `small_cap_hidden_gems` | premium | 0 | 33 |
| `ai_top5` | premium | 0 | 27 |
| `quality_elite_compounder` | premium | 0 | 7 |
| `multi_factor_qm` | premium | 0 | 6 |

All nine return rows; 417 results restored across them. Eleven paid presets returned nothing at the baseline and two still do — those two are finding 27, and they are a different defect.

## 18. `price_at` can anchor a fiscal year to a price years older than it

Found 14 Nov 2026 while measuring Price/FCF, because the review asked
for the **actual date** `price_at` selects rather than for the rule it
follows. The rule looked unobjectionable; the dates do not.

```python
def price_at(prices, target_date):
    """Last close on or before target_date from pre-fetched Series."""
    subset = prices[prices.index <= tgt]
    return float(subset.iloc[-1]) if not subset.empty else None
```

"On or before" has no floor. For a company whose price history stops —
suspended, delisted, or simply absent from the feed after some date —
every later fiscal year anchors to the same final close, however old.

### Measured over 33,864 yearly rows

| | days between `period_end_date` and the close selected |
|---|---|
| median | 0 |
| p95 | 2 |
| max | **6,644** |
| rows > 7 days | 402 of 26,338 |

The tail is not a long thin one, it is a small set of companies with many
years each:

```
FDR  FY2021   6,644 days   close of 2003-10-23
FDR  FY2020   6,279 days   close of 2003-10-23
FDR  FY2019   5,913 days   close of 2003-10-23
VTA  FY2025   4,761 days   close of 2012-12-18
CDR  FY2020   4,529 days   close of 2008-08-07
SGH  FY2024   4,231 days   close of 2012-11-29
```

FDR's 2021 metrics are computed from a price struck in 2003.

### Why this is bigger than the finding that produced it

`px` is the input to `market_cap`, and `market_cap` is the numerator or
the denominator of nearly every valuation figure this producer writes:

```
pe_ratio  pb_ratio  ps_ratio  ev_ebitda  ev_ebit  ev_revenue
earnings_yield  fcf_yield  graham_number  market_cap  p_fcf_ratio
```

So this is **not a Price/FCF defect**. Price/FCF is where it was seen.

### Status

**OPEN.** Not fixed in v11.2.86, deliberately: a floor on price age
changes every ratio in the table at once, which is a release of its own
with its own population to measure. v11.2.86 adds no new exposure — it
restores one column that inherits the same `px` as its eleven siblings.

The fix is a maximum age, not a tighter window: a company reporting in
June whose last trade was in May is normal and must still publish. The
threshold needs measuring against the distribution above, and a declined
row needs a reason the customer can see, which an ungoverned column
cannot carry (see the limitation recorded in finding 6b's repair).

---

## 19. The reporting currency is one value per company, applied to all history

Found 14 Nov 2026, from the review question *"confirm that the currency
comes from the financial statement being calculated."* It does not.

`staging_au.fundamentals` is `UNIQUE (asx_code)`. One row per company,
holding one `reporting_currency`, read by the loader from whichever of
`Income_Statement` / `Balance_Sheet` / `Cash_Flow` first carries a
`currency_symbol` **in the latest snapshot**. There is no per-period
currency anywhere in the source.

Both consumers therefore judge every historical fiscal year by the
company's current presentation currency:

- applicability gate 1b, for its eight ratios
- `yearly_compute`'s Price/FCF guard, from v11.2.86

A company that restated from AUD into USD has its pre-restatement years
suppressed although they were AUD — a coverage loss. A company that
restated **from** USD **into** AUD has its pre-restatement years
published although they were USD — a wrong number. The second direction
is the one that matters.

### Status

**OPEN, and not fixable from this source.** Recorded rather than
disguised: the fetch is documented to return a company-level,
latest-snapshot fact, and the producer's comment says it is applied to
every year. A per-row lookup against the same single-row table would
look per-period and would not be.

Closing it needs a per-period currency at ingestion — EODHD states
`currency_symbol` per financial section, and whether it varies by period
within a section has not been checked. That check is the next step and
has not been taken.

---

## 20. Price/FCF is stricter than its own peers on an unstated currency

The deliberate cost of the silence rule decided on 14 Nov 2026, recorded
so it is a known property and not a surprise.

From v11.2.86 `p_fcf_ratio` publishes only on a **stated AUD**.
`applicability.unit_gate` publishes on silence for the eight ratios it
covers. So one company-year can show a P/E, a P/B, a P/S and an
EV/EBITDA while showing no Price/FCF, for the identical reason.

**Measured: 1,261 yearly rows** — 18% of the 6,938 that were publishable
under the permissive rule. Roughly 13% of statement-bearing ASX
companies report in a foreign currency, so about 160 of those 1,261 were
wrong by an exchange rate, with nothing in the row to say so.

### Why it was resolved in this direction

The source contract is explicit — `add_reporting_currency.sql`: *"NULL is
meaningful and is NOT a default of 'AUD'"* — and the permissive producer
was reading it as one. Publishing a ratio asserts its unit; silence
establishes no unit. 1,261 rows of coverage is recoverable; 160 wrong
ratios are wrong.

The inconsistency runs in the **conservative** direction, and new code
does not join a known defect in order to look tidy.

### Status

**OPEN by construction.** Resolving it means applying the same rule in
`unit_gate`, whose eight ratios are governed model constituents:
changing them moves composite scores under a version name 13 finalised
runs reference. That needs **FACTOR_MODEL_V4** and is the same release
that must settle finding 17.

---

## Tracking

| # | Finding | Table | Status |
|---|---|---|---|
| 1 | Window names, clock anchoring, unadjusted basis | `market.period_metrics` | OPEN |
| 2 | No backend reader found | `market.short_interest` | OPEN — not confirmed unused |
| 3 | `DO NOTHING` blocks corrections | `market.capital_raises` | OPEN |
| 4a | `_bn` column holds THOUSANDS (display is correct; fix needs both ends) | snapshot family | CONFIRMED |
| 4b | Frontend comment says "millions", also wrong, contradicts its own formula | `IndexDetailContent.tsx:67` | CONFIRMED |
| 4c | Liquidity filter is twenty DOLLARS — smallest panel constituent A$2.7M | `market.mover_snapshots` | **CONFIRMED by effect** |
| 5 | `stock_count` 189/277 against nominal 200/300 | `market.index_snapshots` | OPEN — unexplained |
| 6a | Dead schema: `peg_ratio`, `beta_1y` never populated | `market.yearly_metrics` | CONFIRMED |
| 6b | Frozen values restamped today. **Measured 13 Nov: 580 universe rows (22.6%) serve a frozen `price_to_fcf`**, confirmed from both sides; all 7,656 carriers stamped on one date | `market.yearly_metrics` | **FIXED** (v11.2.85, deployed) — 64 columns emptied on conflict. `price_to_fcf` **restored under a producer in v11.2.86**, predicted to serve **438** rows against the 580 frozen ones, the gap being six measured decline populations |
| 6c | Census complete: 27 dead, 37 frozen | `market.yearly_metrics` | CONFIRMED |
| 6d | Frozen values produced by the SUPERSEDED `_avg` (window inversions prove it) | `market.yearly_metrics` | **CONFIRMED** |
| 7a | Dynamic write: 29 conditional columns keep prior values on re-run | `market.computed_metrics` | OPEN — structural fix needs no measurement |
| 7b | 103 of 147 columns dead (all zero); covering index includes two | `market.computed_metrics` | CONFIRMED |
| 8 | INCIDENT: census query OOM-killed PostgreSQL; .sql files removed, guarded script added | inventory tooling | CLOSED |
| 9 | Half assigned by row position. 5.7% of company-years, but only **10 companies serve a mis-paired value today**; 770 of 2,567 unverified | `market.halfyearly_metrics` | MEASURED — exposure far smaller than the historical rate |
| 10 | Insufficient history written as FALSE, not NULL | `market.weekly_metrics` | **FIXED** — masked at source; none of the four reached the customer |
| 11 | Ten columns no statement writes. Nine remain empty; `price_to_52w_high` was FROZEN on 2,290 of 2,566 rows (91.1% wrong by >0.01, median error 0.10) and is **FIXED** | `screener.universe` | **PARTIALLY CLOSED** — ratio repaired, nine columns still unwritten |
| 12 | Unknown market cap written as six measured falses; 642 of 2,567 rows (25%) were invisible to every tier filter | `screener.universe` | **FIXED** — consumers read the label, `unknown` selectable, seven tiers reconcile to 2,567 |
| 13 | Not a governance gap but a **second producer**: a `dp52` lateral recomputed the 52-week extremes from raw, unadjusted `daily_prices` with no coverage rule, and four published columns derived from it while the extreme beside them came from the governed producer. The split basis made a stock at its 52-week high publish at a fraction of it | `screener.universe` | **FIXED** — lateral deleted, all four read `dm`; governance backstop deferred, awaiting the model-version decision |
| 14 | Dead `weekly_metrics` lateral in the publishing statement; no column reads it | `screener.universe` | CONFIRMED — wasteful, not wrong |
| 15 | Boolean columns written as pandas comparisons against NaN, so unknown was stored as a measured FALSE. Measured: **1,751 flag-rows** across five flags (547 each for `above_sma200`/`golden_cross`/`death_cross`), and the conflation was total — wherever a daily row existed and the input was absent, the flag was FALSE, no exceptions. **Measured: 611 instruments (23.8%) carry at least one**; 547 carry three or more, 507 exactly three. Corrects finding 10's claim that this table writes NULL | `market.daily_metrics` | **FIXED** — twelve signals masked; 6 mutants killed; production verification pending |
| 16 | `rsi_overbought`, `rsi_oversold`, `macd_bullish_cross`, `macd_bearish_cross` have no writer — NULL on every row, and two are registered screener filters. Census: **four working consumers all derive from `rsi_14` directly**, with three different overbought cutoffs (70, 75, 75). The presets named after these columns do not use them | `market.daily_metrics` | CONFIRMED — recommend **withdrawing** the columns, not writing them; a writer would be a fifth definition |
| 17 | `fcf_yield` is a free cash flow over an AUD market capitalisation, the same shape as the eight ratios applicability gate 1b suppresses for foreign reporters — and it is **not in `CROSS_CURRENCY`**. It is served today: a registered filter, a sort column, a CSV column, a company-detail field and a constituent of the factor model's Value signal, so the mismatch does not merely display, it moves a ranking | `screener.universe`, `market.yearly_metrics` | **CLOSED 19 Nov 2026 in v11.2.89.** 167 of 178 foreign-reporter rows publish it, 78 scored; control holds. **FACTOR_MODEL_V4 declared in v11.2.88**: `V4 = V3 | {fcf_yield}`, governed (not merely gated, since it is served and needs a sidecar reason), with the currency ruleset now version-keyed so V3 runs keep V3's rules. `LATEST_MODEL_VERSION` is still V3, so nothing changes yet. Activated in v11.2.89 and production-verified against a pre-flip expectation: deployed digest = intended candidate, **publishing run 60 attributed to FACTOR_MODEL_V4**, input aggregate equal to the capture, population 2,120 = 2,120 with 0 added and 0 removed, **0 rows differing**, **0 of 720 null `fcf_yield` rows without a sidecar reason**, and **runs 1-59 byte-identical** so V1-V3 contracts were not rewritten. The flip surfaced three prerequisites first: the company page rendered `fcf_yield` twice with no `field:` (167 suppressed rows would have shown an unexplained dash), the generated STM evidence was stale at 80 governed metrics, and the canonical driver refused until its independent `EXPECTED_MODEL`/`EXPECTED_GOVERNED` pins were re-confirmed |
| 18 | `price_at` is "last close on or before period_end" with **no floor**, so a company whose price history stops anchors every later fiscal year to the same old close. Measured over 33,864 rows: median 0 days, p95 2, **max 6,644** — FDR's FY2021 metrics come from a close struck 2003-10-23; 402 of 26,338 rows more than 7 days stale. `px` feeds `market_cap`, so this reaches `pe_ratio`, `pb_ratio`, `ps_ratio`, `ev_*`, `earnings_yield`, `fcf_yield`, `graham_number` — **not** just Price/FCF | `market.yearly_metrics`, `screener.universe` | **CLOSED 17 Nov 2026 in v11.2.87.** One bound at the point `px` is derived now governs all **fifteen** anchor-dependent columns (the set DERIVED differentially, not read off the source: reading gave eleven). Production verified against a pre-deployment snapshot: deployed digest = intended candidate, publishing run 58 schema 2, artifact/run/live aggregates equal three ways, population 33,864 = 33,864 with 0 added and 0 removed, **all 15 columns cleared on all 402 stale rows**, **0 of 33,462 eligible rows moved**, 0 risk metrics moved. Altman is withheld on a REJECTED anchor and keeps its book-equity fallback on an ABSENT one. Price/FCF was bounded first in v11.2.86 — measured cost 0 rows at every threshold from 7d to 730d, so the guard protects subsequent runs rather than today's rows. The siblings stay unbounded; a floor for all of them is its own release |
| 19 | The reporting currency is **one value per company**, read from the latest snapshot, and applied to every historical fiscal year — by gate 1b for its eight ratios and by Price/FCF from v11.2.86. A company that restated **from** USD **into** AUD has its pre-restatement years published although they were USD | `staging_au.fundamentals` | **OPEN, not fixable from this source** — needs a per-period currency at ingestion; whether EODHD's `currency_symbol` varies by period is unchecked |
| 20 | Price/FCF is stricter than its own peers on an unstated currency: from v11.2.86 it requires a stated AUD while `unit_gate` publishes on silence, so **1,261 yearly rows** show a P/E and no Price/FCF for the identical reason. Deliberate and conservative — the source contract says NULL is not AUD, and ~160 of those rows were wrong by an exchange rate | `screener.universe`, `market.yearly_metrics` | **OPEN by construction** — resolving it means changing `unit_gate`'s governed constituents, i.e. FACTOR_MODEL_V4, with finding 17 |
