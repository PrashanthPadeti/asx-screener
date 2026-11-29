"""
Indices and ETF/Managed Funds endpoints.
Reads from market.indices, market.index_prices, market.funds, market.fund_prices.
"""
from collections import defaultdict
from fastapi import APIRouter, Depends, HTTPException, Query

from app.core.deps import require_plan
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import text

from app.db.session import get_db
from app.core.series_provenance import (
    HISTORY_REPAIRS, KNOWN_BAD_WINDOWS, SOURCE_CHANGES, UNVERIFIED_SERIES,
    containment_version,
    freshness_status, last_expected_session, market_now, suppress_if_stale,
    suppress_if_unverified)
from app.core.cache import cache_get, cache_set, make_key, STATIC_TTL
from app.schemas.indices_funds import (
    IndicesResponse, IndexPrice,
    FundsResponse, FundRow,
    IndexConstituentRow, IndexSectorBreakdown, IndexPrimaryETF, IndexDetailResponse,
)

# Premium data. These routes carried no authentication at all -- not a plan
# check, not even a login -- so ASX Indices, ETFs & Funds, Commodities and
# Global Markets were served to anyone who knew the URL. PlanGate hid the
# pages; it never protected the API behind them.
#
# Declared on the router rather than per-route so a future endpoint added to
# this file is covered by default. Every route here is premium.
router = APIRouter(dependencies=[Depends(require_plan("premium"))])

# ── Index hardcoded metadata ──────────────────────────────────────────────────


def present_index(code: str, values: dict) -> "IndexPrice":
    """Apply both containments, in order, then build the response object.

    Provenance first, staleness second: an unverified series has already had
    everything withheld and must not be relabelled "stale", which would
    understate it -- stale implies the figures were right when fresh.

    Extracted because inlining both calls produced a four-deep nest whose
    parentheses were wrong on the first attempt and unreadable on the second.
    """
    return IndexPrice(**suppress_if_stale(
        suppress_if_unverified(code, values), market_now()))


INDEX_META: dict[str, dict] = {
    "ASX20": {
        "display_name": "S&P/ASX 20",
        "description": (
            "The S&P/ASX 20 measures the performance of Australia's 20 largest companies "
            "by float-adjusted market capitalisation. It represents the blue-chip tier of "
            "the Australian equity market and is dominated by the major banks, miners, "
            "and diversified financial groups."
        ),
        "eligibility": (
            "Must be a constituent of the S&P/ASX 50. Ranked by float-adjusted market "
            "capitalisation. Must meet liquidity and public float requirements set by "
            "S&P Dow Jones Indices and reviewed quarterly."
        ),
        "methodology": (
            "Float-adjusted market capitalisation weighted. Individual stock weight capped "
            "at index rebalance. Reviewed and rebalanced quarterly by S&P Dow Jones Indices."
        ),
        "rebalance_freq": "Quarterly",
        "primary_etf": "ILC",
        "primary_etf_name": "iShares S&P/ASX 20 ETF",
        "primary_etf_mer": 0.0024,
        "market_coverage": "Top 20 companies — approximately 50% of ASX total market capitalisation",
    },
    "ASX50": {
        "display_name": "S&P/ASX 50",
        "description": (
            "Tracks the 50 largest ASX-listed companies by float-adjusted market "
            "capitalisation. A broad large-cap benchmark often used by institutional "
            "investors seeking exposure to Australia's leading companies across all sectors."
        ),
        "eligibility": (
            "Must be in the S&P/ASX 100. Ranked by float-adjusted market capitalisation. "
            "Companies must meet minimum float and liquidity thresholds as defined by "
            "S&P Dow Jones Indices."
        ),
        "methodology": "Float-adjusted market capitalisation weighted, quarterly rebalance.",
        "rebalance_freq": "Quarterly",
        "primary_etf": "SFY",
        "primary_etf_name": "SPDR S&P/ASX 50 Fund",
        "primary_etf_mer": 0.0029,
        "market_coverage": "Top 50 companies — approximately 65% of ASX total market capitalisation",
    },
    "ASX100": {
        "display_name": "S&P/ASX 100",
        "description": (
            "Covers the 100 largest ASX-listed companies. Widely used as a mid-to-large "
            "cap benchmark and the investable universe for many active Australian equity "
            "managers. Provides significantly broader exposure than the ASX 50."
        ),
        "eligibility": (
            "Must be a constituent of the S&P/ASX 200. Ranked by float-adjusted market "
            "capitalisation within the top 100. Quarterly review by S&P Dow Jones Indices."
        ),
        "methodology": "Float-adjusted market capitalisation weighted, quarterly rebalance.",
        "rebalance_freq": "Quarterly",
        "primary_etf": "IOO",
        "primary_etf_name": "iShares S&P/ASX 100 ETF",
        "primary_etf_mer": 0.0024,
        "market_coverage": "Top 100 companies — approximately 80% of ASX total market capitalisation",
    },
    "ASX200": {
        "display_name": "S&P/ASX 200",
        "description": (
            "Australia's primary institutional investable benchmark. Covers approximately "
            "200 large and mid-cap companies representing roughly 80% of Australian equity "
            "market capitalisation. Widely used as the performance benchmark for Australian "
            "equity funds and the basis for most index products."
        ),
        "eligibility": (
            "Australian-domiciled companies listed on the ASX meeting float-adjusted market "
            "capitalisation and annual traded value thresholds set by S&P Dow Jones Indices. "
            "Constituents must meet minimum float (≥30%) and liquidity requirements. "
            "Reviewed and rebalanced quarterly in March, June, September, and December."
        ),
        "methodology": (
            "Float-adjusted market capitalisation weighted. No individual stock weight cap "
            "for standard index. Rebalanced quarterly. Total return variant (AXJO) includes "
            "reinvested dividends."
        ),
        "rebalance_freq": "Quarterly",
        "primary_etf": "STW",
        "primary_etf_name": "SPDR S&P/ASX 200 Fund",
        "primary_etf_mer": 0.0013,
        "market_coverage": "~200 companies — approximately 80% of ASX total market capitalisation",
    },
    "ASX300": {
        "display_name": "S&P/ASX 300",
        "description": (
            "Extends the ASX 200 to include the next 100 smaller companies, providing "
            "exposure to Australia's small and mid-cap segment. Used by managers seeking "
            "broader Australian equity exposure beyond the large-cap universe."
        ),
        "eligibility": (
            "Australian-domiciled companies meeting S&P Dow Jones float-adjusted market "
            "capitalisation and liquidity thresholds, ranked within the top 300. "
            "The additional ~100 constituents beyond the ASX 200 are typically smaller, "
            "less liquid companies. Reviewed quarterly."
        ),
        "methodology": "Float-adjusted market capitalisation weighted, quarterly rebalance.",
        "rebalance_freq": "Quarterly",
        "primary_etf": "VAS",
        "primary_etf_name": "Vanguard Australian Shares ETF",
        "primary_etf_mer": 0.0007,
        "market_coverage": "~300 companies — approximately 85% of ASX total market capitalisation",
    },
    "AXJO": {
        "display_name": "S&P/ASX 200 Accumulation (unavailable)",
        "description": (
            "This series is currently unavailable. It was previously populated from the "
            "price-only S&P/ASX 200 series while being presented as a total return index, "
            "so its stored figures do not reflect dividend reinvestment and must not be "
            "used as an accumulation benchmark. Figures are withheld until a source is "
            "verified for return type, currency, dividend treatment and date coverage."
        ),
        "eligibility": "Identical constituents to the S&P/ASX 200 index.",
        "methodology": (
            "Float-adjusted market capitalisation weighted with gross dividends reinvested "
            "on ex-dividend date. Used as the standard performance benchmark for Australian "
            "equity funds, as it captures the full return including the franking-enhanced "
            "dividend income that characterises Australian equities."
        ),
        "rebalance_freq": "Quarterly",
        "primary_etf": "STW",
        "primary_etf_name": "SPDR S&P/ASX 200 Fund",
        "primary_etf_mer": 0.0013,
        "market_coverage": "Same universe as ASX 200 — total return (accumulation) basis",
    },
    "AXFJ": {
        "display_name": "S&P/ASX 200 Financials",
        "description": (
            "Measures the performance of ASX 200 companies classified in the GICS Financials "
            "sector. Includes the major banks (CBA, NAB, ANZ, WBC), diversified financial "
            "companies, insurance groups (QBE, IAG, SUN), REITs, and investment platforms. "
            "The largest sector within the ASX 200 by market capitalisation."
        ),
        "eligibility": (
            "Must be a constituent of the S&P/ASX 200 and classified in GICS Sector 40 "
            "(Financials) by S&P Dow Jones Indices. GICS classification is reviewed annually."
        ),
        "methodology": "Float-adjusted market capitalisation weighted within the Financials sector.",
        "rebalance_freq": "Quarterly",
        "primary_etf": "OZF",
        "primary_etf_name": "BetaShares S&P/ASX 200 Financials Sector ETF",
        "primary_etf_mer": 0.0034,
        "market_coverage": "ASX 200 Financials sector — approximately 28–32% of ASX 200 by weight",
    },
    "AXMJ": {
        "display_name": "S&P/ASX 200 Materials",
        "description": (
            "Tracks ASX 200 companies in the GICS Materials sector, covering diversified "
            "miners (BHP, RIO, South32), gold miners (Newmont, Evolution), steel producers, "
            "chemicals, and packaging companies. Australia's largest and most globally "
            "significant sector, driven by commodity price cycles."
        ),
        "eligibility": (
            "Must be a constituent of the S&P/ASX 200 and classified in GICS Sector 15 "
            "(Materials) by S&P Dow Jones Indices."
        ),
        "methodology": "Float-adjusted market capitalisation weighted within the Materials sector.",
        "rebalance_freq": "Quarterly",
        "primary_etf": "OZR",
        "primary_etf_name": "BetaShares S&P/ASX 200 Resources Sector ETF",
        "primary_etf_mer": 0.0034,
        "market_coverage": "ASX 200 Materials sector — approximately 18–22% of ASX 200 by weight",
    },
    "AXEJ": {
        "display_name": "S&P/ASX 200 Energy",
        "description": (
            "Measures performance of ASX 200 companies in the GICS Energy sector, including "
            "oil and gas producers (Woodside, Santos, Beach Energy), LNG projects, and energy "
            "equipment and services companies. A relatively small but highly cyclical sector "
            "sensitive to global oil and gas prices."
        ),
        "eligibility": (
            "Must be a constituent of the S&P/ASX 200 and classified in GICS Sector 10 "
            "(Energy) by S&P Dow Jones Indices."
        ),
        "methodology": "Float-adjusted market capitalisation weighted within the Energy sector.",
        "rebalance_freq": "Quarterly",
        "primary_etf": None,
        "primary_etf_name": None,
        "primary_etf_mer": None,
        "market_coverage": "ASX 200 Energy sector — approximately 3–6% of ASX 200 by weight",
    },
    "AXHJ": {
        "display_name": "S&P/ASX 200 Health Care",
        "description": (
            "Tracks ASX 200 companies classified in the GICS Health Care sector. Dominated "
            "by CSL Limited (plasma therapies and vaccines), complemented by Cochlear "
            "(hearing implants), Resmed (sleep apnea devices), Sonic Healthcare (pathology), "
            "and a range of biotech, pharmaceutical, and aged care companies."
        ),
        "eligibility": (
            "Must be a constituent of the S&P/ASX 200 and classified in GICS Sector 35 "
            "(Health Care) by S&P Dow Jones Indices."
        ),
        "methodology": "Float-adjusted market capitalisation weighted within the Health Care sector.",
        "rebalance_freq": "Quarterly",
        "primary_etf": "OZH",
        "primary_etf_name": "BetaShares S&P/ASX 200 Health Care Sector ETF",
        "primary_etf_mer": 0.0034,
        "market_coverage": "ASX 200 Health Care sector — approximately 9–12% of ASX 200 by weight",
    },
}

# Map index_code → screener.universe boolean flag
INDEX_UNIVERSE_FLAG: dict[str, str | None] = {
    "ASX20":  20,
    "ASX50":  50,
    "ASX100": 100,
    "ASX200": 200,
    "ASX300": 300,
    "AXJO":   200,  # accumulation index, same constituents as ASX200
    "AXFJ":   None,
    "AXMJ":   None,
    "AXEJ":   None,
    "AXHJ":   None,
}

# Sector names used in screener.universe for sector indices
INDEX_GICS_SECTOR: dict[str, str] = {
    "AXFJ": "Financials",
    "AXMJ": "Materials",
    "AXEJ": "Energy",
    "AXHJ": "Health Care",
}


# Maps index_tracked text (as stored in market.funds) → top-N limit
# Strip trailing " Index" / " index" before lookup
INDEX_NAME_TO_LIMIT: dict[str, int] = {
    "s&p/asx 20":   20,
    "s&p/asx 50":   50,
    "s&p/asx 100":  100,
    "s&p/asx 200":  200,
    "s&p/asx 300":  300,
    "asx 20":       20,
    "asx 50":       50,
    "asx 100":      100,
    "asx 200":      200,
    "asx 300":      300,
    "asx20":        20,
    "asx50":        50,
    "asx100":       100,
    "asx200":       200,
    "asx300":       300,
    # MSCI / global indices — approximate top-N from universe
    "msci world ex-australia": 300,
    "msci world":              300,
    "msci emerging markets":   200,
    "ftse 100":                100,
    "s&p 500":                 300,
}

INDEX_NAME_TO_SECTOR: dict[str, str] = {
    "s&p/asx 200 financials":  "Financials",
    "s&p/asx 200 materials":   "Materials",
    "s&p/asx 200 energy":      "Energy",
    "s&p/asx 200 health care": "Health Care",
}


# ── Indices list ──────────────────────────────────────────────────────────────

@router.get("/indices", response_model=IndicesResponse)
async def get_indices(db: AsyncSession = Depends(get_db)):
    """Latest daily performance for all active ASX indices."""
    # Keyed by the containment digest: a cached pre-containment response
    # would otherwise keep serving withheld figures for the full hour TTL.
    # Keyed by the containment digest AND the expected session.
    #
    # The digest stops a cached pre-containment response serving withheld
    # figures for the full hour TTL. The session stops something subtler: a
    # response built at 17:30 is evaluated against yesterday's expected
    # session, and with a one-hour TTL it would keep asserting "current"
    # until 18:30 -- carrying a freshness verdict across the 18:00 cutoff
    # that re-decides it. Including the expected session means the cutoff
    # itself invalidates the key and forces re-evaluation.
    _key = make_key("indices", "list", containment_version(),
                    last_expected_session(market_now()).isoformat())
    cached = await cache_get(_key)
    if cached:
        return cached

    date_row = (await db.execute(text(
        "SELECT MAX(price_date) AS latest FROM market.index_prices WHERE index_code = 'ASX200'"
    ))).mappings().fetchone()
    as_of = date_row["latest"] if date_row and date_row["latest"] else None

    if as_of is None:
        date_row2 = (await db.execute(text(
            "SELECT MAX(price_date) AS latest FROM market.index_prices"
        ))).mappings().fetchone()
        as_of = date_row2["latest"] if date_row2 and date_row2["latest"] else None

    if as_of is None:
        meta_rows = (await db.execute(text(
            "SELECT index_code, display_name FROM market.indices WHERE is_active = TRUE ORDER BY index_code"
        ))).mappings().all()
        return IndicesResponse(
            indices=[IndexPrice(index_code=r["index_code"], display_name=r["display_name"]) for r in meta_rows],
            as_of=None,
        )

    rows = (await db.execute(text("""
        SELECT
            i.index_code, i.display_name,
            p.price_date::text AS price_date,
            p.close_price, p.return_1d, p.return_1w, p.return_1m,
            p.return_3m, p.return_6m, p.return_1y, p.return_ytd,
            p.high_52w, p.low_52w
        FROM market.indices i
        LEFT JOIN LATERAL (
            SELECT * FROM market.index_prices
            WHERE index_code = i.index_code
            ORDER BY price_date DESC LIMIT 1
        ) p ON TRUE
        WHERE i.is_active = TRUE
        ORDER BY
            CASE i.index_code
                WHEN 'ASX200' THEN 1 WHEN 'ASX300' THEN 2 WHEN 'ASX100' THEN 3
                WHEN 'ASX50'  THEN 4 WHEN 'ASX20'  THEN 5 WHEN 'AXJO'   THEN 6
                ELSE 99
            END
    """))).mappings().all()

    def _f(v): return float(v) if v is not None else None

    result = IndicesResponse(
        indices=[
            present_index(r["index_code"], dict(
                index_code=r["index_code"], display_name=r["display_name"],
                price_date=r["price_date"], close_price=_f(r["close_price"]),
                return_1d=_f(r["return_1d"]), return_1w=_f(r["return_1w"]),
                return_1m=_f(r["return_1m"]), return_3m=_f(r["return_3m"]),
                return_6m=_f(r["return_6m"]), return_1y=_f(r["return_1y"]),
                return_ytd=_f(r["return_ytd"]), high_52w=_f(r["high_52w"]),
                low_52w=_f(r["low_52w"]),
            ))
            for r in rows
        ],
        as_of=as_of.isoformat() if as_of else None,
    )
    await cache_set(_key, result.model_dump(), ttl=STATIC_TTL)
    return result


@router.get("/indices/{index_code}/history")
async def get_index_history(
    index_code: str,
    days: int = Query(365, ge=30, le=1825),
    db: AsyncSession = Depends(get_db),
):
    """Historical daily close prices for a specific index (up to 5 years)."""
    code_u = index_code.upper()
    if code_u in UNVERIFIED_SERIES:
        # An empty history, not the stored rows. The series' provenance is
        # unestablished, so returning its points would let a chart render
        # exactly the figures the list and detail endpoints withhold -- and a
        # chart is harder to caveat than a number. The rows remain in
        # market.index_prices for investigation.
        return {"index_code": code_u, "history": [],
                "data_status": UNVERIFIED_SERIES[code_u]}

    rows = (await db.execute(text("""
        SELECT price_date::text AS price_date, close_price, return_1d
        FROM market.index_prices
        WHERE index_code = :code
          AND price_date >= CURRENT_DATE - :days * INTERVAL '1 day'
        ORDER BY price_date ASC
    """), {"code": index_code.upper(), "days": days})).mappings().all()

    def _f(v): return float(v) if v is not None else None

    # A stale series' history is REAL historical data, so it is returned, not
    # withheld -- unlike an unverified series, whose points are withheld
    # above because they measure something other than what they claim. What
    # must not happen is a chart that looks current. The status lets the UI
    # say so; emptying the chart would destroy legitimate history.
    # Freshness comes from the series' LATEST price, not from the windowed
    # rows. Deriving it from `rows` meant that a series stale enough to fall
    # entirely outside the window reported no status at all -- so ASX100,
    # 95 sessions behind, read "current" on history while the list said
    # "stale". Absence of rows in a window is not absence of a freshness
    # problem; it is the strongest evidence of one.
    latest = (await db.execute(text("""
        SELECT max(price_date) AS d FROM market.index_prices
         WHERE index_code = :code
    """), {"code": code_u})).scalar()
    status = freshness_status(latest, market_now()) if latest else None

    return {
        "index_code": index_code.upper(),
        "data_status": status,
        # Named so the chart can break the line and say why, rather than
        # drawing an unbroken series across sessions that were never
        # recorded.
        "source_change": SOURCE_CHANGES.get(code_u),
        # A bounded stretch of this series is known to hold the wrong data.
        # Served figures are unaffected -- they are computed from the fetched
        # frame -- but the chart plots these rows, so it must say so.
        "known_bad_window": KNOWN_BAD_WINDOWS.get(code_u),
        # History that was restated, and when. A corrected series that says
        # nothing about having been corrected is indistinguishable from an
        # unstable one to anyone who saw the earlier numbers.
        "history_repair": HISTORY_REPAIRS.get(code_u),
        "history": [
            {"date": r["price_date"], "close": _f(r["close_price"]), "return_1d": _f(r["return_1d"])}
            for r in rows
        ],
    }


@router.get("/indices/{index_code}", response_model=IndexDetailResponse)
async def get_index_detail(index_code: str, db: AsyncSession = Depends(get_db)):
    """
    Comprehensive index detail: metadata, latest performance, constituents with
    estimated weights, sector breakdown.
    """
    code = index_code.upper()
    meta = INDEX_META.get(code)
    if not meta:
        raise HTTPException(status_code=404, detail=f"Index '{code}' not found")

    def _f(v): return float(v) if v is not None else None

    # Latest price snapshot
    price_row = (await db.execute(text("""
        SELECT close_price, return_1d, return_1w, return_1m, return_3m,
               return_6m, return_1y, return_ytd, high_52w, low_52w,
               price_date::text AS price_date
        FROM market.index_prices
        WHERE index_code = :code
        ORDER BY price_date DESC LIMIT 1
    """), {"code": code})).mappings().fetchone()

    # Constituents — use top-N by market cap (flags unreliable)
    limit_n = INDEX_UNIVERSE_FLAG.get(code)
    sector_name = INDEX_GICS_SECTOR.get(code)
    if limit_n:
        constituent_rows = (await db.execute(text("""
            SELECT u.asx_code, COALESCE(c.company_name, u.asx_code) AS company_name,
                   u.sector, u.market_cap, u.price,
                   u.return_1w AS return_1d, u.return_1y, u.pe_ratio, u.dividend_yield, u.franking_pct
            FROM screener.universe u
            LEFT JOIN LATERAL (SELECT company_name FROM market.companies_current WHERE asx_code = u.asx_code LIMIT 1) c ON TRUE
            WHERE u.price IS NOT NULL AND u.market_cap IS NOT NULL
            ORDER BY u.market_cap DESC NULLS LAST
            LIMIT :n
        """), {"n": limit_n})).mappings().all()
    elif sector_name:
        constituent_rows = (await db.execute(text("""
            SELECT u.asx_code, COALESCE(c.company_name, u.asx_code) AS company_name,
                   u.sector, u.market_cap, u.price,
                   u.return_1w AS return_1d, u.return_1y, u.pe_ratio, u.dividend_yield, u.franking_pct
            FROM screener.universe u
            LEFT JOIN LATERAL (SELECT company_name FROM market.companies_current WHERE asx_code = u.asx_code LIMIT 1) c ON TRUE
            WHERE u.price IS NOT NULL AND u.sector = :sector
            ORDER BY u.market_cap DESC NULLS LAST
            LIMIT 50
        """), {"sector": sector_name})).mappings().all()
    else:
        constituent_rows = []

    total_mcap = sum(float(r["market_cap"]) for r in constituent_rows if r["market_cap"])

    constituents: list[IndexConstituentRow] = []
    for r in constituent_rows:
        mc = _f(r["market_cap"])
        weight = round(mc / total_mcap * 100, 4) if total_mcap and mc else None
        constituents.append(IndexConstituentRow(
            asx_code=r["asx_code"],
            company_name=r["company_name"],
            sector=r["sector"],
            market_cap=mc,
            weight_pct=weight,
            price=_f(r["price"]),
            return_1d=_f(r["return_1d"]),
            return_1y=_f(r["return_1y"]),
            pe_ratio=_f(r["pe_ratio"]),
            dividend_yield=_f(r["dividend_yield"]),
            franking_pct=_f(r["franking_pct"]),
        ))

    # Sector breakdown
    sector_map: dict[str, dict] = defaultdict(lambda: {"count": 0, "market_cap_bn": 0.0, "weight_pct": 0.0})
    for c in constituents:
        s = c.sector or "Other"
        sector_map[s]["count"] += 1
        sector_map[s]["market_cap_bn"] += (c.market_cap or 0) / 1000
        sector_map[s]["weight_pct"] += (c.weight_pct or 0)
    sector_breakdown = [
        IndexSectorBreakdown(sector=s, count=v["count"],
                             market_cap_bn=round(v["market_cap_bn"], 2),
                             weight_pct=round(v["weight_pct"], 2))
        for s, v in sorted(sector_map.items(), key=lambda x: -x[1]["weight_pct"])
    ]

    # Price snapshot
    price_obj = None
    if price_row and price_row["close_price"]:
        price_obj = present_index(code, dict(
            index_code=code, display_name=meta["display_name"],
            price_date=price_row["price_date"],
            close_price=_f(price_row["close_price"]),
            return_1d=_f(price_row["return_1d"]), return_1w=_f(price_row["return_1w"]),
            return_1m=_f(price_row["return_1m"]), return_3m=_f(price_row["return_3m"]),
            return_6m=_f(price_row["return_6m"]), return_1y=_f(price_row["return_1y"]),
            return_ytd=_f(price_row["return_ytd"]),
            high_52w=_f(price_row["high_52w"]), low_52w=_f(price_row["low_52w"]),
        ))

    etf_code = meta.get("primary_etf")
    etf_obj = IndexPrimaryETF(
        asx_code=etf_code,
        name=meta.get("primary_etf_name"),
        mer_pct=meta.get("primary_etf_mer"),
    ) if etf_code else None

    return IndexDetailResponse(
        index_code=code,
        display_name=meta["display_name"],
        description=meta.get("description"),
        eligibility=meta.get("eligibility"),
        methodology=meta.get("methodology"),
        rebalance_freq=meta.get("rebalance_freq"),
        market_coverage=meta.get("market_coverage"),
        primary_etf=etf_obj,
        price=price_obj,
        constituents=constituents,
        # `total_mcap` is a sum of raw-AUD constituent caps, so the AUD field
        # is the sum itself. The `_bn` field divided by 1,000 and called the
        # result billions, which made it thousands.
        total_market_cap_aud=round(total_mcap, 2) if total_mcap else None,
        total_market_cap_bn=round(total_mcap / 1000, 1) if total_mcap else None,
        constituent_count=len(constituents),
        sector_breakdown=sector_breakdown,
    )


# ── ETF / Managed Funds ───────────────────────────────────────────────────────

@router.get("/funds", response_model=FundsResponse)
async def get_funds(
    fund_type: str = Query(None, pattern="^(ETF|LIC|MANAGED)$"),
    asset_class: str = Query(None),
    sort: str = Query("funds_under_mgmt_bn", pattern="^(funds_under_mgmt_bn|return_1y|return_ytd|distribution_yield|mer_pct)$"),
    order: str = Query("desc", pattern="^(asc|desc)$"),
    limit: int = Query(50, ge=5, le=200),
    db: AsyncSession = Depends(get_db),
):
    """ETF and managed fund list with latest price data."""
    _key = make_key("funds", "list", fund_type or "all", asset_class or "all", sort, order, str(limit))
    cached = await cache_get(_key)
    if cached:
        return cached

    date_row = (await db.execute(text(
        "SELECT MAX(price_date) AS latest FROM market.fund_prices"
    ))).mappings().fetchone()
    as_of = date_row["latest"] if date_row else None

    where_clauses = ["f.is_active = TRUE"]
    params: dict = {"lim": limit}

    if fund_type:
        where_clauses.append("f.fund_type = :fund_type")
        params["fund_type"] = fund_type
    if asset_class:
        where_clauses.append("f.asset_class ILIKE :asset_class")
        params["asset_class"] = f"%{asset_class}%"

    where_sql = " AND ".join(where_clauses)
    order_dir = "DESC" if order == "desc" else "ASC"

    price_join = ""
    price_cols = ""
    if as_of:
        params["d"] = as_of
        price_join = "LEFT JOIN market.fund_prices p ON p.asx_code = f.asx_code AND p.price_date = :d"
        price_cols = """,
            p.price_date::text AS price_date, p.close_price,
            p.return_1d, p.return_1w, p.return_1m, p.return_1y, p.return_ytd,
            p.distribution_yield, p.nav_discount_pct, p.high_52w, p.low_52w"""

    sort_expr = f"p.{sort}" if as_of and sort not in ("mer_pct", "funds_under_mgmt_bn") else f"f.{sort}"

    sql = f"""
        SELECT
            f.asx_code, f.fund_name, f.fund_type, f.asset_class,
            f.index_tracked, f.fund_manager, f.mer_pct,
            f.funds_under_mgmt_bn, f.distribution_freq, f.is_hedged
            {price_cols}
        FROM market.funds f
        {price_join}
        WHERE {where_sql}
        ORDER BY {sort_expr} {order_dir} NULLS LAST
        LIMIT :lim
    """

    rows = (await db.execute(text(sql), params)).mappings().all()

    def _f(v): return float(v) if v is not None else None
    def _b(v): return bool(v) if v is not None else None

    result = FundsResponse(
        funds=[
            FundRow(
                asx_code=r["asx_code"], fund_name=r["fund_name"], fund_type=r["fund_type"],
                asset_class=r.get("asset_class"), index_tracked=r.get("index_tracked"),
                fund_manager=r.get("fund_manager"), mer_pct=_f(r.get("mer_pct")),
                funds_under_mgmt_bn=_f(r.get("funds_under_mgmt_bn")),
                distribution_freq=r.get("distribution_freq"), is_hedged=_b(r.get("is_hedged")),
                close_price=_f(r.get("close_price")), return_1d=_f(r.get("return_1d")),
                return_1w=_f(r.get("return_1w")), return_1m=_f(r.get("return_1m")),
                return_1y=_f(r.get("return_1y")), return_ytd=_f(r.get("return_ytd")),
                distribution_yield=_f(r.get("distribution_yield")),
                nav_discount_pct=_f(r.get("nav_discount_pct")),
                high_52w=_f(r.get("high_52w")), low_52w=_f(r.get("low_52w")),
                price_date=r.get("price_date"),
            )
            for r in rows
        ],
        total=len(rows),
        as_of=as_of.isoformat() if as_of else None,
    )
    await cache_set(_key, result.model_dump(), ttl=STATIC_TTL)
    return result


@router.get("/funds/{asx_code}/similar")
async def get_similar_funds(asx_code: str, db: AsyncSession = Depends(get_db)):
    """Return 5 funds in the same asset class."""
    code = asx_code.upper()
    fund = (await db.execute(text(
        "SELECT asset_class FROM market.funds WHERE asx_code = :code AND is_active = TRUE"
    ), {"code": code})).mappings().fetchone()

    if not fund:
        raise HTTPException(status_code=404, detail=f"Fund {code} not found")

    rows = (await db.execute(text("""
        SELECT f.asx_code, f.fund_name, f.fund_type, f.asset_class,
               f.index_tracked, f.fund_manager, f.mer_pct, f.funds_under_mgmt_bn,
               f.distribution_freq, f.is_hedged,
               p.close_price, p.return_1y, p.return_ytd, p.distribution_yield,
               p.nav_discount_pct, p.price_date::text AS price_date
        FROM market.funds f
        LEFT JOIN LATERAL (
            SELECT close_price, return_1y, return_ytd, distribution_yield,
                   nav_discount_pct, price_date
            FROM market.fund_prices
            WHERE asx_code = f.asx_code
            ORDER BY price_date DESC LIMIT 1
        ) p ON TRUE
        WHERE f.is_active = TRUE
          AND f.asset_class = :ac
          AND f.asx_code != :code
        ORDER BY f.funds_under_mgmt_bn DESC NULLS LAST
        LIMIT 5
    """), {"ac": fund["asset_class"], "code": code})).mappings().all()

    def _f(v): return float(v) if v is not None else None

    return {
        "similar": [
            FundRow(
                asx_code=r["asx_code"], fund_name=r["fund_name"], fund_type=r["fund_type"],
                asset_class=r.get("asset_class"), index_tracked=r.get("index_tracked"),
                fund_manager=r.get("fund_manager"), mer_pct=_f(r.get("mer_pct")),
                funds_under_mgmt_bn=_f(r.get("funds_under_mgmt_bn")),
                distribution_freq=r.get("distribution_freq"),
                close_price=_f(r.get("close_price")), return_1y=_f(r.get("return_1y")),
                return_ytd=_f(r.get("return_ytd")), distribution_yield=_f(r.get("distribution_yield")),
                nav_discount_pct=_f(r.get("nav_discount_pct")), price_date=r.get("price_date"),
            )
            for r in rows
        ]
    }


@router.get("/funds/{asx_code}")
async def get_fund_detail(
    asx_code: str,
    days: int = Query(365, ge=30, le=1825),
    db: AsyncSession = Depends(get_db),
):
    """Fund metadata + historical price data (default 1 year, up to 5 years)."""
    code = asx_code.upper()
    meta = (await db.execute(text("""
        SELECT asx_code, fund_name, fund_type, asset_class, index_tracked,
               fund_manager, mer_pct, funds_under_mgmt_bn,
               distribution_freq, is_hedged, inception_date::text AS inception_date, asx_url
        FROM market.funds
        WHERE asx_code = :code AND is_active = TRUE
    """), {"code": code})).mappings().fetchone()

    if not meta:
        raise HTTPException(status_code=404, detail=f"Fund {code} not found")

    hist = (await db.execute(text("""
        SELECT price_date::text AS price_date, close_price, return_1d,
               distribution_yield, nav_discount_pct, nav
        FROM market.fund_prices
        WHERE asx_code = :code
          AND price_date >= CURRENT_DATE - :days * INTERVAL '1 day'
        ORDER BY price_date ASC
    """), {"code": code, "days": days})).mappings().all()

    # Latest snapshot for key metrics
    latest = (await db.execute(text("""
        SELECT close_price, return_1d, return_1w, return_1m, return_1y,
               return_ytd, return_3y_pa, return_5y_pa,
               distribution_yield, nav_discount_pct, high_52w, low_52w,
               price_date::text AS price_date
        FROM market.fund_prices
        WHERE asx_code = :code
        ORDER BY price_date DESC LIMIT 1
    """), {"code": code})).mappings().fetchone()

    def _f(v): return float(v) if v is not None else None

    return {
        "asx_code":            meta["asx_code"],
        "fund_name":           meta["fund_name"],
        "fund_type":           meta["fund_type"],
        "asset_class":         meta["asset_class"],
        "index_tracked":       meta["index_tracked"],
        "fund_manager":        meta["fund_manager"],
        "mer_pct":             _f(meta["mer_pct"]),
        "funds_under_mgmt_bn": _f(meta["funds_under_mgmt_bn"]),
        "distribution_freq":   meta["distribution_freq"],
        "is_hedged":           meta["is_hedged"],
        "inception_date":      meta["inception_date"],
        "asx_url":             meta["asx_url"],
        "latest": {
            "price_date":          latest["price_date"] if latest else None,
            "close_price":         _f(latest["close_price"]) if latest else None,
            "return_1d":           _f(latest["return_1d"]) if latest else None,
            "return_1w":           _f(latest["return_1w"]) if latest else None,
            "return_1m":           _f(latest["return_1m"]) if latest else None,
            "return_1y":           _f(latest["return_1y"]) if latest else None,
            "return_ytd":          _f(latest["return_ytd"]) if latest else None,
            "return_3y_pa":        _f(latest["return_3y_pa"]) if latest else None,
            "return_5y_pa":        _f(latest["return_5y_pa"]) if latest else None,
            "distribution_yield":  _f(latest["distribution_yield"]) if latest else None,
            "nav_discount_pct":    _f(latest["nav_discount_pct"]) if latest else None,
            "high_52w":            _f(latest["high_52w"]) if latest else None,
            "low_52w":             _f(latest["low_52w"]) if latest else None,
        } if latest else None,
        "history": [
            {
                "date":              r["price_date"],
                "close":             _f(r["close_price"]),
                "return_1d":         _f(r["return_1d"]),
                "distribution_yield": _f(r["distribution_yield"]),
                "nav_discount_pct":  _f(r["nav_discount_pct"]),
            }
            for r in hist
        ],
    }


@router.get("/funds/{asx_code}/constituents")
async def get_fund_constituents(asx_code: str, db: AsyncSession = Depends(get_db)):
    """
    Returns the constituent stocks for a fund by mapping its index_tracked
    field to screener.universe flag columns.
    """
    code = asx_code.upper()
    fund_row = (await db.execute(text(
        "SELECT index_tracked FROM market.funds WHERE asx_code = :code AND is_active = TRUE"
    ), {"code": code})).mappings().fetchone()

    if not fund_row or not fund_row["index_tracked"]:
        return {"asx_code": code, "constituents": [], "source": None}

    # Strip trailing " Index" / " index" then normalise to lowercase for lookup
    raw_name = (fund_row["index_tracked"] or "").strip()
    normalised = raw_name.lower()
    for suffix in (" index", " accumulation index", " total return index"):
        if normalised.endswith(suffix):
            normalised = normalised[: -len(suffix)].strip()
            break

    limit_n = INDEX_NAME_TO_LIMIT.get(normalised)
    sector_name = INDEX_NAME_TO_SECTOR.get(normalised)

    def _f(v): return float(v) if v is not None else None

    if limit_n:
        rows = (await db.execute(text("""
            SELECT u.asx_code, COALESCE(c.company_name, u.asx_code) AS company_name,
                   u.sector, u.market_cap, u.price,
                   u.return_1w AS return_1d, u.return_1y,
                   u.pe_ratio, u.dividend_yield, u.franking_pct
            FROM screener.universe u
            LEFT JOIN LATERAL (SELECT company_name FROM market.companies_current WHERE asx_code = u.asx_code LIMIT 1) c ON TRUE
            WHERE u.price IS NOT NULL AND u.market_cap IS NOT NULL
            ORDER BY u.market_cap DESC NULLS LAST
            LIMIT :n
        """), {"n": limit_n})).mappings().all()
    elif sector_name:
        rows = (await db.execute(text("""
            SELECT u.asx_code, COALESCE(c.company_name, u.asx_code) AS company_name,
                   u.sector, u.market_cap, u.price,
                   u.return_1w AS return_1d, u.return_1y,
                   u.pe_ratio, u.dividend_yield, u.franking_pct
            FROM screener.universe u
            LEFT JOIN LATERAL (SELECT company_name FROM market.companies_current WHERE asx_code = u.asx_code LIMIT 1) c ON TRUE
            WHERE u.price IS NOT NULL AND u.sector = :sector
            ORDER BY u.market_cap DESC NULLS LAST
            LIMIT 50
        """), {"sector": sector_name})).mappings().all()
    else:
        return {"asx_code": code, "constituents": [], "source": raw_name}

    total_mcap = sum(float(r["market_cap"]) for r in rows if r["market_cap"])
    constituents = []
    for r in rows:
        mc = _f(r["market_cap"])
        weight = round(mc / total_mcap * 100, 4) if total_mcap and mc else None
        constituents.append({
            "asx_code":       r["asx_code"],
            "company_name":   r["company_name"],
            "sector":         r["sector"],
            "market_cap":     mc,
            "weight_pct":     weight,
            "price":          _f(r["price"]),
            "return_1d":      _f(r["return_1d"]),
            "return_1y":      _f(r["return_1y"]),
            "pe_ratio":       _f(r["pe_ratio"]),
            "dividend_yield": _f(r["dividend_yield"]),
            "franking_pct":   _f(r["franking_pct"]),
        })

    return {
        "asx_code":    code,
        "source":      fund_row["index_tracked"],
        "constituents": constituents,
    }
