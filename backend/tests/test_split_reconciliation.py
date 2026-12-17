"""
A recorded split is not an explanation until it reconciles
==========================================================
Until v11.2.58 a split record suppressed the discontinuity detector merely by
existing: any step within SPLIT_WINDOW_DAYS of one was marked explained, and
nobody checked that the ratio accounted for it.

MPP showed the cost. A 1-for-40 was on record, so the detector stayed silent.
The price went from 0.0011 to 1.7200 across the event -- a factor of 1,564.
The ratio explained 40 of it. The other 39x became a +2150% one-year return
on a collapsed company, sitting at the top of "best 1-year return", which is
the column customers screen on. The whole v11.2.52-55 withholding mechanism
was in place and running, and it withheld nothing, because the thing it
trusts to decide was the thing that was wrong.

The cases below are the REAL population, measured against production on
27 Oct 2026, not invented ones. That matters: the first threshold I proposed
(10%) would have classified routine micro-cap volatility as corruption and
withheld hundreds of correct returns. Testing against the actual distribution
is what showed the band had to be a factor of two.
"""

import sys
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from compute.engine.split_adjustment import (                  # noqa: E402
    reconcile_splits, unexplained_discontinuities, _is_flat,
    withhold_contaminated_metrics, apply_split_adjustment,
    RECONCILE_BAND, IMMATERIAL_FACTOR, DISCONTINUITY,
)

START = date(2025, 1, 1)


def _series(before_close: float, after_close: float, split_day: int = 300,
            n: int = 600) -> pd.DataFrame:
    """A flat series at `before_close` that steps to `after_close`.

    Flat on purpose: any movement would be a second effect confounding the
    one under test. The step lands on `split_day`.
    """
    dates = [START + timedelta(days=i) for i in range(n)]
    close = np.where(np.arange(n) < split_day, before_close, after_close)
    return pd.DataFrame({
        "date": pd.to_datetime(dates),
        "open": close, "high": close, "low": close, "close": close,
        # adj_close equal to close: the provider shows no adjustment at all.
        # This is the case the old detector could not see.
        "adj_close": close,
        "volume": np.full(n, 1000.0),
    })


def _trading_series(before_close: float, after_close: float,
                    split_day: int = 300, n: int = 600) -> pd.DataFrame:
    """Like _series, but the price moves day to day.

    Needed because a FLAT series and a continuous one are different things.
    A still price shows no step because it never moved, not because a split
    was already applied to it, and `reconcile_splits` must be able to tell
    those apart.
    """
    df = _series(before_close, after_close, split_day, n)
    wobble = 1.0 + 0.25 * np.sin(np.arange(n) / 9.0)
    for col in ("open", "high", "low", "close", "adj_close"):
        df[col] = df[col].to_numpy() * wobble
    return df


def _split_on(df: pd.DataFrame, day: int = 300):
    return pd.Timestamp(df["date"].iloc[day]).date()


# ── The MPP case ────────────────────────────────────────────────────────────

def test_a_ratio_that_does_not_account_for_the_step_is_unreconciled():
    """MPP, with its real numbers."""
    df = _series(0.0011, 1.7200)
    splits = [(_split_on(df), 0.025)]           # 1-for-40
    adjustable, unreconciled, _ = reconcile_splits(df, splits)
    assert not adjustable, (
        "the 1-for-40 was accepted as an explanation for a 1,564x step")
    assert len(unreconciled) == 1, (
        "MPP's split reconciled; the +2150% return would be published again")


def test_the_mpp_case_withholds_the_year_of_returns():
    """The point of detecting it. Reaching the right verdict and then
    publishing the number anyway would be worthless."""
    df = _series(0.0011, 1.7200)
    splits = [(_split_on(df), 0.025)]
    adjustable, unreconciled, _ = reconcile_splits(df, splits)
    df["return_1y"] = 21.5
    df, withheld = withhold_contaminated_metrics(df, adjustable, unreconciled)
    assert withheld > 0, "nothing was withheld for an unreconciled split"
    # Every row for a year after the event must be blank.
    after = df.iloc[300:300 + 252]
    assert after["return_1y"].notna().sum() == 0, (
        "a return spanning the unreconciled event is still published")


def test_the_provider_series_shows_nothing():
    """Why the reconciliation had to be added rather than the threshold
    tuned.

    The pre-v11.2.60 detector read close/adjusted_close. MPP's provider
    series was self-consistent -- EODHD adjusted by 39 and the series moved
    by 1,564, so the RATIO never steps and there is nothing for that
    detector to find.

    Note what this test no longer claims. Since v11.2.60 the raw-price
    detector sits inside unexplained_discontinuities and would catch MPP's
    step on size alone, because 1,564x is far beyond 5x. Reconciliation
    still earns its place: it stops a wrong ratio being APPLIED, which the
    raw detector cannot do, and it catches mismatches far below 5x that the
    raw detector is deliberately blind to.
    """
    df = _series(0.0011, 1.7200)
    close = df["close"].astype(float)
    adj = df["adj_close"].astype(float)
    ratio = close / adj
    step = (ratio / ratio.shift(1) - 1.0).abs().fillna(0)
    assert float(step.max()) < DISCONTINUITY, (
        "adj_close steps in this fixture, so it does not reproduce the "
        "condition MPP was in and the test proves nothing")


# ── Clean data must not be corrupted ────────────────────────────────────────

def test_a_split_with_no_price_step_is_not_applied():
    """NTM has two 1-for-15 records six days apart. The series steps once.
    Applying both would multiply by 225 -- the repair creating a far larger
    error than the defect."""
    df = _trading_series(0.0030, 0.0030)        # trades, but no net step
    splits = [(_split_on(df), 0.066667)]
    adjustable, unreconciled, skipped = reconcile_splits(df, splits)
    assert not adjustable, (
        "a split was applied to a continuous series, creating a 15x "
        "discontinuity in clean data")
    assert len(skipped) == 1
    assert not unreconciled, (
        "a continuous series was withheld; there is nothing wrong with it")


def test_a_flat_series_is_not_evidence_of_continuity():
    """Stillness is the absence of evidence, not evidence of continuity.

    `reconcile_splits` reads `observed == 1.0` as "the split is already in
    this series". That inference is sound for a price that TRADED across the
    event and did not step. It is unsound for one that never moved at all,
    which cannot step whatever happened to the share count.

    v11.2.59 shipped this citing PGL and HXL. **That was a misdiagnosis and
    is retracted.** Both of their splits reconcile exactly, so neither is an
    instance of this case, and their 0.000000 returns were correct. This test
    asserts the property instead, over a fixture built to exercise it --
    which is the only honest footing it has, because no production case is
    currently known to reach this branch.
    """
    df = _series(0.0010, 0.0010)                # never moves, all year
    splits = [(_split_on(df), 0.066667)]        # a material 1-for-15
    adjustable, unreconciled, skipped = reconcile_splits(df, splits)
    assert not adjustable, "a flat series was adjusted"
    assert len(unreconciled) == 1, (
        "a split against an untraded series was skipped as already "
        "continuous; the return comes out as exactly 0.000000")
    assert not skipped


def test_an_immaterial_ratio_is_skipped_without_withholding():
    """Bonus issues and DRP adjustments sit at ratios like 1.0035. Nine
    stocks in the measured population were these. Withholding a year of
    returns over a 0.35% share-count change would be absurd."""
    df = _series(0.2850, 0.2825)
    splits = [(_split_on(df), 1.001114)]        # ELT, from production
    adjustable, unreconciled, skipped = reconcile_splits(df, splits)
    assert not unreconciled, "an immaterial ratio caused a withholding"
    assert len(skipped) == 1


def test_a_genuine_consolidation_still_adjusts():
    """The mechanism must keep working. KLV: 1-for-10, 0.075 -> 0.70."""
    df = _series(0.0750, 0.7000)
    splits = [(_split_on(df), 0.100000)]
    adjustable, unreconciled, _ = reconcile_splits(df, splits)
    assert len(adjustable) == 1, (
        "a correctly recorded consolidation was rejected; returns across it "
        "would be withheld instead of corrected")
    assert not unreconciled

    out = apply_split_adjustment(df, adjustable)
    # Pre-split prices restated into post-split terms: 0.075 x 10 = 0.75,
    # continuous with the 0.70 that followed.
    assert abs(float(out["close_adj"].iloc[0]) - 0.75) < 1e-9
    assert abs(float(out["close_adj"].iloc[-1]) - 0.70) < 1e-9


# ── The band is what the population demanded ────────────────────────────────

def test_ordinary_volatility_is_not_treated_as_corruption():
    """The first threshold I proposed was 10%, which would have called every
    one of these a fault. They are price movements around a consolidation,
    not data defects, and withholding them would remove correct returns from
    hundreds of stocks.

    Residuals taken from the 27 Oct 2026 production measurement.
    """
    # (ratio, residual) -> construct a step giving that residual.
    for ratio, residual in [(0.200000, 0.923),    # AUZ
                            (0.100000, 0.778),    # ENL
                            (0.050000, 1.150),    # EVR
                            (0.033333, 0.533)]:   # BUY
        before = 0.10
        after = before / ratio * residual
        df = _series(before, after)
        adjustable, unreconciled, _ = reconcile_splits(
            df, [(_split_on(df), ratio)])
        assert len(adjustable) == 1 and not unreconciled, (
            f"ratio={ratio} residual={residual} was called unreconciled; "
            f"this is ordinary movement across the event window")


def test_the_real_faults_are_caught():
    """Every anomaly beyond a factor of two in the measured population."""
    for code, ratio, residual in [("VTA", 0.025000, 0.0003),
                                  ("LIB", 0.050000, 0.033),
                                  ("G11", 0.100000, 0.090),
                                  ("RAP", 0.500000, 0.110),
                                  ("ROG", 1.250000, 2.500),
                                  ("CHM", 0.010000, 2.100)]:
        before = 0.10
        after = before / ratio * residual
        df = _series(before, after)
        adjustable, unreconciled, skipped = reconcile_splits(
            df, [(_split_on(df), ratio)])
        assert not adjustable, f"{code} was adjusted on a ratio that is wrong"
        assert len(unreconciled) == 1 or len(skipped) == 1, (
            f"{code} was neither withheld nor skipped")


def test_the_boundary_withholds_rather_than_guesses():
    """DTM sits at residual 0.481, just outside the band, and is withheld.

    That is the intended answer, not a casualty of a round number. At 0.48
    the stock either fell by half across the event or the ratio is wrong by
    half, and nothing in the data distinguishes them. The band cannot be
    widened to admit it without also admitting ROG at exactly 2.500, which
    is a real fault -- so the choice is which error to make at the margin,
    and withholding one correct return beats publishing one wrong one.
    """
    before = 0.10
    after = before / 0.066667 * 0.481
    df = _series(before, after)
    _, unreconciled, _ = reconcile_splits(df, [(_split_on(df), 0.066667)])
    assert len(unreconciled) == 1, (
        "the band was widened past the measured population; check that ROG "
        "at 2.500 is still caught before accepting this")


def test_the_band_is_symmetric_in_log_space():
    """A factor of two too large and a factor of two too small are the same
    error. An asymmetric band would catch consolidations and miss splits."""
    for residual in (RECONCILE_BAND * 1.01, 1.0 / (RECONCILE_BAND * 1.01)):
        before = 0.10
        after = before / 0.1 * residual
        df = _series(before, after)
        _, unreconciled, skipped = reconcile_splits(df, [(_split_on(df), 0.1)])
        assert len(unreconciled) == 1 or len(skipped) == 1, (
            f"residual {residual:.3g} was accepted as reconciling")


# ── The window, which is how MPP escaped the first measurement ──────────────

def test_the_step_may_sit_either_side_of_the_recorded_date():
    """MPP's price stepped on 2 March; the recorded split_date is 3 March.
    A reconciliation keyed to the exact date compares two post-event prices,
    finds no step, and concludes the series is continuous -- the one verdict
    that is certainly wrong."""
    df = _series(0.0011, 1.7200, split_day=300)
    # Record the split THREE days after the price actually moved.
    recorded = pd.Timestamp(df["date"].iloc[303]).date()
    _, unreconciled, _ = reconcile_splits(df, [(recorded, 0.025)])
    assert len(unreconciled) == 1, (
        "a split recorded a few days off the price step was not reconciled "
        "against it")


def test_an_event_outside_the_series_is_adjusted_not_withheld():
    """A split older than any price we hold cannot corrupt a window inside
    the series, and withholding for it would blank history for no reason."""
    df = _series(0.10, 0.10)
    ancient = date(1999, 1, 1)
    adjustable, unreconciled, _ = reconcile_splits(df, [(ancient, 0.1)])
    assert len(adjustable) == 1 and not unreconciled


def test_constants_are_what_the_population_showed():
    """Pinned so a later tweak is a deliberate act with this file to answer
    to, rather than a quiet adjustment that re-opens the defect."""
    assert RECONCILE_BAND == 2.0
    assert IMMATERIAL_FACTOR == 0.10


def test_one_event_recorded_twice_is_applied_once():
    """AMC, 11 Dec 2026. The defect, as the production data produced it.

    Amcor's 1-for-5 consolidation reached `market.splits` TWICE, because
    EODHD gave a different date in two snapshots and the table is keyed on
    (asx_code, split_date):

        2026-01-12  ratio 0.2   from AMC.AU_2026-08-30.json.gz
        2026-01-14  ratio 0.2   from AMC.AU_2026-04-28.json.gz

    There is one price step. Measured against the raw series both records
    straddle it (SPLIT_WINDOW_DAYS reaches either side), both reconcile, and
    both are applied: 0.2 x 0.2 = 0.04, a x25 restatement. The served 1-year
    return was -78.3% against an actual +8.5%.
    """
    df = _trading_series(12.24, 64.86, split_day=300)
    first = _split_on(df, 298)
    second = _split_on(df, 300)

    adjustable, unreconciled, skipped = reconcile_splits(
        df, [(first, 0.2), (second, 0.2)])

    assert len(adjustable) == 1, (
        f"{len(adjustable)} of the two records were applied. One event "
        f"recorded twice must be adjusted once, or the series is restated "
        f"by the square of the ratio: {adjustable}")
    assert len(skipped) == 1, (
        f"the duplicate was not skipped: adjustable={adjustable} "
        f"unreconciled={unreconciled} skipped={skipped}")
    assert not unreconciled, (
        "a duplicate record is not an unexplained discontinuity; withholding "
        "the windows would turn a correctable series into unknowns")


def test_the_duplicate_leaves_the_cumulative_factor_at_the_true_ratio():
    """The property that actually matters, asserted on the output.

    The test above counts verdicts; this one checks the number a return is
    computed from. x5 is right, x25 is the defect, and nothing between them
    is acceptable.
    """
    df = _trading_series(12.24, 64.86, split_day=300)
    splits = [(_split_on(df, 298), 0.2), (_split_on(df, 300), 0.2)]
    adjustable, _unrec, _skip = reconcile_splits(df, splits)

    out = apply_split_adjustment(df, [(d, r) for d, r, _ in adjustable])
    factor = float(out["adj_factor"].iloc[0])
    assert abs(factor - 5.0) < 0.01, (
        f"pre-split rows are restated by x{factor:.2f}; the consolidation "
        f"was 1-for-5 so it must be x5. x25 is the double-application that "
        f"produced -78.3% for AMC.")


def test_two_genuinely_separate_consolidations_both_apply():
    """The other outcome, so the fix cannot be 'ignore the second record'.

    A company really can consolidate twice. These are far apart and each has
    its own step, so each must be applied and the factors must compound.
    """
    n = 900
    dates = [START + timedelta(days=i) for i in range(n)]
    close = np.where(np.arange(n) < 300, 1.0,
                     np.where(np.arange(n) < 600, 5.0, 25.0))
    wobble = 1.0 + 0.1 * np.sin(np.arange(n) / 9.0)
    df = pd.DataFrame({
        "date": pd.to_datetime(dates),
        "open": close * wobble, "high": close * wobble,
        "low": close * wobble, "close": close * wobble,
        "adj_close": close * wobble, "volume": np.full(n, 1000.0),
    })
    splits = [(_split_on(df, 300), 0.2), (_split_on(df, 600), 0.2)]
    adjustable, unreconciled, skipped = reconcile_splits(df, splits)

    assert len(adjustable) == 2, (
        f"two real consolidations were not both applied "
        f"(adjustable={adjustable}, skipped={skipped}); sequential "
        f"reconciliation must not swallow a genuine second event")
    out = apply_split_adjustment(df, [(d, r) for d, r, _ in adjustable])
    factor = float(out["adj_factor"].iloc[0])
    assert abs(factor - 25.0) < 0.1, (
        f"the oldest rows are restated by x{factor:.2f}; two 1-for-5 "
        f"consolidations compound to x25")


def test_reconciliation_does_not_depend_on_the_caller_s_ordering():
    """The verdict must not depend on the order the caller supplies.

    Stated honestly: this passes with the sort removed, because both orders
    converge -- whichever duplicate is judged second sees a continuous series.
    So it does not today prove the sort is load-bearing, and the mutation
    that deletes the sort survives.

    It is kept as a property test rather than a mutation-killing one: if a
    later change makes the outcome order-sensitive, this is what notices.
    """
    df = _trading_series(12.24, 64.86, split_day=300)
    pair = [(_split_on(df, 298), 0.2), (_split_on(df, 300), 0.2)]

    forward = reconcile_splits(df, pair)
    reversed_ = reconcile_splits(df, list(reversed(pair)))
    assert len(forward[0]) == len(reversed_[0]) == 1, (
        f"the verdict changed with input order: forward={forward[0]} "
        f"reversed={reversed_[0]}")


# ── Where the adjustment lands: the effective date ──────────────────────────

def test_the_adjustment_lands_on_the_step_not_the_recorded_date():
    """AMC again, one layer down.

    v11.2.91 stopped the double adjustment, and AMC was still refused: the
    surviving record is dated 2026-01-12 while the price stepped on 01-14,
    so restating at 01-12 left the bars between in pre-event terms and a 5x
    step survived in the series we compute from. raw_price_discontinuities
    read that -- correctly -- as a corporate action nothing explains.
    """
    df = _trading_series(12.24, 64.86, split_day=300)
    recorded = _split_on(df, 298)          # two days before the step
    adjustable, unreconciled, _skipped = reconcile_splits(df, [(recorded, 0.2)])

    assert len(adjustable) == 1 and not unreconciled
    effective = adjustable[0][0]
    assert effective == _split_on(df, 300), (
        f"the adjustment is dated {effective}, the recorded date, rather "
        f"than {_split_on(df, 300)} where the price actually stepped. Rows "
        f"between the two stay in pre-event terms and the step survives.")


def test_no_step_survives_the_restatement():
    """The property the date exists to serve, asserted on the output.

    The test above checks a date; this checks that the series we compute
    from is actually continuous afterwards, which is what the detector
    looks at.
    """
    df = _trading_series(12.24, 64.86, split_day=300)
    splits = [(_split_on(df, 298), 0.2), (_split_on(df, 300), 0.2)]
    adjustable, unreconciled, _ = reconcile_splits(df, splits)
    out = apply_split_adjustment(df, [(d, r) for d, r, _ in adjustable])

    flags = unexplained_discontinuities(out, adjustable, unreconciled)
    assert not bool(flags.any()), (
        f"{int(flags.sum())} row(s) still read as an unexplained "
        f"discontinuity after restatement, so the windows are withheld "
        f"over an artefact of our own adjustment: "
        f"{[str(d.date()) for d in out.loc[flags, 'date'][:5]]}")


def test_a_date_with_no_reconciling_step_nearby_is_left_alone():
    """Snapping must not invent a date from noise.

    Only a nearby step that itself reconciles with the ratio is eligible.
    Where none does, the recorded date stands and the existing verdicts are
    unchanged -- otherwise the largest wobble in the window would be read as
    the corporate action.
    """
    df = _trading_series(10.0, 10.0, split_day=300)   # no step at all
    recorded = _split_on(df, 300)
    adjustable, unreconciled, skipped = reconcile_splits(df, [(recorded, 0.2)])
    for bucket in (adjustable, skipped, unreconciled):
        for d, _r, _x in bucket:
            assert d == recorded, (
                f"a split was re-dated to {d} although no nearby step "
                f"reconciles with its ratio; the recorded date must stand")


def _stepped(levels, n: int = 600) -> pd.DataFrame:
    """A series that holds each level until the next listed day.

    `levels` is [(day, close), ...]. Flat between the days on purpose: the
    only moves are the ones under test, so a snap cannot be credited to
    noise that happens to sit nearby.
    """
    dates = [START + timedelta(days=i) for i in range(n)]
    close = np.empty(n, dtype=float)
    cur = levels[0][1]
    nxt = 0
    for i in range(n):
        while nxt < len(levels) and levels[nxt][0] == i:
            cur = levels[nxt][1]
            nxt += 1
        close[i] = cur
    return pd.DataFrame({
        "date": pd.to_datetime(dates),
        "open": close, "high": close, "low": close, "close": close,
        "adj_close": close, "volume": np.full(n, 1000.0),
    })


def test_a_move_spread_over_several_days_does_not_move_the_date():
    """Eligibility, asserted where it can actually fail.

    The split reconciles on the boundary -- 12 to 60 is x5 across the window
    -- but no SINGLE day steps by anything close to 5: the move arrives as
    2x, 2x, 1.25x. Nothing reconciles, so the recorded date must stand.

    Without the eligibility band `_step_date` would pick whichever day came
    nearest and re-date the event to it, which is deriving the date of a
    corporate action from ordinary trading.
    """
    df = _stepped([(0, 12.0), (298, 24.0), (299, 48.0), (300, 60.0)])
    recorded = _split_on(df, 299)
    adjustable, unreconciled, _ = reconcile_splits(df, [(recorded, 0.2)])
    assert len(adjustable) == 1 and not unreconciled, (
        f"fixture no longer reaches the adjust branch, so it cannot test "
        f"snapping: adjustable={adjustable} unreconciled={unreconciled}")
    assert adjustable[0][0] == recorded, (
        f"the event was re-dated to {adjustable[0][0]} although no single "
        f"day's move reconciles with the ratio; the recorded date must stand")


def test_the_closest_reconciling_step_wins_not_the_furthest():
    """Selection, asserted where it can actually fail.

    Two days in the window both reconcile within RECONCILE_BAND -- x2.55 and
    x2.51 against an expected x5, residuals 0.51 and 0.50. The adjustment
    must land on the better match. Picking the worse one is still 'a
    reconciling step', so only a test with two candidates can tell the two
    rules apart.
    """
    df = _stepped([(0, 10.0), (298, 25.5), (299, 64.0)])
    recorded = _split_on(df, 299)
    adjustable, unreconciled, _ = reconcile_splits(df, [(recorded, 0.2)])
    assert len(adjustable) == 1 and not unreconciled, (
        f"fixture no longer reaches the adjust branch: {adjustable} "
        f"{unreconciled}")
    assert adjustable[0][0] == _split_on(df, 298), (
        f"the adjustment landed on {adjustable[0][0]}; day 298 (x2.55, "
        f"residual 0.51) is the closer match to the recorded ratio than "
        f"day 299 (x2.51, residual 0.50)")


if __name__ == "__main__":
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    failures = []
    for name, fn in tests:
        try:
            fn()
            print(f"  PASS  {name}")
        except AssertionError as e:
            failures.append(name)
            print(f"  FAIL  {name}  - {e}")
        except Exception as e:                                # noqa: BLE001
            failures.append(name)
            print(f"  ERROR {name}  - {type(e).__name__}: {e}")
    print(f"\n{len(tests) - len(failures)}/{len(tests)} passed")
    sys.exit(1 if failures else 0)


# ── Two records, one step: the AMC case ─────────────────────────────────────
