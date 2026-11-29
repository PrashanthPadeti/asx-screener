-- Migration 067: a market-cap total whose name states its unit
--
-- `total_market_cap_bn` holds THOUSANDS of AUD, not billions. Confirmed from
-- production on 30 November 2026:
--
--   /api/v1/market/dashboard   asx200.total_market_cap_bn = 3,295,171,655.1
--   /api/v1/market/sectors     Materials                  = 1,080,768,679.708
--
-- 3.3 billion billion is not a number about the ASX. Times 1,000 it is
-- A$3.30 trillion, which is the right order for the ASX 200. The producer
-- computes `SUM(market_cap) / 1000.0` and `screener.universe.market_cap` is
-- raw AUD (CBA = 278,727,622,656), so the `_bn` suffix is wrong by 1e6.
--
-- WHY A NEW COLUMN RATHER THAN A CORRECTED ONE
--
-- Changing what the existing column means would leave rows written before
-- today in thousands and rows written after in billions, in one column, with
-- nothing to tell them apart -- and every reader would have to know the
-- cutover date. A column whose unit depends on when the row was written is
-- worse than one whose name is wrong.
--
-- So the unit goes in the NAME, the history is converted once, and
-- `total_market_cap_bn` keeps being written for one release so that anything
-- reading the old field keeps working while consumers move over.
--
-- IDEMPOTENCE IS LOAD-BEARING HERE
--
-- `database/migrate.sh` runs every migration in the directory on every
-- invocation, so a bare `UPDATE ... * 1000` would multiply the same rows
-- again on the next run and keep doing it. The backfill is guarded on the new
-- column being NULL, which is true exactly once per row.

ALTER TABLE market.index_snapshots
    ADD COLUMN IF NOT EXISTS total_market_cap_aud NUMERIC(24,2);

ALTER TABLE market.sector_snapshots
    ADD COLUMN IF NOT EXISTS total_market_cap_aud NUMERIC(24,2);

-- Thousands -> dollars. `WHERE total_market_cap_aud IS NULL` is what makes a
-- re-run a no-op; do not relax it.
UPDATE market.index_snapshots
   SET total_market_cap_aud = total_market_cap_bn * 1000
 WHERE total_market_cap_aud IS NULL
   AND total_market_cap_bn IS NOT NULL;

UPDATE market.sector_snapshots
   SET total_market_cap_aud = total_market_cap_bn * 1000
 WHERE total_market_cap_aud IS NULL
   AND total_market_cap_bn IS NOT NULL;

COMMENT ON COLUMN market.index_snapshots.total_market_cap_aud IS
    'Total market capitalisation in whole AUD. Supersedes '
    'total_market_cap_bn, which holds THOUSANDS despite its name.';

COMMENT ON COLUMN market.sector_snapshots.total_market_cap_aud IS
    'Total market capitalisation in whole AUD. Supersedes '
    'total_market_cap_bn, which holds THOUSANDS despite its name.';

COMMENT ON COLUMN market.index_snapshots.total_market_cap_bn IS
    'DEPRECATED, and misnamed: holds THOUSANDS of AUD, not billions. Kept '
    'populated for one release so external readers do not break. Read '
    'total_market_cap_aud instead.';

COMMENT ON COLUMN market.sector_snapshots.total_market_cap_bn IS
    'DEPRECATED, and misnamed: holds THOUSANDS of AUD, not billions. Kept '
    'populated for one release so external readers do not break. Read '
    'total_market_cap_aud instead.';
