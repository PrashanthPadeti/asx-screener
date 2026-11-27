"""
ASX Screener — Screener API Route  (Phase 1 Week 1 rewrite)
============================================================
Queries screener.universe directly — the single pre-computed Golden Record
table with 70+ columns per stock, rebuilt nightly by build_screener_universe.py.

Endpoints:
  POST /api/v1/screener           — Run a screen with dynamic filters
  GET  /api/v1/screener/fields    — All filterable fields with metadata
  GET  /api/v1/screener/presets   — Pre-built screen templates
"""

from fastapi import APIRouter, Depends, HTTPException, Body, status
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
import logging
import csv
import hashlib
import io
import json
import math
from dataclasses import dataclass
from datetime import date as date_type
from typing import Any, Optional

from app.db.session import get_db
from app.schemas.screener import (
    ScreenerRequest, ScreenerResponse, ScreenerRow, QueryScreenerRequest,
    OrderingExclusion,
)
from app.core.cache import cache_get, cache_set, make_key, SCREENER_TTL
from app.core.deps import get_optional_user, get_current_user, require_query_access
from app.core.query_parser import (
    parse_query_typed, get_field_reference, QueryParseError,
)
from app.core.parsed_query import (
    AllOf, ComparisonUnsupported, Criterion as TypedCriterion, Direction,
    Ordering, ParsedQuery, canonicalise,
)
from app.core.screen_diagnosis import diagnose_empty_screen
from app.core.row_projection import expected_outputs, governed_columns, project_row
from app.core.screener_fields import (UnknownField, WithdrawnField,
                                       build_registry)
from compute.engine.metric_states import GOVERNED_METRICS, LATEST_MODEL_VERSION
# The writer and the reader must agree on what "published" means, so the
# required stage set is imported rather than restated here.
from compute.engine.run_plans import plan_requirements
from compute.engine.run_resolution import VALIDATED_RUNS_SQL
from compute.engine.screen_predicates import CriterionType
from compute.engine.screen_sql import (
    CompileError, RunScope, UnknownOperator, ValidatedRun, plan_screen,
)

# The resolver's query, inlined here so the route uses one definition of
# "validated" rather than inventing its own.
# A compute_runs row is evidence that work was ATTEMPTED. It is not evidence
# that anything may be served.
#
# This used to accept `rows_written IS NOT NULL`, which the run sets while it
# is still executing — so a run that wrote every row and then failed validation
# looked identical to one that succeeded. A run is eligible only with:
#
#     a factor model this build can interpret
#     a success record for EVERY required producer stage
#     a finalisation record
#     zero persistence violations at finalisation
#
# The stage check is written as "no required stage lacks a success row" rather
# than a count, because counting success rows would accept two successes for
# one stage and none for the other. Absence of a stage row is not permission:
# a stage that never ran has no failed row either.
# The one definition of what may be served, imported rather than restated.
# A second copy here would be exactly the failure it exists to detect: the
# rehearsal's assertion bundle asking a different question of the same
# database and reporting agreement.
VALIDATED_RUNS_SQL_TEXT = VALIDATED_RUNS_SQL

# Asked only when the query above returns nothing, to tell an operator which
# of several very different situations they are in. "No validated snapshot"
# covers "the migration has not run", "nothing has been computed", "a run was
# attempted and never published" and "a run published under a model this build
# cannot read" — and those need different responses.
ATTEMPTED_RUNS_SQL_TEXT = """
    SELECT count(*)                                        AS attempted,
           count(*) FILTER (WHERE f.run_id IS NOT NULL)    AS finalised,
           count(*) FILTER (WHERE r.factor_model_version = ANY(:supported))
                                                           AS supported_version
      FROM screener.compute_runs r
      LEFT JOIN screener.compute_run_finalizations f ON f.run_id = r.id
"""

FREE_STOCK_LIMIT = 500   # max rows visible to free / unauthenticated users

router = APIRouter()

# Matches the convention in market.py and ai.py.
log = logging.getLogger(__name__)


def _log_parse_error(query: str, exc: Exception) -> None:
    """Record a refusal the customer saw and the server did not.

    Query Mode returned 422 with the reason in the response body and wrote
    NOTHING anywhere. When v11.2.29 broke the feature -- every query in the
    documented syntax failing with "'>' is not a permitted operator" -- the
    log held no trace of it. Six releases shipped over the top, each gated
    green, and it surfaced only when a customer pasted a screenshot.

    So the size of that outage is still unknown: `grep -c` over the log
    returns 0 because nothing was ever written, not because nobody hit it.
    That is the difference between a measurement and a missing instrument,
    and it is why this exists.

    WARNING, not ERROR: a malformed query is usually the customer's typo and
    those are ordinary. The signal is in the RATE -- a sudden run of
    identical reasons means the product rejected something it used to
    accept, which is what a release did here.

    The query text is included because the reason alone cannot be acted on.
    It is a screener expression over public field names, not credentials,
    and it is truncated so a pathological paste cannot flood the file.
    """
    text = " ".join((query or "").split())
    if len(text) > 300:
        text = text[:300] + f"... [{len(query)} chars]"
    log.warning("query parse refused: %s | query=%r", exc, text)


# ── What a 422 from Query Mode actually means ────────────────────────────────
# Two unrelated refusals shared one label. `roe > net net_margin` is a typo;
# `roe > net_margin` is a capability this build does not have. Both returned
# 422 with prose, and the panel headed both "Parse Error" and told the
# customer to check the Field Reference for valid field names -- advice that
# is actively wrong in the second case, where both field names are valid.
#
# The code is set by the raising site and never inferred from the message.
# A client that classified by matching the prose would break the first time
# the wording was improved, and the wording is meant to be improved.
#: The population a screen draws from, used when explaining an empty
#: result. Deliberately NOT the filtered set, which is empty by
#: definition -- the question is whether anyone at all could have been
#: evaluated against the criteria, not whether the survivors could.
DIAGNOSIS_POPULATION = "u.price IS NOT NULL AND u.status = 'active'"


def _membership_where(plan) -> str:
    """Who is IN this screen — one definition, used by every statement.

    The count, the page and the ranked count must all draw from the same set.
    They did not: the ranked count was built from ``plan.where`` alone, which
    omits the price and status conditions the other two carry.
    """
    return f"{DIAGNOSIS_POPULATION} AND ({plan.where})"


def _order_by(plan, sort_expr: str, sort_dir: str,
              tiebreak: str = "u.asx_code") -> str:
    """Where each member sits in this ordering — never whether it is here.

    Participation leads the sort when the ordering is governed, so a member
    the metric cannot be evaluated for lands after every ranked company
    instead of being dropped from the result set. NULLS LAST alone would not
    do it: a sidecar-withheld metric can still have a value in its column,
    and ordering on that value would position a company by a number we have
    declared unusable.
    """
    keys = []
    if plan.order_governed and plan.order_applicable:
        keys.append(f"CASE WHEN {plan.order_applicable} THEN 0 ELSE 1 END ASC")
    keys.append(f"{sort_expr} {sort_dir} NULLS LAST")
    keys.append(f"{tiebreak} ASC")
    return ", ".join(keys)


ERROR_PARSE                  = "parse_error"
ERROR_COMPARISON_UNSUPPORTED = "comparison_unsupported"


def _query_error(code: str, exc: Exception) -> dict:
    """The body of a 422 the Query Mode panel can head correctly."""
    return {"code": code, "message": str(exc)}


# ── Field registry ────────────────────────────────────────────────────────────
# col   : SQL column name or expression in screener.universe (alias: u)
# scale : multiply user-supplied filter value by this before comparing
#         0.01 → user types "15" meaning 15%, stored value is 0.15
#         1.0  → user types the raw stored value
# type  : "number" | "boolean" | "text"
# label : human-readable name for frontend
# unit  : display unit hint for frontend ("%", "AUD", "AUD M", "x", "")
# cat   : category group for UI rendering
#
# Every entry MUST map to a column that exists in screener.universe — an entry
# whose column is missing crashes the whole query with a 500 the moment a user
# selects it.  These were removed for that reason and should only be re-added
# once the metric is actually computed into the table:
#   aisc_per_oz, beneish_m_score, beta_3y, gearing_ratio,
#   management_expense_ratio, max_drawdown_1y, nta_discount_premium,
#   nta_per_share, relative_strength_xjo, sharpe_3y, sortino_1y, wale_years

ALLOWED_FIELDS: dict[str, dict] = {

    # ── Identity ──────────────────────────────────────────────────────────────
    "sector":          {"col": "u.sector",         "scale": 1,    "type": "text",    "label": "Sector",               "unit": "",     "cat": "Market Data"},
    "industry":        {"col": "u.industry",        "scale": 1,    "type": "text",    "label": "Industry",             "unit": "",     "cat": "Market Data"},
    "stock_type":      {"col": "u.stock_type",      "scale": 1,    "type": "text",    "label": "Stock Type",           "unit": "",     "cat": "Market Data"},
    "is_reit":         {"col": "u.is_reit",         "scale": 1,    "type": "boolean", "label": "Is REIT",              "unit": "",     "cat": "Market Data"},
    "is_miner":        {"col": "u.is_miner",        "scale": 1,    "type": "boolean", "label": "Is Miner",             "unit": "",     "cat": "Market Data"},
    "is_asx20":        {"col": "u.is_asx20",        "scale": 1,    "type": "boolean", "label": "In ASX 20",            "unit": "",     "cat": "Market Data"},
    "is_asx50":        {"col": "u.is_asx50",        "scale": 1,    "type": "boolean", "label": "In ASX 50",            "unit": "",     "cat": "Market Data"},
    "is_asx100":       {"col": "u.is_asx100",       "scale": 1,    "type": "boolean", "label": "In ASX 100",           "unit": "",     "cat": "Market Data"},
    "is_asx200":       {"col": "u.is_asx200",       "scale": 1,    "type": "boolean", "label": "In ASX 200",           "unit": "",     "cat": "Market Data"},
    "is_asx300":       {"col": "u.is_asx300",       "scale": 1,    "type": "boolean", "label": "In ASX 300",           "unit": "",     "cat": "Market Data"},

    # ── Price & Market ────────────────────────────────────────────────────────
    "price":               {"col": "u.price",               "scale": 1,          "type": "number",  "label": "Price (AUD)",                    "unit": "AUD",   "cat": "Price"},
    "market_cap":          {"col": "u.market_cap",          "scale": 1_000_000,  "type": "number",  "label": "Market Cap (AUD M)",             "unit": "AUD M", "cat": "Price"},
    "enterprise_value":    {"col": "u.ev",                  "scale": 1_000_000,  "type": "number",  "label": "Enterprise Value (AUD M)",       "unit": "AUD M", "cat": "Price"},  # col=u.ev
    "volume":              {"col": "u.volume",              "scale": 1,          "type": "number",  "label": "Volume",                         "unit": "",      "cat": "Market Data"},
    "avg_volume_20d":      {"col": "u.avg_volume_20d",      "scale": 1,          "type": "number",  "label": "Avg Volume 20D",                 "unit": "",      "cat": "Market Data"},
    "dollar_volume_avg_20d":{"col": "u.dollar_volume_avg_20d","scale": 1_000_000,"type": "number",  "label": "Avg Dollar Volume 20D (AUD M)",  "unit": "AUD M", "cat": "Price"},
    "shares_outstanding":  {"col": "u.shares_outstanding",  "scale": 1,          "type": "number",  "label": "Shares Outstanding",             "unit": "",      "cat": "Market Data"},
    "high_52w":            {"col": "u.high_52w",            "scale": 1,          "type": "number",  "label": "52W High",                       "unit": "AUD",   "cat": "Price"},
    "low_52w":             {"col": "u.low_52w",             "scale": 1,          "type": "number",  "label": "52W Low",                        "unit": "AUD",   "cat": "Price"},
    "pct_from_52w_high":   {"col": "((u.price - u.high_52w) / NULLIF(u.high_52w, 0) * 100)", "scale": 1, "type": "number", "label": "% from 52W High", "unit": "%", "cat": "Price"},
    "pct_from_52w_low":    {"col": "((u.price - u.low_52w)  / NULLIF(u.low_52w,  0) * 100)", "scale": 1, "type": "number", "label": "% from 52W Low",  "unit": "%", "cat": "Price"},
    "volume_ratio":        {"col": "(u.volume::float / NULLIF(u.avg_volume_20d, 0))",         "scale": 1, "type": "number", "label": "Volume Ratio (vs 20D Avg)", "unit": "x", "cat": "Price"},
    "above_vwap":          {"col": "u.above_vwap",          "scale": 1,          "type": "boolean", "label": "Price Above VWAP",               "unit": "",      "cat": "Market Data"},
    "avg_volume_50d":      {"col": "u.avg_volume_50d",      "scale": 1,          "type": "number",  "label": "Avg Volume 50D",                 "unit": "",      "cat": "Market Data"},
    "cmf_20":              {"col": "u.cmf_20",              "scale": 1,          "type": "number",  "label": "CMF 20 (Chaikin Money Flow)",    "unit": "",      "cat": "Technicals"},
    "up_down_vol_ratio_20d":{"col": "u.up_down_vol_ratio_20d","scale": 1,        "type": "number",  "label": "Up/Down Volume Ratio 20D",       "unit": "x",     "cat": "Technicals"},
    "obv_rising":          {"col": "u.obv_rising",          "scale": 1,          "type": "boolean", "label": "OBV Rising (above EMA20)",       "unit": "",      "cat": "Technicals"},
    "volume_breakout":     {"col": "u.volume_breakout",     "scale": 1,          "type": "boolean", "label": "Volume Breakout",                "unit": "",      "cat": "Technicals"},

    # ── Valuation ─────────────────────────────────────────────────────────────
    "pe_ratio":        {"col": "u.pe_ratio",        "scale": 1,    "type": "number",  "label": "P/E Ratio",            "unit": "x",    "cat": "Valuation"},
    "forward_pe":      {"col": "u.forward_pe",      "scale": 1,    "type": "number",  "label": "Forward P/E",          "unit": "x",    "cat": "Valuation"},
    "peg_ratio":       {"col": "u.peg_ratio",       "scale": 1,    "type": "number",  "label": "PEG Ratio",            "unit": "x",    "cat": "Valuation"},
    "price_to_book":   {"col": "u.price_to_book",   "scale": 1,    "type": "number",  "label": "Price / Book",         "unit": "x",    "cat": "Valuation"},
    "price_to_sales":  {"col": "u.price_to_sales",  "scale": 1,    "type": "number",  "label": "Price / Sales",        "unit": "x",    "cat": "Valuation"},
    "price_to_fcf":    {"col": "u.price_to_fcf",    "scale": 1,    "type": "number",  "label": "Price / FCF",          "unit": "x",    "cat": "Valuation"},  # TODO: populate in build script
    "ev_to_ebitda":    {"col": "u.ev_to_ebitda",    "scale": 1,    "type": "number",  "label": "EV / EBITDA",          "unit": "x",    "cat": "Valuation"},
    "ev_to_revenue":   {"col": "u.ev_to_revenue",   "scale": 1,    "type": "number",  "label": "EV / Revenue",         "unit": "x",    "cat": "Valuation"},
    "ev_to_ebit":      {"col": "u.ev_to_ebit",      "scale": 1,    "type": "number",  "label": "EV / EBIT",            "unit": "x",    "cat": "Valuation"},
    "graham_number":   {"col": "u.graham_number",   "scale": 1,    "type": "number",  "label": "Graham Number",        "unit": "AUD",  "cat": "Valuation"},  # TODO: populate in build script
    "fcf_yield":       {"col": "u.fcf_yield",       "scale": 0.01, "type": "number",  "label": "FCF Yield %",          "unit": "%",    "cat": "Valuation"},
    "earnings_yield":  {"col": "(1.0 / NULLIF(u.pe_ratio, 0) * 100)", "scale": 1, "type": "number",  "label": "Earnings Yield %",     "unit": "%",    "cat": "Valuation"},  # inverse of P/E

    # ── Dividends & Franking ──────────────────────────────────────────────────
    "dividend_yield":           {"col": "u.dividend_yield",           "scale": 0.01, "type": "number", "label": "Dividend Yield %",          "unit": "%",   "cat": "Dividends"},
    "grossed_up_yield":         {"col": "u.grossed_up_yield",         "scale": 0.01, "type": "number", "label": "Grossed-Up Yield %",        "unit": "%",   "cat": "Dividends"},
    "franking_pct":             {"col": "u.franking_pct",             "scale": 1,    "type": "number", "label": "Franking %",                "unit": "%",   "cat": "Dividends"},
    "payout_ratio":             {"col": "u.payout_ratio",             "scale": 0.01, "type": "number", "label": "Payout Ratio %",            "unit": "%",   "cat": "Dividends"},  # TODO: fix eps in annual_pnl
    "dps":                      {"col": "u.dps_ttm",                  "scale": 1,    "type": "number", "label": "DPS TTM (AUD)",             "unit": "AUD", "cat": "Dividends"},   # col=u.dps_ttm
    "dividend_cagr_3y":         {"col": "u.dividend_cagr_3y",         "scale": 0.01, "type": "number", "label": "Dividend CAGR 3Y %",        "unit": "%",   "cat": "Dividends"},
    "dividend_cagr_5y":         {"col": "u.dividend_cagr_5y",         "scale": 0.01, "type": "number", "label": "Dividend CAGR 5Y %",        "unit": "%",   "cat": "Dividends"},
    "dividend_consecutive_yrs": {"col": "u.dividend_consecutive_yrs", "scale": 1,    "type": "number", "label": "Consecutive Dividend Yrs",  "unit": "yrs", "cat": "Dividends"},

    # ── Profitability ─────────────────────────────────────────────────────────
    "gross_margin":             {"col": "u.gross_margin",             "scale": 0.01, "type": "number", "label": "Gross Margin %",            "unit": "%",   "cat": "Profitability"},
    "ebitda_margin":            {"col": "u.ebitda_margin",            "scale": 0.01, "type": "number", "label": "EBITDA Margin %",           "unit": "%",   "cat": "Profitability"},
    "net_margin":               {"col": "u.net_margin",               "scale": 0.01, "type": "number", "label": "Net Margin %",              "unit": "%",   "cat": "Profitability"},
    "operating_margin":         {"col": "u.operating_margin",         "scale": 0.01, "type": "number", "label": "Operating Margin %",        "unit": "%",   "cat": "Profitability"},
    "roe":                      {"col": "u.roe",                      "scale": 0.01, "type": "number", "label": "ROE %",                     "unit": "%",   "cat": "Profitability"},
    "roa":                      {"col": "u.roa",                      "scale": 0.01, "type": "number", "label": "ROA %",                     "unit": "%",   "cat": "Profitability"},
    "roce":                     {"col": "u.roce",                     "scale": 0.01, "type": "number", "label": "ROCE %",                    "unit": "%",   "cat": "Profitability"},
    "avg_roe_3y":               {"col": "u.avg_roe_3y",               "scale": 0.01, "type": "number", "label": "Avg ROE 3Y %",              "unit": "%",   "cat": "Quality"},
    "avg_roic_3y":              {"col": "u.avg_roic_3y",              "scale": 0.01, "type": "number", "label": "Avg ROIC 3Y %",             "unit": "%",   "cat": "Quality"},
    "avg_roic_5y":              {"col": "u.avg_roic_5y",              "scale": 0.01, "type": "number", "label": "Avg ROIC 5Y %",             "unit": "%",   "cat": "Quality"},
    "capital_efficiency_score": {"col": "u.capital_efficiency_score", "scale": 1,    "type": "number", "label": "Capital Efficiency Score",  "unit": "",    "cat": "Quality"},
    "roic":                     {"col": "u.roic",                     "scale": 0.01, "type": "number", "label": "ROIC %",                    "unit": "%",   "cat": "Profitability"},
    "asset_turnover":           {"col": "u.asset_turnover",           "scale": 1,    "type": "number", "label": "Asset Turnover",            "unit": "x",   "cat": "Profitability"},
    "ocf_margin":               {"col": "u.ocf_margin",               "scale": 0.01, "type": "number", "label": "OCF Margin %",              "unit": "%",   "cat": "Profitability"},
    "fcf_margin":               {"col": "u.fcf_margin",               "scale": 0.01, "type": "number", "label": "FCF Margin %",              "unit": "%",   "cat": "Profitability"},
    "capex_intensity":          {"col": "u.capex_intensity",          "scale": 0.01, "type": "number",  "label": "Capex Intensity %",              "unit": "%",   "cat": "Profitability"},
    "inventory_turnover":       {"col": "u.inventory_turnover",       "scale": 1,    "type": "number",  "label": "Inventory Turnover",             "unit": "x",   "cat": "Profitability"},
    "operating_margin_expanding":{"col": "u.operating_margin_expanding","scale": 1,  "type": "boolean", "label": "Operating Margin Expanding",     "unit": "",    "cat": "Profitability"},
    "gross_margin_expanding":   {"col": "u.gross_margin_expanding",   "scale": 1,    "type": "boolean", "label": "Gross Margin Expanding",         "unit": "",    "cat": "Profitability"},
    "fcf_conversion":           {"col": "u.fcf_conversion",           "scale": 1,    "type": "number",  "label": "FCF Conversion (ratio)",         "unit": "x",   "cat": "Profitability"},

    # ── Per-Share (EPS → Profitability; BVPS → Financial Strength) ──────────────
    "eps":                  {"col": "u.eps_fy0",          "scale": 1,    "type": "number", "label": "EPS FY0 (AUD)",             "unit": "AUD", "cat": "Profitability"},   # col=u.eps_fy0
    "eps_fy0":              {"col": "u.eps_fy0",          "scale": 1,    "type": "number", "label": "EPS FY0 (AUD)",             "unit": "AUD", "cat": "Profitability"},
    "eps_fy1":              {"col": "u.eps_fy1",          "scale": 1,    "type": "number", "label": "EPS FY1 Est (AUD)",         "unit": "AUD", "cat": "Profitability"},   # TODO: populate from analyst_ratings
    "book_value_per_share": {"col": "u.book_value_per_share", "scale": 1, "type": "number", "label": "Book Value per Share (AUD)", "unit": "AUD", "cat": "Financial Strength"},

    # ── Growth ────────────────────────────────────────────────────────────────
    "revenue":                  {"col": "u.revenue_ttm",          "scale": 1_000_000, "type": "number", "label": "Revenue TTM (AUD M)",      "unit": "AUD M", "cat": "Financial Strength"},  # col=u.revenue_ttm
    "net_income":               {"col": "u.net_profit_fy0",       "scale": 1_000_000, "type": "number", "label": "Net Income FY0 (AUD M)",   "unit": "AUD M", "cat": "Financial Strength"},  # col=u.net_profit_fy0
    "revenue_growth_1y":        {"col": "u.revenue_growth_1y",        "scale": 0.01, "type": "number", "label": "Revenue Growth 1Y %",      "unit": "%",   "cat": "Growth"},
    "revenue_growth_3y_cagr":   {"col": "u.revenue_growth_3y_cagr",   "scale": 0.01, "type": "number", "label": "Revenue CAGR 3Y %",        "unit": "%",   "cat": "Growth"},
    "revenue_cagr_5y":          {"col": "u.revenue_cagr_5y",          "scale": 0.01, "type": "number", "label": "Revenue CAGR 5Y %",        "unit": "%",   "cat": "Growth"},
    "earnings_growth_1y":       {"col": "u.earnings_growth_1y",       "scale": 0.01, "type": "number", "label": "Earnings Growth 1Y %",     "unit": "%",   "cat": "Growth"},
    "earnings_growth_3y_cagr":  {"col": "u.earnings_growth_3y_cagr",  "scale": 0.01, "type": "number", "label": "Earnings CAGR 3Y %",       "unit": "%",   "cat": "Growth"},
    "eps_growth_3y_cagr":       {"col": "u.eps_growth_3y_cagr",       "scale": 0.01, "type": "number", "label": "EPS CAGR 3Y %",            "unit": "%",   "cat": "Growth"},
    "eps_cagr_5y":              {"col": "u.eps_cagr_5y",              "scale": 0.01, "type": "number", "label": "EPS CAGR 5Y %",            "unit": "%",   "cat": "Growth"},
    "revenue_growth_yoy_q":     {"col": "u.revenue_growth_yoy_q",     "scale": 0.01, "type": "number", "label": "Revenue Growth YoY Q %",   "unit": "%",   "cat": "Growth"},
    "eps_growth_yoy_q":         {"col": "u.eps_growth_yoy_q",         "scale": 0.01, "type": "number", "label": "EPS Growth YoY Q %",       "unit": "%",   "cat": "Growth"},
    "revenue_growth_hoh":       {"col": "u.revenue_growth_hoh",       "scale": 0.01, "type": "number", "label": "Revenue Growth HoH % ★",  "unit": "%",   "cat": "Growth"},
    "net_income_growth_hoh":    {"col": "u.net_income_growth_hoh",    "scale": 0.01, "type": "number", "label": "Net Income Growth HoH % ★","unit": "%",   "cat": "Growth"},
    "eps_growth_hoh":           {"col": "u.eps_growth_hoh",           "scale": 0.01, "type": "number", "label": "EPS Growth HoH % ★",      "unit": "%",   "cat": "Growth"},
    "net_income_growth_yoy_q":  {"col": "u.net_income_growth_yoy_q",  "scale": 0.01, "type": "number", "label": "Net Income Growth YoY Q %","unit": "%",   "cat": "Growth"},
    "ebitda_growth_1y":         {"col": "u.ebitda_growth_1y",         "scale": 0.01, "type": "number", "label": "EBITDA Growth 1Y %",        "unit": "%",   "cat": "Growth"},
    "fcf_growth_1y":            {"col": "u.fcf_growth_1y",            "scale": 0.01, "type": "number", "label": "FCF Growth 1Y %",           "unit": "%",   "cat": "Growth"},
    "eps_growth_1y":            {"col": "u.eps_growth_1y",            "scale": 0.01, "type": "number", "label": "EPS Growth 1Y %",           "unit": "%",   "cat": "Growth"},
    "revenue_cagr_7y":          {"col": "u.revenue_cagr_7y",          "scale": 0.01, "type": "number", "label": "Revenue CAGR 7Y %",         "unit": "%",   "cat": "Growth"},
    "revenue_cagr_10y":         {"col": "u.revenue_cagr_10y",         "scale": 0.01, "type": "number", "label": "Revenue CAGR 10Y %",        "unit": "%",   "cat": "Growth"},
    "net_income_cagr_5y":       {"col": "u.net_income_cagr_5y",       "scale": 0.01, "type": "number", "label": "Net Income CAGR 5Y %",      "unit": "%",   "cat": "Growth"},
    "ebitda_cagr_3y":           {"col": "u.ebitda_cagr_3y",           "scale": 0.01, "type": "number", "label": "EBITDA CAGR 3Y %",          "unit": "%",   "cat": "Growth"},
    "ebitda_cagr_5y":           {"col": "u.ebitda_cagr_5y",           "scale": 0.01, "type": "number", "label": "EBITDA CAGR 5Y %",          "unit": "%",   "cat": "Growth"},
    "fcf_cagr_3y":              {"col": "u.fcf_cagr_3y",              "scale": 0.01, "type": "number", "label": "FCF CAGR 3Y %",             "unit": "%",   "cat": "Growth"},
    "fcf_cagr_5y":              {"col": "u.fcf_cagr_5y",              "scale": 0.01, "type": "number", "label": "FCF CAGR 5Y %",             "unit": "%",   "cat": "Growth"},
    "bvps_cagr_3y":             {"col": "u.bvps_cagr_3y",             "scale": 0.01, "type": "number", "label": "BVPS CAGR 3Y %",            "unit": "%",   "cat": "Growth"},
    "bvps_cagr_5y":             {"col": "u.bvps_cagr_5y",             "scale": 0.01, "type": "number", "label": "BVPS CAGR 5Y %",            "unit": "%",   "cat": "Growth"},
    "revenue_growth_accelerating": {"col": "u.revenue_growth_accelerating", "scale": 1,    "type": "boolean", "label": "Revenue Growth Accelerating",      "unit": "",    "cat": "Growth"},
    "revenue_growth_delta":     {"col": "u.revenue_growth_delta",     "scale": 0.01, "type": "number",  "label": "Revenue Growth Acceleration (pp)", "unit": "pp",  "cat": "Growth"},
    "revenue_growth_consistency":{"col": "u.revenue_growth_consistency","scale": 1,   "type": "number",  "label": "Revenue Growth Consistency (0-3)", "unit": "",    "cat": "Growth"},
    "eps_beats_revenue_growth": {"col": "u.eps_beats_revenue_growth", "scale": 1,    "type": "boolean", "label": "EPS Beats Revenue Growth",         "unit": "",    "cat": "Growth"},
    "operating_leverage":       {"col": "u.operating_leverage",       "scale": 0.01, "type": "number",  "label": "Operating Leverage (pp)",          "unit": "pp",  "cat": "Growth"},
    "momentum_3m":              {"col": "u.momentum_3m",              "scale": 0.01, "type": "number", "label": "Price Momentum 3M %",      "unit": "%",   "cat": "Technicals"},
    "momentum_6m":              {"col": "u.momentum_6m",              "scale": 0.01, "type": "number", "label": "Price Momentum 6M %",      "unit": "%",   "cat": "Technicals"},

    # ── Financial Health ──────────────────────────────────────────────────────
    "debt_to_equity":        {"col": "u.debt_to_equity",       "scale": 1,    "type": "number", "label": "Debt / Equity",               "unit": "x",    "cat": "Financial Strength"},
    "current_ratio":         {"col": "u.current_ratio",        "scale": 1,    "type": "number", "label": "Current Ratio",               "unit": "x",    "cat": "Financial Strength"},
    "quick_ratio":           {"col": "u.quick_ratio",          "scale": 1,    "type": "number", "label": "Quick Ratio",                 "unit": "x",    "cat": "Financial Strength"},
    "interest_coverage":     {"col": "u.interest_coverage",    "scale": 1,    "type": "number", "label": "Interest Coverage",           "unit": "x",    "cat": "Financial Strength"},
    "debt_to_assets":        {"col": "u.debt_to_assets",       "scale": 1,    "type": "number", "label": "Debt / Assets",               "unit": "x",    "cat": "Financial Strength"},
    "lt_debt_to_capital":    {"col": "u.lt_debt_to_capital",   "scale": 1,    "type": "number", "label": "LT Debt / Capital",           "unit": "x",    "cat": "Financial Strength"},
    "net_debt":              {"col": "u.net_debt",             "scale": 1,    "type": "number", "label": "Net Debt (AUD M)",            "unit": "AUD M","cat": "Financial Health"},
    "total_debt":            {"col": "u.total_debt",           "scale": 1,    "type": "number", "label": "Total Debt (AUD M)",          "unit": "AUD M","cat": "Financial Health"},
    "debt_to_ebitda":        {"col": "u.debt_to_ebitda",       "scale": 1,    "type": "number", "label": "Debt / EBITDA",               "unit": "x",    "cat": "Financial Strength"},
    "net_debt_to_ebitda":    {"col": "u.net_debt_to_ebitda",   "scale": 1,    "type": "number", "label": "Net Debt / EBITDA",           "unit": "x",    "cat": "Financial Strength"},
    "fcf_fy0":               {"col": "u.fcf_fy0",              "scale": 1,    "type": "number", "label": "Free Cash Flow (AUD M)",      "unit": "AUD M","cat": "Financial Health"},
    "cfo_fy0":               {"col": "u.cfo_fy0",              "scale": 1,    "type": "number", "label": "Operating CF (AUD M)",        "unit": "AUD M","cat": "Financial Health"},
    "total_assets":          {"col": "u.total_assets",         "scale": 1,    "type": "number", "label": "Total Assets (AUD M)",        "unit": "AUD M","cat": "Financial Health"},
    "total_equity":          {"col": "u.total_equity",         "scale": 1,    "type": "number", "label": "Total Equity (AUD M)",        "unit": "AUD M","cat": "Financial Health"},
    "cash":                  {"col": "u.cash",                 "scale": 1,    "type": "number", "label": "Cash & Equivalents (AUD M)",  "unit": "AUD M","cat": "Financial Health"},
    "capital_employed":      {"col": "(u.total_equity + u.total_debt)", "scale": 1, "type": "number", "label": "Capital Employed (AUD M)",  "unit": "AUD M","cat": "Financial Health"},  # equity + total debt

    # ── Factor Scores (percentile 0–100) ─────────────────────────────────────
    "multibagger_potential_score": {"col": "u.multibagger_potential_score", "scale": 1,    "type": "number", "label": "Multibagger Potential Score", "unit": "",    "cat": "Factor Scores"},
    "mb_valid_weight_pct":      {"col": "u.mb_valid_weight_pct",      "scale": 1,    "type": "number", "label": "Multibagger Data Coverage",   "unit": "%",   "cat": "Factor Scores"},
    "composite_score":         {"col": "u.composite_score",          "scale": 1,    "type": "number", "label": "Composite Score",            "unit": "",    "cat": "Factor Scores"},
    "value_score":             {"col": "u.value_score",              "scale": 1,    "type": "number", "label": "Value Score",                "unit": "",    "cat": "Factor Scores"},
    "quality_score":           {"col": "u.quality_score",            "scale": 1,    "type": "number", "label": "Quality Score",              "unit": "",    "cat": "Factor Scores"},
    "growth_score":            {"col": "u.growth_score",             "scale": 1,    "type": "number", "label": "Growth Score",               "unit": "",    "cat": "Factor Scores"},
    "momentum_score":          {"col": "u.momentum_score",           "scale": 1,    "type": "number", "label": "Momentum Score",             "unit": "",    "cat": "Factor Scores"},
    "income_score":            {"col": "u.income_score",             "scale": 1,    "type": "number", "label": "Income Score",               "unit": "",    "cat": "Factor Scores"},

    # ── Quality Scores ────────────────────────────────────────────────────────
    "piotroski_f_score":       {"col": "u.piotroski_f_score",        "scale": 1,    "type": "number", "label": "Piotroski F-Score",          "unit": "",    "cat": "Quality"},
    "altman_z_score":          {"col": "u.altman_z_score",           "scale": 1,    "type": "number", "label": "Altman Z-Score",             "unit": "",    "cat": "Quality"},   # TODO: compute in yearly_metrics
    "ocf_to_net_profit":       {"col": "u.ocf_to_net_profit",        "scale": 1,    "type": "number", "label": "CFO / Net Profit",           "unit": "x",   "cat": "Quality"},
    "fcf_payout_ratio":        {"col": "u.fcf_payout_ratio",         "scale": 0.01, "type": "number", "label": "FCF Payout Ratio %",         "unit": "%",   "cat": "Quality"},
    "eps_volatility_5y":       {"col": "u.eps_volatility_5y",        "scale": 1,    "type": "number", "label": "EPS Volatility 5Y",          "unit": "",    "cat": "Quality"},
    "fcf_positive_years":      {"col": "u.fcf_positive_years",       "scale": 1,    "type": "number", "label": "FCF +ve Years (0-5)",        "unit": "",    "cat": "Quality"},
    "earnings_stability_score":{"col": "u.earnings_stability_score", "scale": 1,    "type": "number", "label": "Earnings Stability Score",   "unit": "",    "cat": "Quality"},
    "percent_insiders":        {"col": "u.percent_insiders",         "scale": 1,    "type": "number", "label": "Insider Ownership %",        "unit": "%",   "cat": "Quality"},
    "percent_institutions":    {"col": "u.percent_institutions",     "scale": 1,    "type": "number", "label": "Institutional Ownership %",  "unit": "%",   "cat": "Quality"},
    "short_pct":               {"col": "u.short_pct",                "scale": 1,    "type": "number", "label": "Short Interest %",           "unit": "%",   "cat": "Quality"},   # TODO: populate short_positions from ASIC
    "short_interest_chg_1w":   {"col": "u.short_interest_chg_1w",   "scale": 1,    "type": "number", "label": "Short Interest Change 1W",   "unit": "%",   "cat": "Quality"},   # TODO: populate short_positions from ASIC
    "shares_dilution_3y":      {"col": "u.shares_dilution_3y",       "scale": 0.01, "type": "number", "label": "Share Dilution 3Y %",        "unit": "%",   "cat": "Quality"},   # TODO: compute in yearly_metrics
    "analyst_count":           {"col": "u.analyst_count",            "scale": 1,    "type": "number", "label": "Analyst Count",              "unit": "",    "cat": "Quality"},   # TODO: populate analyst_ratings
    "analyst_buy_pct":         {"col": "u.analyst_buy_pct",          "scale": 1,    "type": "number", "label": "Analyst Buy %",              "unit": "%",   "cat": "Quality"},   # TODO: populate analyst_ratings
    "analyst_consensus_score": {"col": "u.analyst_consensus_score",  "scale": 1,    "type": "number", "label": "Analyst Consensus Score",    "unit": "",    "cat": "Quality"},   # TODO: populate analyst_ratings

    # ── Tier 3: EODHD data previously unused ──────────────────────────────────
    "eps_beat_rate_4q":        {"col": "u.eps_beat_rate_4q",         "scale": 1,    "type": "number", "label": "EPS Beat Rate (4Q)",         "unit": "%",   "cat": "Quality"},
    "eps_beat_rate_8q":        {"col": "u.eps_beat_rate_8q",         "scale": 1,    "type": "number", "label": "EPS Beat Rate (8Q)",         "unit": "%",   "cat": "Quality"},
    "consecutive_eps_beats":   {"col": "u.consecutive_eps_beats",    "scale": 1,    "type": "number", "label": "Consecutive EPS Beats",      "unit": "qtrs","cat": "Quality"},
    "analyst_upside_pct":      {"col": "u.analyst_upside_pct",       "scale": 1,    "type": "number", "label": "Analyst Target Upside %",    "unit": "%",   "cat": "Quality"},
    "short_ratio":             {"col": "u.short_ratio",              "scale": 1,    "type": "number", "label": "Short Ratio (Days to Cover)","unit": "days","cat": "Quality"},
    "years_listed":            {"col": "u.years_listed",             "scale": 1,    "type": "number", "label": "Years Listed (IPO Age)",     "unit": "yrs", "cat": "Quality"},

    # ── Tier 2: ASX announcements signals ─────────────────────────────────────
    "capital_raise_count_1y":       {"col": "u.capital_raise_count_1y",       "scale": 1, "type": "number",  "label": "Capital Raises (1Y)",        "unit": "",    "cat": "Quality"},
    "recent_capital_raise":          {"col": "u.recent_capital_raise",         "scale": 1, "type": "boolean", "label": "Recent Capital Raise (90d)", "unit": "",    "cat": "Quality"},
    "trading_halt_count_1y":        {"col": "u.trading_halt_count_1y",        "scale": 1, "type": "number",  "label": "Trading Halts (1Y)",         "unit": "",    "cat": "Quality"},
    "director_change_count_1y":     {"col": "u.director_change_count_1y",     "scale": 1, "type": "number",  "label": "Director Changes (1Y)",      "unit": "",    "cat": "Quality"},
    "days_since_last_announcement": {"col": "u.days_since_last_announcement", "scale": 1, "type": "number",  "label": "Days Since Last Announcement","unit": "days","cat": "Quality"},
    "announcement_count_1y":        {"col": "u.announcement_count_1y",        "scale": 1, "type": "number",  "label": "Announcement Count (1Y)",    "unit": "",    "cat": "Quality"},

    # ── Quality / Rolling Averages ────────────────────────────────────────────
    "avg_roe_5y":              {"col": "u.avg_roe_5y",              "scale": 0.01, "type": "number", "label": "Avg ROE 5Y %",              "unit": "%",   "cat": "Quality"},
    "avg_roa_3y":              {"col": "u.avg_roa_3y",              "scale": 0.01, "type": "number", "label": "Avg ROA 3Y %",              "unit": "%",   "cat": "Quality"},
    "avg_roa_5y":              {"col": "u.avg_roa_5y",              "scale": 0.01, "type": "number", "label": "Avg ROA 5Y %",              "unit": "%",   "cat": "Quality"},
    "avg_roce_3y":             {"col": "u.avg_roce_3y",             "scale": 0.01, "type": "number", "label": "Avg ROCE 3Y %",             "unit": "%",   "cat": "Quality"},
    "avg_roce_5y":             {"col": "u.avg_roce_5y",             "scale": 0.01, "type": "number", "label": "Avg ROCE 5Y %",             "unit": "%",   "cat": "Quality"},
    "avg_gross_margin_3y":     {"col": "u.avg_gross_margin_3y",     "scale": 0.01, "type": "number", "label": "Avg Gross Margin 3Y %",     "unit": "%",   "cat": "Quality"},
    "avg_gross_margin_5y":     {"col": "u.avg_gross_margin_5y",     "scale": 0.01, "type": "number", "label": "Avg Gross Margin 5Y %",     "unit": "%",   "cat": "Quality"},
    "avg_ebitda_margin_3y":    {"col": "u.avg_ebitda_margin_3y",    "scale": 0.01, "type": "number", "label": "Avg EBITDA Margin 3Y %",    "unit": "%",   "cat": "Quality"},
    "avg_ebitda_margin_5y":    {"col": "u.avg_ebitda_margin_5y",    "scale": 0.01, "type": "number", "label": "Avg EBITDA Margin 5Y %",    "unit": "%",   "cat": "Quality"},
    "avg_operating_margin_3y": {"col": "u.avg_operating_margin_3y", "scale": 0.01, "type": "number", "label": "Avg Op Margin 3Y %",        "unit": "%",   "cat": "Quality"},
    "avg_operating_margin_5y": {"col": "u.avg_operating_margin_5y", "scale": 0.01, "type": "number", "label": "Avg Op Margin 5Y %",        "unit": "%",   "cat": "Quality"},
    "avg_net_margin_3y":       {"col": "u.avg_net_margin_3y",       "scale": 0.01, "type": "number", "label": "Avg Net Margin 3Y %",       "unit": "%",   "cat": "Quality"},
    "avg_net_margin_5y":       {"col": "u.avg_net_margin_5y",       "scale": 0.01, "type": "number", "label": "Avg Net Margin 5Y %",       "unit": "%",   "cat": "Quality"},
    "avg_eps_growth_3y":       {"col": "u.avg_eps_growth_3y",       "scale": 0.01, "type": "number", "label": "Avg EPS Growth 3Y %",       "unit": "%",   "cat": "Quality"},
    "avg_eps_growth_5y":       {"col": "u.avg_eps_growth_5y",       "scale": 0.01, "type": "number", "label": "Avg EPS Growth 5Y %",       "unit": "%",   "cat": "Quality"},

    # ── Technicals ────────────────────────────────────────────────────────────
    "rsi_14":              {"col": "u.rsi_14",        "scale": 1,    "type": "number",  "label": "RSI (14)",                "unit": "",    "cat": "Technicals"},
    "adx_14":              {"col": "u.adx_14",        "scale": 1,    "type": "number",  "label": "ADX (14)",                "unit": "",    "cat": "Technicals"},
    "macd":                {"col": "u.macd",          "scale": 1,    "type": "number",  "label": "MACD Line",               "unit": "",    "cat": "Technicals"},
    "sma_20":              {"col": "u.sma_20",        "scale": 1,    "type": "number",  "label": "SMA 20",                  "unit": "AUD", "cat": "Technicals"},
    "sma_50":              {"col": "u.sma_50",        "scale": 1,    "type": "number",  "label": "SMA 50",                  "unit": "AUD", "cat": "Technicals"},
    "sma_200":             {"col": "u.sma_200",       "scale": 1,    "type": "number",  "label": "SMA 200",                 "unit": "AUD", "cat": "Technicals"},
    "ema_20":              {"col": "u.ema_20",        "scale": 1,    "type": "number",  "label": "EMA 20",                  "unit": "AUD", "cat": "Technicals"},
    "above_sma20":         {"col": "(u.price > u.sma_20 AND u.sma_20 IS NOT NULL)",   "scale": 1, "type": "boolean", "label": "Above SMA 20",  "unit": "", "cat": "Technicals"},
    "bb_width":            {"col": "((u.bb_upper - u.bb_lower) / NULLIF(u.sma_20, 0) * 100)",             "scale": 1, "type": "number", "label": "BB Width %",               "unit": "%", "cat": "Technicals"},
    "volatility_20d":      {"col": "u.volatility_20d","scale": 0.01, "type": "number",  "label": "Volatility 20D %",        "unit": "%",   "cat": "Technicals"},
    "volatility_60d":      {"col": "u.volatility_60d","scale": 0.01, "type": "number",  "label": "Volatility 60D %",        "unit": "%",   "cat": "Technicals"},
    "beta_1y":             {"col": "u.beta_1y",       "scale": 1,    "type": "number",  "label": "Beta (1Y)",               "unit": "",    "cat": "Technicals"},  # TODO: compute in yearly_metrics
    "sharpe_1y":           {"col": "u.sharpe_1y",     "scale": 1,    "type": "number",  "label": "Sharpe Ratio (1Y)",       "unit": "",    "cat": "Technicals"},
    "drawdown_from_ath":   {"col": "u.drawdown_from_ath","scale": 0.01,"type": "number", "label": "Drawdown from ATH %",    "unit": "%",   "cat": "Technicals"},

    # ── Price Returns ─────────────────────────────────────────────────────────
    "return_1w":   {"col": "u.return_1w",   "scale": 0.01, "type": "number", "label": "Return 1W %",   "unit": "%", "cat": "Returns"},
    "return_1m":   {"col": "u.return_1m",   "scale": 0.01, "type": "number", "label": "Return 1M %",   "unit": "%", "cat": "Returns"},
    "return_3m":   {"col": "u.return_3m",   "scale": 0.01, "type": "number", "label": "Return 3M %",   "unit": "%", "cat": "Returns"},
    "return_6m":   {"col": "u.return_6m",   "scale": 0.01, "type": "number", "label": "Return 6M %",   "unit": "%", "cat": "Returns"},
    "return_1y":   {"col": "u.return_1y",   "scale": 0.01, "type": "number", "label": "Return 1Y %",   "unit": "%", "cat": "Returns"},
    "return_ytd":  {"col": "u.return_ytd",  "scale": 0.01, "type": "number", "label": "Return YTD %",  "unit": "%", "cat": "Returns"},
    "return_2y":   {"col": "u.return_2y",   "scale": 0.01, "type": "number", "label": "Return 2Y %",   "unit": "%", "cat": "Returns"},
    "return_3y":   {"col": "u.return_3y",   "scale": 0.01, "type": "number", "label": "Return 3Y %",   "unit": "%", "cat": "Returns"},
    "return_4y":   {"col": "u.return_4y",   "scale": 0.01, "type": "number", "label": "Return 4Y %",   "unit": "%", "cat": "Returns"},
    "return_5y":   {"col": "u.return_5y",   "scale": 0.01, "type": "number", "label": "Return 5Y %",   "unit": "%", "cat": "Returns"},
    "return_6y":   {"col": "u.return_6y",   "scale": 0.01, "type": "number", "label": "Return 6Y %",   "unit": "%", "cat": "Returns"},
    "return_7y":   {"col": "u.return_7y",   "scale": 0.01, "type": "number", "label": "Return 7Y %",   "unit": "%", "cat": "Returns"},
    "return_8y":   {"col": "u.return_8y",   "scale": 0.01, "type": "number", "label": "Return 8Y %",   "unit": "%", "cat": "Returns"},
    "return_9y":   {"col": "u.return_9y",   "scale": 0.01, "type": "number", "label": "Return 9Y %",   "unit": "%", "cat": "Returns"},
    "return_10y":  {"col": "u.return_10y",  "scale": 0.01, "type": "number", "label": "Return 10Y %",  "unit": "%", "cat": "Returns"},
    "return_15y":  {"col": "u.return_15y",  "scale": 0.01, "type": "number", "label": "Return 15Y %",  "unit": "%", "cat": "Returns"},

    # ── Tier 2: Technical signals & ratios ───────────────────────────────────
    "dma50_ratio":       {"col": "u.dma50_ratio",       "scale": 1,    "type": "number", "label": "Price / SMA50",          "unit": "x",   "cat": "Technicals"},
    "dma200_ratio":      {"col": "u.dma200_ratio",      "scale": 1,    "type": "number", "label": "Price / SMA200",         "unit": "x",   "cat": "Technicals"},
    "relative_volume":   {"col": "u.relative_volume",   "scale": 1,    "type": "number", "label": "Relative Volume",        "unit": "x",   "cat": "Technicals"},
    "bb_pct":            {"col": "u.bb_pct",            "scale": 1,    "type": "number", "label": "Bollinger %B",           "unit": "",    "cat": "Technicals"},
    "rsi_21":            {"col": "u.rsi_21",            "scale": 1,    "type": "number", "label": "RSI 21",                 "unit": "",    "cat": "Technicals"},
    "stoch_k":           {"col": "u.stoch_k",           "scale": 1,    "type": "number", "label": "Stochastic %K",         "unit": "",    "cat": "Technicals"},
    "stoch_d":           {"col": "u.stoch_d",           "scale": 1,    "type": "number", "label": "Stochastic %D",         "unit": "",    "cat": "Technicals"},
    "above_sma50":       {"col": "u.above_sma50",       "scale": 1,    "type": "boolean","label": "Above SMA50",           "unit": "",    "cat": "Technicals"},
    "above_sma200":      {"col": "u.above_sma200",      "scale": 1,    "type": "boolean","label": "Above SMA200",          "unit": "",    "cat": "Technicals"},
    "golden_cross":      {"col": "u.golden_cross",      "scale": 1,    "type": "boolean","label": "Golden Cross",          "unit": "",    "cat": "Technicals"},
    "death_cross":       {"col": "u.death_cross",       "scale": 1,    "type": "boolean","label": "Death Cross",           "unit": "",    "cat": "Technicals"},
    "new_52w_high":      {"col": "u.new_52w_high",      "scale": 1,    "type": "boolean","label": "New 52W High",          "unit": "",    "cat": "Technicals"},
    "new_52w_low":       {"col": "u.new_52w_low",       "scale": 1,    "type": "boolean","label": "New 52W Low",           "unit": "",    "cat": "Technicals"},
    "rsi_overbought":    {"col": "u.rsi_overbought",    "scale": 1,    "type": "boolean","label": "RSI Overbought (≥70)",  "unit": "",    "cat": "Technicals"},
    "rsi_oversold":      {"col": "u.rsi_oversold",      "scale": 1,    "type": "boolean","label": "RSI Oversold (≤30)",   "unit": "",    "cat": "Technicals"},
    "macd_bullish_cross":{"col": "u.macd_bullish_cross","scale": 1,    "type": "boolean","label": "MACD Bullish Cross",   "unit": "",    "cat": "Technicals"},
    "macd_bearish_cross":{"col": "u.macd_bearish_cross","scale": 1,    "type": "boolean","label": "MACD Bearish Cross",   "unit": "",    "cat": "Technicals"},

    # ── Tier 3: Inline calculations ───────────────────────────────────────────
    "price_to_52w_high":  {"col": "u.price_to_52w_high",  "scale": 1, "type": "number", "label": "Price / 52W High",       "unit": "x",    "cat": "Market Data"},
    "price_to_52w_low":   {"col": "u.price_to_52w_low",   "scale": 1, "type": "number", "label": "Price / 52W Low",        "unit": "x",    "cat": "Market Data"},
    "fcf_per_share":      {"col": "u.fcf_per_share",      "scale": 1, "type": "number", "label": "FCF per Share (AUD)",    "unit": "AUD",  "cat": "Financial Strength"},
    "ocf_per_share":      {"col": "u.ocf_per_share",      "scale": 1, "type": "number", "label": "OCF per Share (AUD)",    "unit": "AUD",  "cat": "Financial Strength"},
    "revenue_per_share":  {"col": "u.revenue_per_share",  "scale": 1, "type": "number", "label": "Revenue per Share (AUD)","unit": "AUD",  "cat": "Financial Strength"},
    "working_capital":    {"col": "u.working_capital",    "scale": 1, "type": "number", "label": "Working Capital (AUD M)","unit": "AUD M","cat": "Financial Strength"},

    # ── ASX REIT-Specific ★ ───────────────────────────────────────────────────
    # (★ = ASX-unique field not common on US screeners)

    # ── ASX Mining-Specific ★ ─────────────────────────────────────────────────

    # ── Quick-win fields ─────────────────────────────────────────────────────────
    "revenue_fy2": {"col": "u.revenue_fy2", "scale": 1, "type": "number", "label": "Sales (2Y ago) (AUD M)", "unit": "AUD M", "cat": "Income Statement"},
    "price_to_cash_flow": {"col": "u.price_to_cash_flow", "scale": 1, "type": "number", "label": "Price / Cash Flow", "unit": "x", "cat": "Valuation"},

    # ── Derived ratios (Tier B) ─────────────────────────────────────────────────
    "cash_ratio": {"col": "u.cash_ratio", "scale": 1, "type": "number", "label": "Cash Ratio", "unit": "x", "cat": "Financial Strength"},
    "days_sales_outstanding": {"col": "u.days_sales_outstanding", "scale": 1, "type": "number", "label": "Days Sales Outstanding", "unit": "days", "cat": "Profitability"},
    "days_inventory_outstanding": {"col": "u.days_inventory_outstanding", "scale": 1, "type": "number", "label": "Days Inventory Outstanding", "unit": "days", "cat": "Profitability"},
    "receivables_turnover": {"col": "u.receivables_turnover", "scale": 1, "type": "number", "label": "Receivables Turnover", "unit": "x", "cat": "Profitability"},
    "pretax_margin": {"col": "u.pretax_margin", "scale": 0.01, "type": "number", "label": "Pre-tax Margin %", "unit": "%", "cat": "Profitability"},
    "nopat": {"col": "u.nopat", "scale": 1, "type": "number", "label": "NOPAT (AUD M)", "unit": "AUD M", "cat": "Profitability"},
    "ebitda_interest_coverage": {"col": "u.ebitda_interest_coverage", "scale": 1, "type": "number", "label": "EBITDA Interest Coverage", "unit": "x", "cat": "Financial Strength"},
    "equity_ratio": {"col": "u.equity_ratio", "scale": 0.01, "type": "number", "label": "Equity Ratio %", "unit": "%", "cat": "Financial Strength"},
    "liabilities_to_assets": {"col": "u.liabilities_to_assets", "scale": 0.01, "type": "number", "label": "Liabilities / Assets %", "unit": "%", "cat": "Financial Strength"},
    "fixed_asset_turnover": {"col": "u.fixed_asset_turnover", "scale": 1, "type": "number", "label": "Fixed Asset Turnover", "unit": "x", "cat": "Profitability"},
    "capex_to_revenue": {"col": "u.capex_to_revenue", "scale": 0.01, "type": "number", "label": "Capex / Revenue %", "unit": "%", "cat": "Profitability"},
    "tangible_book_value_per_share": {"col": "u.tangible_book_value_per_share", "scale": 1, "type": "number", "label": "Tangible Book Value per Share (AUD)", "unit": "AUD", "cat": "Financial Strength"},
    "cash_per_share": {"col": "u.cash_per_share", "scale": 1, "type": "number", "label": "Cash per Share (AUD)", "unit": "AUD", "cat": "Financial Strength"},
    # ── Balance sheet signals ─────────────────────────────────────────────────────
    "net_cash":                              {"col": "u.net_cash",                              "scale": 1,    "type": "boolean", "label": "Net Cash Position",                       "unit": "",    "cat": "Financial Strength"},
    "cash_to_debt":                          {"col": "u.cash_to_debt",                          "scale": 1,    "type": "number",  "label": "Cash to Debt (ratio)",                    "unit": "x",   "cat": "Financial Strength"},
    "fcf_to_debt":                           {"col": "u.fcf_to_debt",                           "scale": 1,    "type": "number",  "label": "FCF to Debt (ratio)",                     "unit": "x",   "cat": "Financial Strength"},
    "working_capital_to_sales":              {"col": "u.working_capital_to_sales",              "scale": 1,    "type": "number",  "label": "Working Capital to Sales (ratio)",        "unit": "x",   "cat": "Financial Strength"},
    "debt_growing_slower_than_profit":       {"col": "u.debt_growing_slower_than_profit",       "scale": 1,    "type": "boolean", "label": "Debt Growing Slower Than Profit",         "unit": "",    "cat": "Financial Strength"},
    "inventory_growing_slower_than_sales":   {"col": "u.inventory_growing_slower_than_sales",   "scale": 1,    "type": "boolean", "label": "Inventory Growing Slower Than Sales",     "unit": "",    "cat": "Financial Strength"},
    "receivables_growing_slower_than_sales": {"col": "u.receivables_growing_slower_than_sales", "scale": 1,    "type": "boolean", "label": "Receivables Growing Slower Than Sales",   "unit": "",    "cat": "Financial Strength"},
    # ── Cash flow signals ─────────────────────────────────────────────────────────
    "ocf_beats_net_income":            {"col": "u.ocf_beats_net_income",            "scale": 1,    "type": "boolean", "label": "OCF Beats Net Income",                   "unit": "",    "cat": "Cash Flow"},
    "capex_to_ocf":                    {"col": "u.capex_to_ocf",                    "scale": 1,    "type": "number",  "label": "Capex to OCF (ratio)",                   "unit": "x",   "cat": "Cash Flow"},
    "fcf_growing_faster_than_revenue": {"col": "u.fcf_growing_faster_than_revenue", "scale": 1,    "type": "boolean", "label": "FCF Growing Faster Than Revenue",         "unit": "",    "cat": "Cash Flow"},
    "ocf_positive":                    {"col": "u.ocf_positive",                    "scale": 1,    "type": "boolean", "label": "OCF Positive",                           "unit": "",    "cat": "Cash Flow"},
    "ocf_growing":                     {"col": "u.ocf_growing",                     "scale": 1,    "type": "boolean", "label": "OCF Growing (YoY)",                      "unit": "",    "cat": "Cash Flow"},
    # ── Ratio framework signals ───────────────────────────────────────────────────
    "earning_power":            {"col": "u.earning_power",            "scale": 0.01, "type": "number",  "label": "Earning Power (EBIT/Assets %)",   "unit": "%",   "cat": "Profitability"},
    "financial_leverage":       {"col": "u.financial_leverage",       "scale": 1,    "type": "number",  "label": "Financial Leverage (Assets/Equity)", "unit": "x", "cat": "Financial Strength"},
    "days_payable_outstanding": {"col": "u.days_payable_outstanding", "scale": 1,    "type": "number",  "label": "Days Payable Outstanding",        "unit": "days","cat": "Profitability"},
    "cash_conversion_cycle":    {"col": "u.cash_conversion_cycle",    "scale": 1,    "type": "number",  "label": "Cash Conversion Cycle (days)",    "unit": "days","cat": "Profitability"},
    "roe_improving":            {"col": "u.roe_improving",            "scale": 1,    "type": "boolean", "label": "ROE Improving",                   "unit": "",    "cat": "Profitability"},
    "roce_improving":           {"col": "u.roce_improving",           "scale": 1,    "type": "boolean", "label": "ROCE Improving",                  "unit": "",    "cat": "Profitability"},

    # ── Tier-1 qualitative proxies ────────────────────────────────────────────────
    "gross_margin_stability":       {"col": "u.gross_margin_stability",       "scale": 1,    "type": "number",  "label": "Gross Margin Stability (5Y Std Dev)", "unit": "",  "cat": "Quality"},
    "revenue_predictability":       {"col": "u.revenue_predictability",       "scale": 1,    "type": "number",  "label": "Revenue Predictability (5Y CV)",      "unit": "",  "cat": "Quality"},
    "revenue_above_sector_median":  {"col": "u.revenue_above_sector_median",  "scale": 1,    "type": "boolean", "label": "Revenue Growth Above Sector Median",  "unit": "",  "cat": "Quality"},

    # ── Line items (income statement / balance sheet / cash flow, AUD M) ─────────
    "cogs": {"col": "u.cogs", "scale": 1, "type": "number", "label": "Cost of Goods Sold (AUD M)", "unit": "AUD M", "cat": "Income Statement"},
    "ebit": {"col": "u.ebit", "scale": 1, "type": "number", "label": "EBIT / Operating Profit (AUD M)", "unit": "AUD M", "cat": "Income Statement"},
    "income_tax_expense": {"col": "u.income_tax_expense", "scale": 1, "type": "number", "label": "Income Tax Expense (AUD M)", "unit": "AUD M", "cat": "Income Statement"},
    "interest_expense": {"col": "u.interest_expense", "scale": 1, "type": "number", "label": "Interest Expense (AUD M)", "unit": "AUD M", "cat": "Income Statement"},
    "depreciation": {"col": "u.depreciation", "scale": 1, "type": "number", "label": "Depreciation & Amortisation (AUD M)", "unit": "AUD M", "cat": "Income Statement"},
    "trade_receivables": {"col": "u.trade_receivables", "scale": 1, "type": "number", "label": "Trade Receivables (AUD M)", "unit": "AUD M", "cat": "Balance Sheet"},
    "inventory": {"col": "u.inventory", "scale": 1, "type": "number", "label": "Inventory (AUD M)", "unit": "AUD M", "cat": "Balance Sheet"},
    "goodwill": {"col": "u.goodwill", "scale": 1, "type": "number", "label": "Goodwill (AUD M)", "unit": "AUD M", "cat": "Balance Sheet"},
    "intangibles": {"col": "u.intangibles", "scale": 1, "type": "number", "label": "Intangible Assets (AUD M)", "unit": "AUD M", "cat": "Balance Sheet"},
    "ppe_net": {"col": "u.ppe_net", "scale": 1, "type": "number", "label": "PP&E Net / Fixed Assets (AUD M)", "unit": "AUD M", "cat": "Balance Sheet"},
    "total_current_assets": {"col": "u.total_current_assets", "scale": 1, "type": "number", "label": "Current Assets (AUD M)", "unit": "AUD M", "cat": "Balance Sheet"},
    "total_current_liabilities": {"col": "u.total_current_liabilities", "scale": 1, "type": "number", "label": "Current Liabilities (AUD M)", "unit": "AUD M", "cat": "Balance Sheet"},
    "total_liabilities": {"col": "u.total_liabilities", "scale": 1, "type": "number", "label": "Total Liabilities (AUD M)", "unit": "AUD M", "cat": "Balance Sheet"},
    "long_term_debt": {"col": "u.long_term_debt", "scale": 1, "type": "number", "label": "Long-term Debt (AUD M)", "unit": "AUD M", "cat": "Balance Sheet"},
    "retained_earnings": {"col": "u.retained_earnings", "scale": 1, "type": "number", "label": "Retained Earnings (AUD M)", "unit": "AUD M", "cat": "Balance Sheet"},
    "cfi": {"col": "u.cfi", "scale": 1, "type": "number", "label": "Investing Cash Flow (AUD M)", "unit": "AUD M", "cat": "Cash Flow"},
    "dividends_paid": {"col": "u.dividends_paid", "scale": 1, "type": "number", "label": "Dividends Paid (AUD M)", "unit": "AUD M", "cat": "Cash Flow"},

    # ── Profit growth (PBT) & sales growth prior year ────────────────────────────
    "sales_growth_prev_y": {"col": "u.sales_growth_prev_y", "scale": 0.01, "type": "number", "label": "Sales Growth (last yr) %", "unit": "%", "cat": "Growth"},
    "pbt_growth_1y": {"col": "u.pbt_growth_1y", "scale": 0.01, "type": "number", "label": "Pre-tax Profit Growth %", "unit": "%", "cat": "Growth"},
    "pbt_growth_prev_y": {"col": "u.pbt_growth_prev_y", "scale": 0.01, "type": "number", "label": "Pre-tax Profit Growth (last yr) %", "unit": "%", "cat": "Growth"},
    "pbt_cagr_3y": {"col": "u.pbt_cagr_3y", "scale": 0.01, "type": "number", "label": "Pre-tax Profit CAGR 3Y %", "unit": "%", "cat": "Growth"},
    "pbt_cagr_5y": {"col": "u.pbt_cagr_5y", "scale": 0.01, "type": "number", "label": "Pre-tax Profit CAGR 5Y %", "unit": "%", "cat": "Growth"},
    "pbt_cagr_7y": {"col": "u.pbt_cagr_7y", "scale": 0.01, "type": "number", "label": "Pre-tax Profit CAGR 7Y %", "unit": "%", "cat": "Growth"},
    "pbt_cagr_10y": {"col": "u.pbt_cagr_10y", "scale": 0.01, "type": "number", "label": "Pre-tax Profit CAGR 10Y %", "unit": "%", "cat": "Growth"},

    # ── Income Statement history (annual levels, AUD M) ──────────────────────────
    "revenue_fy0": {"col": "u.revenue_fy0", "scale": 1, "type": "number", "label": "Sales (FY0) (AUD M)", "unit": "AUD M", "cat": "Income Statement"},
    "revenue_fy1": {"col": "u.revenue_fy1", "scale": 1, "type": "number", "label": "Sales (last yr) (AUD M)", "unit": "AUD M", "cat": "Income Statement"},
    "revenue_fy3": {"col": "u.revenue_fy3", "scale": 1, "type": "number", "label": "Sales (3Y ago) (AUD M)", "unit": "AUD M", "cat": "Income Statement"},
    "revenue_fy5": {"col": "u.revenue_fy5", "scale": 1, "type": "number", "label": "Sales (5Y ago) (AUD M)", "unit": "AUD M", "cat": "Income Statement"},
    "revenue_fy7": {"col": "u.revenue_fy7", "scale": 1, "type": "number", "label": "Sales (7Y ago) (AUD M)", "unit": "AUD M", "cat": "Income Statement"},
    "revenue_fy10": {"col": "u.revenue_fy10", "scale": 1, "type": "number", "label": "Sales (10Y ago) (AUD M)", "unit": "AUD M", "cat": "Income Statement"},
    "gross_profit_fy0": {"col": "u.gross_profit_fy0", "scale": 1, "type": "number", "label": "Gross Profit (FY0) (AUD M)", "unit": "AUD M", "cat": "Income Statement"},
    "gross_profit_fy1": {"col": "u.gross_profit_fy1", "scale": 1, "type": "number", "label": "Gross Profit (last yr) (AUD M)", "unit": "AUD M", "cat": "Income Statement"},
    "gross_profit_fy3": {"col": "u.gross_profit_fy3", "scale": 1, "type": "number", "label": "Gross Profit (3Y ago) (AUD M)", "unit": "AUD M", "cat": "Income Statement"},
    "gross_profit_fy5": {"col": "u.gross_profit_fy5", "scale": 1, "type": "number", "label": "Gross Profit (5Y ago) (AUD M)", "unit": "AUD M", "cat": "Income Statement"},
    "gross_profit_fy7": {"col": "u.gross_profit_fy7", "scale": 1, "type": "number", "label": "Gross Profit (7Y ago) (AUD M)", "unit": "AUD M", "cat": "Income Statement"},
    "gross_profit_fy10": {"col": "u.gross_profit_fy10", "scale": 1, "type": "number", "label": "Gross Profit (10Y ago) (AUD M)", "unit": "AUD M", "cat": "Income Statement"},
    "pbt_fy0": {"col": "u.pbt_fy0", "scale": 1, "type": "number", "label": "Pre-tax Profit (FY0) (AUD M)", "unit": "AUD M", "cat": "Income Statement"},
    "pbt_fy1": {"col": "u.pbt_fy1", "scale": 1, "type": "number", "label": "Pre-tax Profit (last yr) (AUD M)", "unit": "AUD M", "cat": "Income Statement"},
    "pbt_fy3": {"col": "u.pbt_fy3", "scale": 1, "type": "number", "label": "Pre-tax Profit (3Y ago) (AUD M)", "unit": "AUD M", "cat": "Income Statement"},
    "pbt_fy5": {"col": "u.pbt_fy5", "scale": 1, "type": "number", "label": "Pre-tax Profit (5Y ago) (AUD M)", "unit": "AUD M", "cat": "Income Statement"},
    "pbt_fy7": {"col": "u.pbt_fy7", "scale": 1, "type": "number", "label": "Pre-tax Profit (7Y ago) (AUD M)", "unit": "AUD M", "cat": "Income Statement"},
    "pbt_fy10": {"col": "u.pbt_fy10", "scale": 1, "type": "number", "label": "Pre-tax Profit (10Y ago) (AUD M)", "unit": "AUD M", "cat": "Income Statement"},
    "net_profit_fy0": {"col": "u.net_profit_fy0", "scale": 1, "type": "number", "label": "Net Profit (FY0) (AUD M)", "unit": "AUD M", "cat": "Income Statement"},
    "net_profit_fy1": {"col": "u.net_profit_fy1", "scale": 1, "type": "number", "label": "Net Profit (last yr) (AUD M)", "unit": "AUD M", "cat": "Income Statement"},
    "net_profit_fy3": {"col": "u.net_profit_fy3", "scale": 1, "type": "number", "label": "Net Profit (3Y ago) (AUD M)", "unit": "AUD M", "cat": "Income Statement"},
    "net_profit_fy5": {"col": "u.net_profit_fy5", "scale": 1, "type": "number", "label": "Net Profit (5Y ago) (AUD M)", "unit": "AUD M", "cat": "Income Statement"},
    "net_profit_fy7": {"col": "u.net_profit_fy7", "scale": 1, "type": "number", "label": "Net Profit (7Y ago) (AUD M)", "unit": "AUD M", "cat": "Income Statement"},
    "net_profit_fy10": {"col": "u.net_profit_fy10", "scale": 1, "type": "number", "label": "Net Profit (10Y ago) (AUD M)", "unit": "AUD M", "cat": "Income Statement"},
}

# ── Category display order ────────────────────────────────────────────────────
# Controls the order in which category groups appear in the filter-builder
# dropdown on the frontend.  Categories not listed here sort alphabetically
# at the end.

CATEGORY_ORDER: list[str] = [
    "Market Data",        # Sector, industry, index membership, stock type
    "Price",              # Price, market cap, EV, 52W high/low, volume ratio
    "Valuation",          # P/E, P/B, EV/EBITDA, FCF yield, …
    "Profitability",      # Margins, ROE, ROA, ROCE, EPS
    "Quality",            # Avg ROE/ROA/ROCE 3Y & 5Y, Piotroski, Altman, …
    "Growth",             # Revenue / EPS / EBITDA growth rates (1Y, 3Y CAGR, …)
    "Financial Strength", # Debt ratios, liquidity, coverage
    "Financial Health",   # Net debt, total debt, cash, FCF/CFO
    "Income Statement",   # COGS, EBIT, tax, interest, depreciation (+ history)
    "Balance Sheet",      # Receivables, inventory, goodwill, PP&E, liabilities
    "Cash Flow",          # Investing CF, dividends paid
    "Dividends",          # Yield, grossed-up yield, franking, payout, CAGR
    "Returns",            # Price returns over various time horizons
    "Technicals",         # RSI, MACD, SMA, momentum, volatility, beta
    "REIT",               # NTA, gearing, WALE, MER
    "Mining",             # AISC
]


# OPERATOR_MAP lived here: a second operator vocabulary, in the route, mapping
# gt/gte/lt/lte/eq/neq/in to SQL. It was defined once and referenced nowhere.
#
# Removed with the "in list" option because it is the same hazard that caused
# the neq bug in v11.2.29: two lists for one concept, neither aware of the
# other, so the API offered `neq` while the compiler knew only `ne` and every
# customer's "≠" filter reached Postgres as the literal word. A dead second
# vocabulary is that bug waiting to be wired up -- and this one still claimed
# to support `in`, which nothing implements.
#
# The single source is OPERATORS in compute/engine/screen_sql.py, and
# test_every_operator_the_ui_offers_compiles holds the two in agreement.

# Columns allowed in ORDER BY (must be real columns, not expressions)
# Note: expression-based fields (above_sma*, golden_cross, bb_pct, bb_width, etc.)
# and TODO schema columns are excluded — unknown sort_by falls back to market_cap.
SORTABLE_COLS: dict[str, str] = {
    # Identity
    "asx_code":           "u.asx_code",
    "company_name":       "u.company_name",
    # Price
    "price":              "u.price",
    "market_cap":         "u.market_cap",
    "enterprise_value":   "u.ev",
    "volume":             "u.volume",
    "avg_volume_20d":     "u.avg_volume_20d",
    "dollar_volume_avg_20d": "u.dollar_volume_avg_20d",
    "shares_outstanding": "u.shares_outstanding",
    "high_52w":           "u.high_52w",
    "low_52w":            "u.low_52w",
    # Valuation
    "pe_ratio":           "u.pe_ratio",
    "forward_pe":         "u.forward_pe",
    "peg_ratio":          "u.peg_ratio",
    "price_to_book":      "u.price_to_book",
    "price_to_sales":     "u.price_to_sales",
    "price_to_fcf":       "u.price_to_fcf",
    "ev_to_ebitda":       "u.ev_to_ebitda",
    "ev_to_revenue":      "u.ev_to_revenue",
    "ev_to_ebit":         "u.ev_to_ebit",
    "graham_number":      "u.graham_number",
    "fcf_yield":          "u.fcf_yield",
    # Dividends
    "dividend_yield":     "u.dividend_yield",
    "grossed_up_yield":   "u.grossed_up_yield",
    "franking_pct":       "u.franking_pct",
    "payout_ratio":       "u.payout_ratio",
    "dps":                "u.dps_ttm",
    "dividend_cagr_3y":   "u.dividend_cagr_3y",
    "dividend_consecutive_yrs": "u.dividend_consecutive_yrs",
    # Profitability
    "gross_margin":       "u.gross_margin",
    "ebitda_margin":      "u.ebitda_margin",
    "net_margin":         "u.net_margin",
    "operating_margin":   "u.operating_margin",
    "roe":                "u.roe",
    "roa":                "u.roa",
    "roce":               "u.roce",
    "avg_roe_3y":         "u.avg_roe_3y",
    "avg_roic_3y":        "u.avg_roic_3y",
    "avg_roic_5y":        "u.avg_roic_5y",
    "capital_efficiency_score": "u.capital_efficiency_score",
    "ocf_margin":         "u.ocf_margin",
    "fcf_margin":         "u.fcf_margin",
    "capex_intensity":    "u.capex_intensity",
    # Per-Share
    "eps":                "u.eps_fy0",
    "eps_fy0":            "u.eps_fy0",
    "eps_fy1":            "u.eps_fy1",
    "book_value_per_share":"u.book_value_per_share",
    # Growth
    "revenue":            "u.revenue_ttm",
    "net_income":         "u.net_profit_fy0",
    "revenue_growth_1y":  "u.revenue_growth_1y",
    "revenue_growth_3y_cagr": "u.revenue_growth_3y_cagr",
    "revenue_cagr_5y":    "u.revenue_cagr_5y",
    "earnings_growth_1y": "u.earnings_growth_1y",
    "earnings_growth_3y_cagr": "u.earnings_growth_3y_cagr",
    "eps_growth_3y_cagr": "u.eps_growth_3y_cagr",
    "eps_cagr_5y":        "u.eps_cagr_5y",
    "revenue_growth_yoy_q": "u.revenue_growth_yoy_q",
    "eps_growth_yoy_q":   "u.eps_growth_yoy_q",
    "revenue_growth_hoh": "u.revenue_growth_hoh",
    "net_income_growth_hoh": "u.net_income_growth_hoh",
    "eps_growth_hoh":     "u.eps_growth_hoh",
    "net_income_growth_yoy_q": "u.net_income_growth_yoy_q",
    "ebitda_growth_1y":   "u.ebitda_growth_1y",
    "fcf_growth_1y":      "u.fcf_growth_1y",
    "eps_growth_1y":      "u.eps_growth_1y",
    "revenue_cagr_7y":    "u.revenue_cagr_7y",
    "revenue_cagr_10y":   "u.revenue_cagr_10y",
    "net_income_cagr_5y": "u.net_income_cagr_5y",
    "ebitda_cagr_3y":     "u.ebitda_cagr_3y",
    "ebitda_cagr_5y":     "u.ebitda_cagr_5y",
    "fcf_cagr_3y":        "u.fcf_cagr_3y",
    "fcf_cagr_5y":        "u.fcf_cagr_5y",
    "dividend_cagr_5y":   "u.dividend_cagr_5y",
    "bvps_cagr_3y":       "u.bvps_cagr_3y",
    "bvps_cagr_5y":       "u.bvps_cagr_5y",
    "momentum_3m":        "u.momentum_3m",
    "momentum_6m":        "u.momentum_6m",
    # Financial Health
    "debt_to_equity":     "u.debt_to_equity",
    "current_ratio":      "u.current_ratio",
    "debt_to_assets":     "u.debt_to_assets",
    "lt_debt_to_capital": "u.lt_debt_to_capital",
    "net_debt":           "u.net_debt",
    "total_debt":         "u.total_debt",
    "fcf_fy0":            "u.fcf_fy0",
    "cfo_fy0":            "u.cfo_fy0",
    # Tier 3 inline calculations
    "price_to_52w_high":  "u.price_to_52w_high",
    "price_to_52w_low":   "u.price_to_52w_low",
    "fcf_per_share":      "u.fcf_per_share",
    "ocf_per_share":      "u.ocf_per_share",
    "revenue_per_share":  "u.revenue_per_share",
    "working_capital":    "u.working_capital",
    # Factor Scores
    "multibagger_potential_score": "u.multibagger_potential_score",
    "mb_valid_weight_pct": "u.mb_valid_weight_pct",
    "composite_score":    "u.composite_score",
    "value_score":        "u.value_score",
    "quality_score":      "u.quality_score",
    "growth_score":       "u.growth_score",
    "momentum_score":     "u.momentum_score",
    "income_score":       "u.income_score",
    # Quality
    "piotroski_f_score":  "u.piotroski_f_score",
    "altman_z_score":     "u.altman_z_score",
    "ocf_to_net_profit":  "u.ocf_to_net_profit",
    "fcf_payout_ratio":   "u.fcf_payout_ratio",
    "eps_volatility_5y":  "u.eps_volatility_5y",
    "fcf_positive_years": "u.fcf_positive_years",
    "earnings_stability_score": "u.earnings_stability_score",
    "percent_insiders":   "u.percent_insiders",
    "percent_institutions": "u.percent_institutions",
    "short_pct":          "u.short_pct",
    "short_interest_chg_1w": "u.short_interest_chg_1w",
    "shares_dilution_3y": "u.shares_dilution_3y",
    "analyst_count":      "u.analyst_count",
    "analyst_buy_pct":    "u.analyst_buy_pct",
    "analyst_consensus_score": "u.analyst_consensus_score",
    # Quality / Rolling Averages
    "avg_roe_5y":              "u.avg_roe_5y",
    "avg_roa_3y":              "u.avg_roa_3y",
    "avg_roa_5y":              "u.avg_roa_5y",
    "avg_roce_3y":             "u.avg_roce_3y",
    "avg_roce_5y":             "u.avg_roce_5y",
    "avg_gross_margin_3y":     "u.avg_gross_margin_3y",
    "avg_gross_margin_5y":     "u.avg_gross_margin_5y",
    "avg_ebitda_margin_3y":    "u.avg_ebitda_margin_3y",
    "avg_ebitda_margin_5y":    "u.avg_ebitda_margin_5y",
    "avg_operating_margin_3y": "u.avg_operating_margin_3y",
    "avg_operating_margin_5y": "u.avg_operating_margin_5y",
    "avg_net_margin_3y":       "u.avg_net_margin_3y",
    "avg_net_margin_5y":       "u.avg_net_margin_5y",
    "avg_eps_growth_3y":       "u.avg_eps_growth_3y",
    "avg_eps_growth_5y":       "u.avg_eps_growth_5y",
    # Technicals
    "rsi_14":             "u.rsi_14",
    "rsi_21":             "u.rsi_21",
    "adx_14":             "u.adx_14",
    "sma_20":             "u.sma_20",
    "sma_50":             "u.sma_50",
    "sma_200":            "u.sma_200",
    "ema_20":             "u.ema_20",
    "bb_pct":             "u.bb_pct",
    "stoch_k":            "u.stoch_k",
    "stoch_d":            "u.stoch_d",
    "dma50_ratio":        "u.dma50_ratio",
    "dma200_ratio":       "u.dma200_ratio",
    "relative_volume":    "u.relative_volume",
    "volatility_20d":     "u.volatility_20d",
    "volatility_60d":     "u.volatility_60d",
    "beta_1y":            "u.beta_1y",
    "sharpe_1y":          "u.sharpe_1y",
    "drawdown_from_ath":  "u.drawdown_from_ath",
    # Returns
    "return_1w":          "u.return_1w",
    "return_1m":          "u.return_1m",
    "return_3m":          "u.return_3m",
    "return_6m":          "u.return_6m",
    "return_1y":          "u.return_1y",
    "return_ytd":         "u.return_ytd",
    "return_2y":          "u.return_2y",
    "return_3y":          "u.return_3y",
    "return_4y":          "u.return_4y",
    "return_5y":          "u.return_5y",
    "return_6y":          "u.return_6y",
    "return_7y":          "u.return_7y",
    "return_8y":          "u.return_8y",
    "return_9y":          "u.return_9y",
    "return_10y":         "u.return_10y",
    "return_15y":         "u.return_15y",
}


# One field definition, derived from the two maps above rather than retyped.
# ALLOWED_FIELDS and SORTABLE_COLS remain the source of truth for their own
# contents; FIELD_REGISTRY is what every consumer resolves through, so a field
# cannot be filterable under one spelling and sortable under another.
FIELD_REGISTRY = build_registry(ALLOWED_FIELDS, SORTABLE_COLS)


def _typed_from_filters(req: ScreenerRequest) -> ParsedQuery:
    """A filter list is a conjunction. Making that explicit is the point of
    the tree — a flat list was always an implicit AND."""
    criteria = tuple(
        TypedCriterion(f.field.lower(), CriterionType.REQUIRED,
                       f.operator.value, f.value)
        for f in req.filters)
    ordering = Ordering(req.sort_by.lower(),
                        Direction.DESC if req.sort_dir.lower() == "desc"
                        else Direction.ASC)
    return ParsedQuery(expression=AllOf(criteria) if criteria else None,
                       ordering=ordering)


@dataclass(frozen=True)
class Snapshot:
    """One request's logical snapshot, resolved once and carried throughout.

    Filtering and projection need different failure policies over the same
    resolution. Asking a governed question without a contract is unanswerable
    and refuses; projecting one is answerable and degrades. Resolving twice to
    serve those two policies would reintroduce exactly the mid-request race
    ScreenPlan removed — a compute finishing between the two calls would give
    one response a filtered set from one snapshot and decoded values from
    another, each internally valid and mutually inconsistent.

    The invariant:

        Every governed value leaving a screener response is projected through
        the same logical snapshot that governed the request; when no validated
        snapshot exists, projection degrades explicitly rather than exposing
        stored observations.
    """

    scope: Optional[RunScope]
    reason: str = ""

    @property
    def available(self) -> bool:
        return self.scope is not None

    @property
    def run_ids(self) -> Optional[tuple]:
        """None means no contract, which projection reads as 'withhold'."""
        return self.scope.run_ids if self.scope else None

    @property
    def identifier(self) -> Optional[str]:
        return self.scope.snapshot if self.scope else None

    @property
    def model_version(self) -> str:
        """The version whose governed set the projection applies.

        From the resolved contract when there is one, so a response never
        decodes states under a version other than the one its rows were
        written under. LATEST is the fallback only when there is no contract,
        where it decides nothing but which metrics to withhold.
        """
        if self.scope is not None and self.scope.contract:
            return self.scope.contract[0]
        return LATEST_MODEL_VERSION

    def for_filtering(self, parsed: ParsedQuery) -> Optional[RunScope]:
        """The scope the *query* runs under, which is not always this one.

        None for an ungoverned query even when a contract exists. Universe
        membership and governed projection are separate concerns:

            membership    ordinary SQL, no compute_run predicate
            projection    the resolved snapshot, applied row by row

        Passing the scope here would collapse them, putting a compute_run_id
        predicate on `sector = Financials ORDER BY market_cap` so a newly
        listed company not yet through a factor-model run would silently
        vanish from results it belongs in. It stays in the result and loses
        its governed fields to an explicit cause instead — discovery
        completeness preserved without weakening correctness.

        A governed query is the other case: there, the contract genuinely does
        decide which rows can be compared, so the scope constrains the query.
        """
        if not parsed.requires_run_scope:
            return None
        if self.scope is None:
            raise HTTPException(
                status_code=503,
                detail=f"Governed metrics are unavailable: {self.reason}")
        return self.scope

    def expected(self, fields) -> dict:
        """The governed outputs a given surface promises.

        Per surface, not global: ScreenerRow and the CSV column list advertise
        different governed subsets, and a projector holding the wrong one
        would either miss a field or demand one the query never needed.
        """
        return expected_outputs(self.model_version, fields)

    def project(self, rows) -> list[ScreenerRow]:
        """Stored rows as served rows, all under this one snapshot."""
        promised = self.expected(ScreenerRow.model_fields)
        out = []
        for row in rows:
            values, states = project_row(dict(row),
                                         model_version=self.model_version,
                                         run_ids=self.run_ids,
                                         expected=promised)
            out.append(ScreenerRow(**values, metric_states=states))
        return out

    def project_dicts(self, rows, fields=None) -> list[dict]:
        """The same projection, in dicts rather than ScreenerRow.

        AI Query scores, sorts and paginates its rows before serialising
        them, so it needs mapping semantics that a pydantic model does not
        give. The container is the only difference: the projection is this
        one, so a governed value leaving AI Query obeys the contract that
        governed its request, exactly as it does through `project`.

        Without this, the only way for that route to keep dicts was to skip
        projection — which is what it did, and why it served stored
        observations the screener withholds.
        """
        promised = self.expected(fields or ScreenerRow.model_fields)
        out = []
        for row in rows:
            values, states = project_row(dict(row),
                                         model_version=self.model_version,
                                         run_ids=self.run_ids,
                                         expected=promised)
            projected = dict(values)
            projected["metric_states"] = states
            out.append(projected)
        return out

    def projected_values(self, row, fields) -> dict:
        """The numeric side alone, for CSV, which has nowhere to put a state.

        An empty cell is a lossy rendering of a withheld metric — it cannot
        distinguish "not meaningful for a bank" from "the feed is stale" the
        way the JSON payload can. It is still the right answer, because the
        alternative is a number that is wrong, written into a file the user
        keeps and may analyse long after the contract that withheld it.
        """
        values, _ = project_row(dict(row), model_version=self.model_version,
                                run_ids=self.run_ids,
                                expected=self.expected(fields))
        return values


async def resolve_snapshot(db) -> Snapshot:
    """The single resolution a request owns, before any statement."""
    scope, reason = await _validated_scope(db)
    return Snapshot(scope, reason)


async def scope_for_request(db, req: ScreenerRequest):
    """(scope, snapshot) for a ScreenerRequest, resolved as this route does.

    Exists because a second caller got it wrong by omission.
    `build_screener_sql` takes `scope=None` as a default, and a route that
    simply does not pass one compiles nothing: `plan_screen` refuses a
    governed read without a contract, which is correct, and the caller sees
    an exception rather than a missing argument.

    `app/api/v1/routes/ai.py` never passed a scope, so every AI Query that
    touched a governed metric raised

        this query reads governed metrics and no validated run scope was
        resolved; an absent sidecar entry cannot be read as APPLICABLE
        outside a known contract

    which its `except Exception` reported to the customer as "Database error
    running the screen." The feature was unusable for most queries, and the
    deploy smoke that would have caught it is opt-in.

    `for_filtering` rather than the bare scope, deliberately: an ungoverned
    query must NOT carry a compute_run predicate, or a newly listed company
    silently vanishes from results it belongs in. See that method.

    Field errors are raised as the HTTP status they mean, so a caller that
    wraps this in a broad handler still reports "unknown field" as 400 and
    not as a database fault.
    """
    parsed = _typed_from_filters(req)
    try:
        parsed = canonicalise(parsed, FIELD_REGISTRY)
    except WithdrawnField as exc:
        raise HTTPException(status_code=422, detail={
            "error": "filter_unavailable",
            "field": exc.field,
            "message": str(exc),
            "reason": exc.reason,
        })
    except UnknownField as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    snapshot = await resolve_snapshot(db)
    return snapshot.for_filtering(parsed), snapshot


async def _why_no_validated_run(db) -> str:
    """Which of several different situations produced "no snapshot".

    An operator reading a 503 needs to distinguish "nothing has been computed"
    from "a run was attempted and never published" — the first is a schedule
    question and the second is a correctness one. Answering both with the same
    sentence sends people to the wrong place.

    Best-effort: a failure here must not turn a clean 503 into a 500, so the
    generic answer is returned rather than raised.
    """
    try:
        row = (await db.execute(text(ATTEMPTED_RUNS_SQL_TEXT),
                                {"supported": list(GOVERNED_METRICS.keys())})
               ).fetchone()
    except SQLAlchemyError:
        await db.rollback()
        return ("no validated compute run; the canonical recompute has not "
                "run on this database.")

    attempted, finalised, supported = (row[0] or 0), (row[1] or 0), (row[2] or 0)

    if not attempted:
        return ("no compute run has been attempted; the canonical recompute "
                "has not run on this database.")
    if not supported:
        return (f"{attempted} compute run(s) exist, none under a factor model "
                f"this build can interpret. Serving them would mean reading "
                f"values whose semantics are unknown.")
    if not finalised:
        return (f"{attempted} compute run(s) were attempted and none reached "
                f"publication. A run is published only after every required "
                f"producer stage proved it covered its own source population "
                f"and the persisted rows validated. The runs and their stage "
                f"evidence are in screener.compute_run_stages.")
    return ("compute runs exist and are finalised, but none satisfies the "
            "publication contract for this build — check required stage "
            "successes and persistence_violations on the newest run.")


async def _validated_scope(db) -> tuple[Optional[RunScope], str]:
    """One resolution, shared, returning (scope, why-it-is-absent).

    The reason is carried rather than discarded because the two ways to have
    no contract are different operational states — the migration has not run,
    or it has and the canonical recompute has not — and an operator reading a
    503 needs to know which.
    """
    try:
        # Each run is validated against the requirements of the plan it was
        # OPENED under, read from its own immutable plan_name -- never against
        # one static tuple.
        #
        # The static tuple included yearly_compute, which DAILY_CANONICAL
        # deliberately never runs. Every daily run would have published
        # correctly and then been invisible here, and the product would have
        # gone on serving an older snapshot while every log line said the run
        # succeeded.
        #
        # The JOIN is inner, so a run whose plan_name this build does not know
        # is not served. That is the right default: an unrecognised plan is a
        # publication contract this build cannot evaluate, and serving it would
        # mean trusting evidence against requirements nobody can name.
        rows = await db.execute(text(VALIDATED_RUNS_SQL_TEXT),
                                {"supported": list(GOVERNED_METRICS.keys()),
                                 "plan_requirements": json.dumps(
                                     plan_requirements()),
                                 "limit": 8})
        fetched = rows.fetchall()
    except SQLAlchemyError as exc:
        # screener.compute_runs does not exist until the P0-A migration runs,
        # and until the first canonical recompute it is empty. Both are
        # ordinary pre-rollout states, not faults — but an uncaught
        # ProgrammingError here is a 500 with a stack trace on every governed
        # query, which is a worse answer than the honest one.
        #
        # The rollback matters as much as the catch: after a failed statement
        # Postgres aborts the transaction, and every later statement in this
        # session fails with InFailedSqlTransaction. Without it a single
        # missing table turns one bad request into a broken connection.
        await db.rollback()
        log.warning("Run-scope resolution failed; governed metrics "
                    "unavailable: %s", exc)
        return None, ("the applicability contract has not been provisioned "
                      "on this database yet.")

    try:
        runs = [ValidatedRun(r[0], r[1], tuple(r[2] or ()), validated=True,
                             detail=r[3])
                for r in fetched]
        if not runs:
            return None, await _why_no_validated_run(db)
        newest = runs[0].contract_key
        return RunScope.from_validated_runs(
            [r for r in runs if r.contract_key == newest]), ""
    except CompileError as exc:
        log.warning("Run scope refused: %s", exc)
        return None, str(exc)


def _plan_for(req, scope):
    """Typed query -> canonical fields -> plan. The single semantic route.

    An explicitly supplied unknown sort is a 400. An omitted sort_by is not an
    error: removing the silent market_cap fallback must not become an
    API-breaking requirement for clients that legitimately omit it, so the
    schema default still applies.
    """
    parsed = _typed_from_filters(req)
    try:
        parsed = canonicalise(parsed, FIELD_REGISTRY)
    except WithdrawnField as exc:
        raise HTTPException(status_code=422, detail={
            "error": "filter_unavailable",
            "field": exc.field,
            "message": str(exc),
            "reason": exc.reason,
        })
    except UnknownField as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    try:
        return plan_screen(parsed, FIELD_REGISTRY, scope,
                           dialect="postgres", table_alias="u",
                           paramstyle="named")
    except UnknownOperator as exc:
        # The request is the problem and retrying will not help. 503 here
        # would tell the client to come back later for an operator we are
        # never going to support.
        raise HTTPException(status_code=400, detail=str(exc))
    except ComparisonUnsupported as exc:
        # A capability this build does not have, not a transient failure.
        # 503 would invite a retry for something no amount of waiting
        # supplies.
        raise HTTPException(
            status_code=422,
            detail=_query_error(ERROR_COMPARISON_UNSUPPORTED, exc))
    except CompileError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


def build_screener_sql(req: ScreenerRequest, scope=None,
                       sidecar: bool = False) -> tuple[str, str, dict]:
    """
    Build COUNT + DATA queries from the filter list.
    Queries screener.universe directly — no JOINs.
    Returns (count_sql, data_sql, params).

    ``sidecar`` selects the applicability columns the projection decodes. It
    is off by default because those columns do not exist until the P0-A
    migration runs, and selecting them unconditionally would turn every
    pre-migration screen into an UndefinedColumn 500.
    """
    plan = _plan_for(req, scope)
    contract_cols = ", u.metric_states, u.compute_run_id" if sidecar else ""
    where = _membership_where(plan)
    params = dict(plan.params)

    sort_expr = plan.order_column or "u.market_cap"
    sort_dir  = plan.order_direction

    # Ranking participation decides a member's POSITION, never its presence.
    # The count below answers membership; the data query must answer the same
    # question or the page contradicts its own header.
    #
    # This clause used to read `{where} AND {plan.order_applicable}`, which
    # made the two disagree. Sorting by a metric no member can be evaluated
    # for returned an empty page under a non-zero count — the customer saw
    # "9 stocks matched" directly above "No stocks match your filters", and
    # four presets sorting on piotroski_f_score returned nothing whatever
    # their filters said. Non-participants now stay in the result set and
    # sort after every ranked company; see ScreenPlan.page_sql.
    #
    order_by = _order_by(plan, sort_expr, sort_dir)

    count_sql = f"SELECT COUNT(*) FROM screener.universe u WHERE {where}"

    data_sql = f"""
        SELECT
            -- Identity
            u.asx_code, u.company_name, u.sector, u.industry, u.stock_type, u.status,
            -- NOT coalesced. 563 universe rows have never been classified,
            -- and FALSE here claimed we had checked. The index flags below
            -- keep their COALESCE: absence from a closed-world index list is
            -- real evidence of non-membership; absence of an industry is not.
            u.is_reit, u.is_miner,
            COALESCE(u.is_asx200, FALSE) AS is_asx200, COALESCE(u.is_asx300, FALSE) AS is_asx300,

            -- Price
            u.price, u.high_52w, u.low_52w, u.volume, u.avg_volume_20d, u.market_cap,

            -- Valuation
            u.pe_ratio, u.forward_pe, u.price_to_book, u.price_to_sales,
            u.ev_to_ebitda, u.peg_ratio, u.price_to_fcf, u.fcf_yield,

            -- Dividends
            u.dividend_yield, u.grossed_up_yield, u.franking_pct,
            u.dps_ttm, u.payout_ratio, u.dividend_consecutive_yrs, u.dividend_cagr_3y,

            -- Profitability
            u.gross_margin, u.ebitda_margin, u.net_margin, u.operating_margin,
            u.roe, u.roa, u.roce, u.avg_roe_3y,

            -- Per-share
            u.eps_fy0,

            -- Growth
            u.revenue_growth_1y, u.revenue_growth_3y_cagr, u.revenue_cagr_5y,
            u.revenue_cagr_7y, u.revenue_cagr_10y,
            u.earnings_growth_1y, u.earnings_growth_3y_cagr,
            u.eps_growth_1y, u.eps_growth_3y_cagr, u.eps_cagr_5y,
            u.ebitda_growth_1y, u.fcf_growth_1y, u.net_income_cagr_5y,
            u.revenue_growth_yoy_q, u.eps_growth_yoy_q,
            u.revenue_growth_hoh, u.net_income_growth_hoh, u.eps_growth_hoh,

            -- Balance Sheet
            u.debt_to_equity, u.current_ratio, u.net_debt, u.total_debt,
            u.book_value_per_share, u.total_assets, u.total_equity,
            u.fcf_fy0, u.cfo_fy0,

            -- Governed, and previously unselected. See the note in the batch
            -- SELECT: promised-but-unfetched is an application defect, and
            -- inside a contract it raises rather than degrading.
            u.net_debt_to_ebitda, u.interest_coverage, u.working_capital,
            u.asset_turnover,

            -- The longer horizons. V2 governs every horizon CAGR, so the six
            -- that only ever appeared in the field catalogue must be fetched
            -- like the rest of them.
            u.ebitda_cagr_3y, u.ebitda_cagr_5y,
            u.fcf_cagr_3y, u.fcf_cagr_5y,
            u.bvps_cagr_3y, u.bvps_cagr_5y,

            -- Factor Scores
            u.composite_score, u.value_score, u.quality_score,
            u.growth_score, u.momentum_score, u.income_score,

            -- Multibagger potential, plus the two audit fields. Coverage and
            -- version are not filterable; they travel with the row so a support
            -- question about a specific score can be answered without a query.
            u.multibagger_potential_score, u.mb_valid_weight_pct,
            u.multibagger_version,

            -- Quality Scores & rolling averages
            u.piotroski_f_score, u.altman_z_score,
            u.avg_roe_5y, u.avg_roa_3y, u.avg_roa_5y,
            u.avg_roce_3y, u.avg_roce_5y,
            u.avg_roic_3y, u.avg_roic_5y,
            u.avg_gross_margin_3y, u.avg_gross_margin_5y,
            u.avg_ebitda_margin_3y, u.avg_ebitda_margin_5y,
            u.avg_operating_margin_3y, u.avg_operating_margin_5y,
            u.avg_net_margin_3y, u.avg_net_margin_5y,
            u.avg_eps_growth_3y, u.avg_eps_growth_5y,
            u.roic,
            u.percent_insiders, u.percent_institutions, u.short_pct,

            -- Technicals
            u.rsi_14, u.adx_14, u.macd, u.macd_signal,
            u.sma_20, u.sma_50, u.sma_200, u.ema_20,
            u.bb_upper, u.bb_lower, u.atr_14, u.obv,
            u.volatility_20d, u.volatility_60d, u.beta_1y, u.sharpe_1y,

            -- Returns
            u.return_1w, u.return_1m, u.return_3m, u.return_6m,
            u.return_1y, u.return_ytd,
            u.return_2y, u.return_3y, u.return_4y, u.return_5y,
            u.return_6y, u.return_7y, u.return_8y, u.return_9y, u.return_10y,
            u.drawdown_from_ath,

            -- Metadata
            u.price_date, u.universe_built_at{contract_cols}

        FROM screener.universe u
        WHERE {where}
        ORDER BY {order_by}
        LIMIT :_limit OFFSET :_offset
    """

    return count_sql, data_sql, params


# ── POST /screener/batch ─────────────────────────────────────────────────────

@router.post("/batch", response_model=list[ScreenerRow])
async def batch_screener(
    codes: list[str] = Body(
        ...,
        min_length=1,
        max_length=50,
        embed=True,
        description="List of ASX codes (max 50) to fetch screener data for",
        example=["CBA", "BHP", "ANZ"],
    ),
    db: AsyncSession = Depends(get_db),
):
    """
    Returns screener.universe rows for a specific list of ASX codes.
    Used by the watchlist page to show live prices and key metrics.
    Input order is preserved in the response.

    Governed metrics pass through the same applicability contract the screener
    filters on, so a watchlist cannot show a value the screener would refuse to
    rank. Without a provisioned contract the governed metrics are withheld with
    a stated reason and the prices are still served: a watchlist that refuses
    the whole page because one metric is uninterpretable is a worse answer.
    """
    if not codes:
        return []

    # Deduplicate while preserving order
    seen: set[str] = set()
    unique: list[str] = []
    for c in codes:
        u = c.strip().upper()
        if u and u not in seen:
            seen.add(u)
            unique.append(u)

    if not unique:
        return []

    # Build IN clause and CASE-based ORDER BY with individual named parameters.
    # asyncpg does not reliably convert Python lists to PG arrays in text() queries,
    # so we avoid ANY(:array) and array_position() entirely.
    placeholders = ", ".join(f":c{i}" for i in range(len(unique)))
    order_cases  = "\n            ".join(
        f"WHEN :c{i} THEN {i}" for i in range(len(unique))
    )
    params = {f"c{i}": code for i, code in enumerate(unique)}

    # Resolved before the SELECT is built, because it decides whether the
    # sidecar columns exist to be selected at all. Pre-migration they do not,
    # and asking for them would be an UndefinedColumn 500 on the watchlist —
    # the same class of failure the screener's 503 path already avoids.
    snapshot = await resolve_snapshot(db)
    contract_cols = (", u.metric_states, u.compute_run_id"
                     if snapshot.available else "")

    sql = f"""
        SELECT
            u.asx_code, u.company_name, u.sector, u.industry, u.stock_type, u.status,
            -- NOT coalesced. 563 universe rows have never been classified,
            -- and FALSE here claimed we had checked. The index flags below
            -- keep their COALESCE: absence from a closed-world index list is
            -- real evidence of non-membership; absence of an industry is not.
            u.is_reit, u.is_miner,
            COALESCE(u.is_asx200, FALSE) AS is_asx200, COALESCE(u.is_asx300, FALSE) AS is_asx300,
            u.price, u.high_52w, u.low_52w, u.volume, u.avg_volume_20d, u.market_cap,
            u.pe_ratio, u.forward_pe, u.price_to_book, u.price_to_sales,
            u.ev_to_ebitda, u.peg_ratio, u.price_to_fcf, u.fcf_yield,
            u.dividend_yield, u.grossed_up_yield, u.franking_pct,
            u.dps_ttm, u.payout_ratio, u.dividend_consecutive_yrs, u.dividend_cagr_3y,
            u.gross_margin, u.ebitda_margin, u.net_margin, u.operating_margin,
            u.roe, u.roa, u.roce, u.avg_roe_3y,
            u.revenue_growth_1y, u.revenue_growth_3y_cagr, u.revenue_cagr_5y,
            u.earnings_growth_1y, u.earnings_growth_3y_cagr, u.eps_growth_3y_cagr,
            u.revenue_growth_yoy_q, u.eps_growth_yoy_q,
            u.revenue_growth_hoh, u.net_income_growth_hoh, u.eps_growth_hoh,
            u.debt_to_equity, u.current_ratio, u.net_debt, u.total_debt,
            u.book_value_per_share, u.total_assets, u.total_equity,
            u.fcf_fy0, u.cfo_fy0,
            u.piotroski_f_score, u.altman_z_score,
            u.percent_insiders, u.percent_institutions, u.short_pct,

            -- Governed fields ScreenerRow advertises. Inside a validated
            -- contract every one of these must be fetched or the projector
            -- raises MissingProjectedColumn: a field the response promises
            -- and the query omits is an application defect, not a claim that
            -- the company has no data. Gate A found them arriving null with
            -- no cause because nothing selected them.
            u.net_debt_to_ebitda, u.interest_coverage, u.working_capital,
            u.asset_turnover, u.roic,
            u.revenue_cagr_7y, u.revenue_cagr_10y, u.net_income_cagr_5y,
            u.eps_cagr_5y, u.ebitda_cagr_3y, u.ebitda_cagr_5y,
            u.fcf_cagr_3y, u.fcf_cagr_5y, u.bvps_cagr_3y, u.bvps_cagr_5y,
            u.composite_score, u.value_score, u.quality_score,
            u.growth_score, u.momentum_score, u.income_score,
            u.avg_roe_5y, u.avg_roa_3y, u.avg_roa_5y,
            u.avg_roce_3y, u.avg_roce_5y, u.avg_roic_3y, u.avg_roic_5y,
            u.avg_gross_margin_3y, u.avg_gross_margin_5y,
            u.avg_ebitda_margin_3y, u.avg_ebitda_margin_5y,
            u.avg_operating_margin_3y, u.avg_operating_margin_5y,
            u.avg_net_margin_3y, u.avg_net_margin_5y,
            u.avg_eps_growth_3y, u.avg_eps_growth_5y,
            u.rsi_14, u.adx_14, u.macd, u.macd_signal,
            u.sma_20, u.sma_50, u.sma_200, u.ema_20,
            u.bb_upper, u.bb_lower, u.atr_14, u.obv,
            u.volatility_20d, u.volatility_60d, u.beta_1y, u.sharpe_1y,
            u.return_1w, u.return_1m, u.return_3m, u.return_6m,
            u.return_1y, u.return_ytd, u.return_3y, u.return_5y,
            u.drawdown_from_ath,
            u.price_date, u.universe_built_at{contract_cols}
        FROM screener.universe u
        WHERE u.asx_code IN ({placeholders})
        ORDER BY
            CASE u.asx_code
            {order_cases}
            ELSE {len(unique)}
            END
    """
    result = await db.execute(text(sql), params)
    rows = result.mappings().all()

    # One projection, shared with the screener. A row outside the resolved
    # snapshot keeps its identity and price and loses its governed metrics,
    # rather than being dropped — a watchlist entry that vanishes because its
    # compute run is stale reads as a delisting.
    return snapshot.project(rows)


# ── POST /screener ────────────────────────────────────────────────────────────

@router.post("", response_model=ScreenerResponse)
async def run_screener(
    req: ScreenerRequest,
    db: AsyncSession = Depends(get_db),
    user: Optional[dict] = Depends(get_optional_user),
):
    """
    Run a stock screen with dynamic filters against screener.universe.

    Free / unauthenticated users see at most 500 rows total.
    Pro and above see all results.

    All percentage fields accept human-readable % values:
    - ROE >= 15    → means ROE ≥ 15%
    - Div Yield >= 4 → means dividend yield ≥ 4%
    - Franking = 100 → means 100% franked (enter 0-100)

    Non-percentage fields use their raw values:
    - PE <= 20, Market Cap >= 500 (AUD M), Piotroski >= 7
    """
    # One snapshot per request, resolved before any statement, and carried
    # through planning, counting, ordering and row projection alike. Resolving
    # separately for filtering and for projection would let a compute
    # finishing mid-request give this response a filtered set from one
    # snapshot and decoded values from another.
    try:
        parsed = canonicalise(_typed_from_filters(req), FIELD_REGISTRY)
    except WithdrawnField as exc:
        raise HTTPException(status_code=422, detail={
            "error": "filter_unavailable",
            "field": exc.field,
            "message": str(exc),
            "reason": exc.reason,
        })
    except UnknownField as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    snapshot = await resolve_snapshot(db)
    scope = snapshot.for_filtering(parsed)      # 503 only for a governed query

    plan = _plan_for(req, scope)
    count_sql, data_sql, params = build_screener_sql(
        req, scope, sidecar=snapshot.available)

    # Determine if this user is on a free tier
    is_free = user is None or user.get("plan", "free") == "free"

    # ── Cache check (skip for page > 1 to keep key space small) ─────────────
    cache_key: str | None = None
    if req.page == 1:
        req_hash  = hashlib.md5(req.model_dump_json().encode()).hexdigest()
        tier_tag  = "free" if is_free else "paid"
        # The snapshot is part of the key, not just of the response. A cached
        # body was projected under the snapshot current when it was stored;
        # serving it after a recompute would hand back governed values decoded
        # under a contract this request did not resolve — the same
        # inconsistency the single resolution above prevents, arriving by a
        # slower route. "none" keys the pre-migration shape separately, so the
        # first post-migration request does not read a withheld-everything
        # body out of the cache.
        cache_key = make_key("screener", tier_tag,
                             snapshot.identifier or "none", req_hash)
        cached    = await cache_get(cache_key)
        if cached:
            return ScreenerResponse(**cached)

    result = await db.execute(text(count_sql), params)
    total_raw = result.scalar() or 0

    # ── Apply free-tier cap ───────────────────────────────────────────────────
    if is_free:
        total     = min(total_raw, FREE_STOCK_LIMIT)
        is_capped = total_raw > FREE_STOCK_LIMIT
        # Cap offset so free users can never paginate past row 500
        offset        = (req.page - 1) * req.page_size
        capped_offset = min(offset, max(0, FREE_STOCK_LIMIT - req.page_size))
        capped_limit  = min(req.page_size, max(0, FREE_STOCK_LIMIT - capped_offset))
    else:
        total     = total_raw
        is_capped = False
        capped_offset = (req.page - 1) * req.page_size
        capped_limit  = req.page_size

    params["_limit"]  = capped_limit
    params["_offset"] = capped_offset

    if capped_limit > 0:
        result = await db.execute(text(data_sql), params)
        rows = result.mappings().all()
    else:
        rows = []

    # total answers membership; ranked_total answers participation in this
    # ordering. They are equal unless the ordering is governed and some
    # members have no valid observation for it.
    # Nothing matched -- but is that because the screen is strict, or because
    # a criterion nobody can be evaluated against is in it? Ten preset screens
    # filtered on piotroski_f_score, which is computed for none of the 2,113
    # companies, and every one rendered the same "0 stocks matched" as an
    # honest empty result. Asked only on the empty path, over the base
    # population rather than the filtered one, which is empty by definition.
    unevaluable = None
    if total == 0:
        unevaluable = await diagnose_empty_screen(
            db, parsed, FIELD_REGISTRY, DIAGNOSIS_POPULATION, {})

    ranked_total = total
    exclusions = None
    if plan.order_governed and plan.order_applicable:
        # The SAME membership predicate the count used, narrowed by
        # participation. It read `plan.where` alone, which omits the price and
        # status conditions, so it counted delisted and unpriced companies as
        # ranked members; min() against total hid the overcount by capping it,
        # and the exclusion was reported smaller than it was -- or as zero.
        ranked_sql = (f"SELECT COUNT(*) FROM screener.universe u "
                      f"WHERE {_membership_where(plan)} "
                      f"AND {plan.order_applicable}")
        ranked_raw = (await db.execute(text(ranked_sql), params)).scalar() or 0
        ranked_total = min(ranked_raw, total)

        excluded_count = max(0, total - ranked_total)
        if excluded_count:
            exclusions = OrderingExclusion(
                metric=plan.order_metric or req.sort_by,
                count=excluded_count,
            )

    response = ScreenerResponse(
        data=snapshot.project(rows),
        total=total,
        page=req.page,
        page_size=req.page_size,
        total_pages=math.ceil(total / req.page_size) if total else 0,
        filters_applied=len(req.filters),
        is_capped=is_capped,
        free_limit=FREE_STOCK_LIMIT if is_free else None,
        ranked_total=ranked_total,
        excluded_from_ordering=exclusions,
        unevaluable_criteria=unevaluable,
        # The snapshot that governed *this response*, which for an ungoverned
        # query is not the one the plan ran under: the plan deliberately
        # carries no scope there, while the rows were still decoded under a
        # contract. Reporting the plan's would say "no snapshot" about a
        # payload whose governed values came from one.
        snapshot=snapshot.identifier,
        run_ids=list(snapshot.run_ids) if snapshot.run_ids else None,
    )

    if cache_key:
        await cache_set(cache_key, response.model_dump(), ttl=SCREENER_TTL)

    return response


# ── POST /screener/export ─────────────────────────────────────────────────────

# Fields stored as decimal ratios (0.15 = 15%) that should be rendered as % in CSV
_PCT_COLS = {
    "fcf_yield", "dividend_yield", "grossed_up_yield", "payout_ratio",
    "dividend_cagr_3y", "gross_margin", "ebitda_margin", "net_margin",
    "operating_margin", "roe", "roa", "roce", "avg_roe_3y",
    "revenue_growth_1y", "revenue_growth_3y_cagr", "revenue_cagr_5y",
    "earnings_growth_1y", "eps_growth_3y_cagr",
    "revenue_growth_yoy_q", "eps_growth_yoy_q",
    "revenue_growth_hoh", "net_income_growth_hoh", "eps_growth_hoh",
    "revenue_growth_delta",
    "operating_leverage",
    "return_1w", "return_1m", "return_3m", "return_6m",
    "return_1y", "return_ytd", "return_3y", "return_5y",
    "drawdown_from_ath", "volatility_20d", "volatility_60d",
}

# Human-readable header overrides
_HEADER_LABELS: dict[str, str] = {
    "asx_code":               "ASX Code",
    "company_name":           "Company Name",
    "sector":                 "Sector",
    "industry":               "Industry",
    "stock_type":             "Stock Type",
    "status":                 "Status",
    "is_reit":                "REIT",
    "is_miner":               "Miner",
    "is_asx200":              "ASX 200",
    "is_asx300":              "ASX 300",
    "price":                  "Price (AUD)",
    "high_52w":               "52W High",
    "low_52w":                "52W Low",
    "volume":                 "Volume",
    "avg_volume_20d":         "Avg Vol 20D",
    "market_cap":             "Market Cap (AUD M)",
    "pe_ratio":               "P/E",
    "forward_pe":             "Fwd P/E",
    "price_to_book":          "P/B",
    "price_to_sales":         "P/S",
    "ev_to_ebitda":           "EV/EBITDA",
    "peg_ratio":              "PEG",
    "price_to_fcf":           "P/FCF",
    "fcf_yield":              "FCF Yield %",
    "dividend_yield":         "Div Yield %",
    "grossed_up_yield":       "Grossed-Up Yield %",
    "franking_pct":           "Franking %",
    "dps_ttm":                "DPS TTM (AUD)",
    "payout_ratio":           "Payout Ratio %",
    "dividend_consecutive_yrs": "Consec. Div Yrs",
    "dividend_cagr_3y":       "Div CAGR 3Y %",
    "gross_margin":           "Gross Margin %",
    "ebitda_margin":          "EBITDA Margin %",
    "net_margin":             "Net Margin %",
    "operating_margin":       "Op. Margin %",
    "roe":                    "ROE %",
    "roa":                    "ROA %",
    "roce":                   "ROCE %",
    "avg_roe_3y":             "Avg ROE 3Y %",
    "revenue_growth_1y":      "Rev Growth 1Y %",
    "revenue_growth_3y_cagr": "Rev CAGR 3Y %",
    "revenue_cagr_5y":        "Rev CAGR 5Y %",
    "earnings_growth_1y":     "Earnings Growth 1Y %",
    "eps_growth_3y_cagr":     "EPS CAGR 3Y %",
    "revenue_growth_yoy_q":   "Rev Growth YoY Q %",
    "eps_growth_yoy_q":       "EPS Growth YoY Q %",
    "revenue_growth_hoh":     "Rev Growth HoH % ★",
    "net_income_growth_hoh":  "NI Growth HoH % ★",
    "eps_growth_hoh":         "EPS Growth HoH % ★",
    "debt_to_equity":         "D/E",
    "current_ratio":          "Current Ratio",
    "net_debt":               "Net Debt (AUD M)",
    "total_debt":             "Total Debt (AUD M)",
    "book_value_per_share":   "BVPS (AUD)",
    "total_assets":           "Total Assets (AUD M)",
    "total_equity":           "Total Equity (AUD M)",
    "fcf_fy0":                "FCF FY0 (AUD M)",
    "cfo_fy0":                "CFO FY0 (AUD M)",
    "piotroski_f_score":      "Piotroski F",
    "altman_z_score":         "Altman Z",
    "percent_insiders":       "Insider %",
    "percent_institutions":   "Institutional %",
    "short_pct":              "Short %",
    "rsi_14":                 "RSI(14)",
    "adx_14":                 "ADX(14)",
    "macd":                   "MACD",
    "macd_signal":            "MACD Signal",
    "sma_20":                 "SMA 20",
    "sma_50":                 "SMA 50",
    "sma_200":                "SMA 200",
    "ema_20":                 "EMA 20",
    "bb_upper":               "BB Upper",
    "bb_lower":               "BB Lower",
    "atr_14":                 "ATR(14)",
    "obv":                    "OBV",
    "volatility_20d":         "Volatility 20D %",
    "volatility_60d":         "Volatility 60D %",
    "beta_1y":                "Beta (1Y)",
    "sharpe_1y":              "Sharpe (1Y)",
    "return_1w":              "Return 1W %",
    "return_1m":              "Return 1M %",
    "return_3m":              "Return 3M %",
    "return_6m":              "Return 6M %",
    "return_1y":              "Return 1Y %",
    "return_ytd":             "Return YTD %",
    "return_3y":              "Return 3Y %",
    "return_5y":              "Return 5Y %",
    "drawdown_from_ath":      "Drawdown from ATH %",
    "price_date":             "Price Date",
    "universe_built_at":      "Data Updated At",
}

# Ordered export columns (subset of ScreenerRow — skip noisy technicals by default)
_EXPORT_COLS: list[str] = [
    "asx_code", "company_name", "sector", "industry", "stock_type",
    "is_reit", "is_miner", "is_asx200", "is_asx300",
    # Price
    "price", "market_cap", "volume", "high_52w", "low_52w",
    # Valuation
    "pe_ratio", "forward_pe", "price_to_book", "price_to_sales",
    "ev_to_ebitda", "peg_ratio", "fcf_yield",
    # Dividends
    "dividend_yield", "grossed_up_yield", "franking_pct",
    "dps_ttm", "payout_ratio", "dividend_consecutive_yrs", "dividend_cagr_3y",
    # Profitability
    "gross_margin", "ebitda_margin", "net_margin", "operating_margin",
    "roe", "roa", "roce", "avg_roe_3y",
    # Growth
    "revenue_growth_1y", "revenue_growth_3y_cagr", "revenue_cagr_5y",
    "earnings_growth_1y", "eps_growth_3y_cagr",
    "revenue_growth_hoh", "net_income_growth_hoh", "eps_growth_hoh",
    # Balance Sheet
    "debt_to_equity", "current_ratio", "net_debt", "total_debt",
    "book_value_per_share", "total_assets", "total_equity",
    "fcf_fy0", "cfo_fy0",
    # Quality
    "piotroski_f_score", "altman_z_score",
    "percent_insiders", "percent_institutions", "short_pct",
    # Technicals
    "rsi_14", "adx_14", "sma_50", "sma_200",
    "volatility_20d", "beta_1y", "sharpe_1y",
    # Returns
    "return_1w", "return_1m", "return_3m", "return_6m",
    "return_1y", "return_ytd", "return_3y", "return_5y",
    "drawdown_from_ath",
    # Meta
    "price_date",
]

_EXPORT_MAX_ROWS = 5_000


def _with_limit(sql: str, limit: int) -> str:
    """Replace the builder's pagination with a fixed export limit.

    Anchored on the parameter names the builder emits rather than on a
    formatted string, so a whitespace change cannot silently turn an export
    into an unbounded query. Raises if the anchor is absent, because a missing
    LIMIT on an export is a table scan served as a download.
    """
    import re

    out, count = re.subn(r"LIMIT\s+:_limit\s+OFFSET\s+:_offset",
                         f"LIMIT {int(limit)}", sql)
    if count != 1:
        raise RuntimeError(
            "export could not find the builder's pagination clause; refusing "
            "to run an unbounded query")
    return out


def _fmt_val(col: str, val: Any) -> str:
    """Format a value for CSV output. Converts decimal ratios → percentage strings."""
    if val is None:
        return ""
    if col in _PCT_COLS and isinstance(val, (int, float)):
        return f"{val * 100:.2f}"
    if isinstance(val, float):
        # Round to 4 dp for cleanliness
        return f"{val:.4f}".rstrip("0").rstrip(".")
    return str(val)


@router.post("/export")
async def export_screener(
    req: ScreenerRequest,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    """
    Stream screener results as a CSV file download (max 5,000 rows).
    Requires Pro plan or higher — free users receive HTTP 403.

    Takes the same request body as POST /screener (filters + sort),
    ignores page/page_size, and returns all matching rows up to the cap.

    Percentage fields (ROE, yields, margins, returns) are scaled to human-
    readable % values in the CSV (e.g. 0.15 → 15.00).

    Response: Content-Disposition: attachment; filename="asx_screener_YYYY-MM-DD.csv"
    """
    if user.get("plan", "free") == "free":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="CSV export is available on Pro and Premium plans. Upgrade to download data.",
        )

    try:
        try:
            parsed = canonicalise(_typed_from_filters(req), FIELD_REGISTRY)
        except WithdrawnField as exc:
            raise HTTPException(status_code=422, detail={
                "error": "filter_unavailable",
                "field": exc.field,
                "message": str(exc),
                "reason": exc.reason,
            })
        except UnknownField as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        snapshot = await resolve_snapshot(db)
        scope = snapshot.for_filtering(parsed)
        _, data_sql, params = build_screener_sql(
            req, scope, sidecar=snapshot.available)
    except HTTPException:
        raise

    # An explicit limit, not a string replacement on generated SQL. The old
    # form matched the literal text "LIMIT :_limit OFFSET :_offset" and broke
    # silently the moment the builder's output changed shape — which it just
    # did. Export is the same query plan with a different row limit.
    export_sql = _with_limit(data_sql, _EXPORT_MAX_ROWS)
    # Remove pagination params if present
    params.pop("_limit",  None)
    params.pop("_offset", None)

    result = await db.execute(text(export_sql), params)
    rows = result.mappings().all()

    def generate() -> Any:
        buf = io.StringIO()
        writer = csv.writer(buf)

        # Header row
        writer.writerow([_HEADER_LABELS.get(c, c) for c in _EXPORT_COLS])
        yield buf.getvalue()

        for row in rows:
            buf.truncate(0)
            buf.seek(0)
            served = snapshot.projected_values(row, _EXPORT_COLS)
            writer.writerow([_fmt_val(col, served.get(col))
                             for col in _EXPORT_COLS])
            yield buf.getvalue()

    filename = f"asx_screener_{date_type.today().isoformat()}.csv"
    return StreamingResponse(
        generate(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ── GET /screener/fields ──────────────────────────────────────────────────────

@router.get("/fields")
async def get_screener_fields():
    """
    Returns all filterable fields grouped by category.
    Drives the dynamic filter builder in the frontend.
    Categories are returned in CATEGORY_ORDER order so the dropdown
    shows a logical, user-friendly hierarchy.
    """
    # Canonical identity travels with the field that needs it.
    #
    # The applicability sidecar on every row is keyed by CANONICAL metric name;
    # a row's values are keyed by PHYSICAL column. For 8 of the 72 governed
    # metrics those spellings differ (ev_ebitda/ev_to_ebitda,
    # dividend_per_share/dps_ttm, ...), and row_projection records that this is
    # "how ev_to_ebitda escaped assessment once already".
    #
    # So the mapping is published here, per descriptor, rather than left for a
    # caller to reconstruct. A client may consume canonical identity; it must
    # never redeclare it. `canonical_metric` is null for an ungoverned field,
    # which is a statement — not a missing value.
    canonical_for_column = {
        column: metric
        for metric, column in governed_columns(LATEST_MODEL_VERSION).items()
    }

    # Group fields by category (unordered first pass)
    raw_cats: dict[str, list] = {}
    for key, info in ALLOWED_FIELDS.items():
        cat = info["cat"]
        if cat not in raw_cats:
            raw_cats[cat] = []
        canonical = canonical_for_column.get(key)
        raw_cats[cat].append({
            "key":   key,
            "label": info["label"],
            "type":  info["type"],
            "unit":  info.get("unit", ""),
            "scale": info.get("scale", 1.0),
            "canonical_metric": canonical,
            "governed":         canonical is not None,
        })

    # Sort categories by CATEGORY_ORDER; unlisted ones go alphabetically at end
    order_map = {cat: i for i, cat in enumerate(CATEGORY_ORDER)}
    categories: dict[str, list] = {
        cat: fields
        for cat, fields in sorted(
            raw_cats.items(),
            key=lambda kv: (order_map.get(kv[0], len(CATEGORY_ORDER)), kv[0]),
        )
    }

    return {
        "categories": categories,
        "operators": {
            "number":  [
                {"value": "gte", "label": "≥"},
                {"value": "lte", "label": "≤"},
                {"value": "gt",  "label": ">"},
                {"value": "lt",  "label": "<"},
                {"value": "eq",  "label": "="},
                {"value": "neq", "label": "≠"},
            ],
            "boolean": [{"value": "eq", "label": "is"}],
            # "in list" was offered here and never implemented. The compiler
            # has no `in` operator, so selecting it produced a 500 carrying
            # our SQL until v11.2.29 made it a 400 naming the problem -- an
            # honest refusal, but still a filter the UI invited customers to
            # choose and could not run. Withdrawn rather than left advertised:
            # an option that cannot work is worse than an absent one, because
            # the customer spends the attempt finding out.
            #
            # Re-adding it means implementing `in` in compute/engine/screen_sql.py
            # first; test_in_is_the_known_gap_and_fails_cleanly turns red the
            # moment it compiles, which is the signal to put this back.
            "text":    [
                {"value": "eq",  "label": "="},
                {"value": "neq", "label": "≠"},
            ],
        },
        "total_fields": len(ALLOWED_FIELDS),

        # Physical column -> canonical metric, for every governed metric.
        #
        # `canonical_metric` on each descriptor covers the 69 governed metrics
        # that are also filterable. Three are not filterable at all — dps_ttm,
        # gross_margin_expansion, operating_margin_expansion — so they have no
        # descriptor to carry the mapping, and a client resolving only through
        # descriptors could never explain a withheld value for them.
        #
        # This map is the complete authority. Both are produced from
        # governed_columns() here, so there is still exactly one declaration of
        # canonical identity; a client consumes it and never restates it.
        "governed_columns": canonical_for_column,
        "model_version":    LATEST_MODEL_VERSION,
    }


# ── GET /screener/presets ─────────────────────────────────────────────────────

@router.get("/presets")
async def get_screener_presets():
    """Pre-built screen templates. premium=True presets require Pro plan or higher.

    WHY NO PAID PRESET FILTERS ON piotroski_f_score
    -----------------------------------------------
    It is NULL for the entire universe, and not sparsely -- measured on
    26 November 2026 across every table that carries it:

        market.yearly_metrics    33,864 rows        0 with a score
        screener.fundamentals     2,585 rows        0 with a score
        screener.universe         2,128 active      0 with a score

    A `piotroski_f_score >= 7` filter therefore matches nothing, and nine
    Pro/Premium presets carried one: every one of them returned "0 stocks
    matched" to a paying customer, indistinguishable from a screen that was
    merely strict. `assert_presets_satisfiable.py` has reported exactly this
    since 30 October 2026.

    The earlier release moved these presets' SORTS off the column but kept the
    FILTERS, reasoning that the filter "is what the screen is for". That is
    true of `piotroski_strong`, whose entire identity is the F-Score -- it is
    free, it stays, and it is honestly empty. It is not true of the other
    nine: Piotroski was one quality criterion among three to six, and keeping
    it withheld screens that their remaining criteria can answer today. Each
    of the nine retains its other filters unchanged; nothing was substituted
    in, because a replacement nobody measured is how an unmeasured sort was
    swapped for another one in the last attempt at this.

    The reason the producer never computes the score is a separate open
    finding. Removing the filter does not fix the metric and does not claim
    to; it stops nine paid screens asserting a criterion the data cannot
    answer. If the score is ever populated, re-adding these filters is a
    deliberate decision with a satisfiability check to back it, not a revert.
    """
    return {
        "presets": [
            # ── Free presets ──────────────────────────────────────────────────
            {
                "id":          "value_franked",
                "name":        "Value + Fully Franked",
                "description": "Low PE, 100% franked dividends, profitable ASX stocks",
                "icon":        "shield",
                "premium":     False,
                "filters": [
                    {"field": "pe_ratio",      "operator": "lte", "value": 15},
                    {"field": "franking_pct",  "operator": "eq",  "value": 100},
                    {"field": "dividend_yield","operator": "gte", "value": 3},
                    {"field": "net_margin",    "operator": "gt",  "value": 0},
                ],
                "sort_by": "grossed_up_yield", "sort_dir": "desc",
            },
            {
                "id":          "momentum",
                "name":        "Price Momentum",
                "description": "Strong trend — above all key MAs with ADX confirmation",
                "icon":        "zap",
                "premium":     False,
                "filters": [
                    {"field": "return_3m",    "operator": "gte", "value": 10},
                    {"field": "above_sma200", "operator": "eq",  "value": True},
                    {"field": "adx_14",       "operator": "gte", "value": 25},
                    {"field": "rsi_14",       "operator": "lte", "value": 65},
                ],
                "sort_by": "return_3m", "sort_dir": "desc",
            },
            {
                "id":          "piotroski_strong",
                "name":        "Piotroski Strong (F ≥ 7)",
                "description": "Financially healthy stocks by Piotroski F-Score",
                "icon":        "award",
                "premium":     False,
                "filters": [
                    {"field": "piotroski_f_score", "operator": "gte", "value": 7},
                    {"field": "market_cap",        "operator": "gte", "value": 100},
                ],
                # Deliberately NOT repointed. This screen is the F-Score: it
                # is named for it and filters on it, so it cannot return a
                # row until the metric is computed, and sorting it by
                # something else would dress up an unanswerable screen as a
                # working one. The satisfiability checker reports it under
                # both headings, which is the truth about it.
                "sort_by": "piotroski_f_score", "sort_dir": "desc",
            },
            {
                "id":          "turnaround",
                "name":        "Potential Turnaround",
                "description": "Oversold stocks near 52W low with positive FCF",
                "icon":        "rotate-ccw",
                "premium":     False,
                "filters": [
                    {"field": "rsi_14",            "operator": "lte", "value": 35},
                    {"field": "fcf_fy0",           "operator": "gt",  "value": 0},
                    {"field": "debt_to_equity",    "operator": "lte", "value": 1.5},
                ],
                "sort_by": "rsi_14", "sort_dir": "asc",
            },

            # ── Pro+ presets ──────────────────────────────────────────────────
            {
                "id":          "dividend_income",
                "name":        "Dividend Income Portfolio",
                "description": "High-yield franked stocks with sustainable payouts for income investors",
                "icon":        "dollar-sign",
                "premium":     True,
                "min_plan":    "pro",
                "filters": [
                    {"field": "dividend_yield",  "operator": "gte", "value": 4},
                    {"field": "franking_pct",    "operator": "gte", "value": 70},
                    {"field": "net_margin",      "operator": "gt",  "value": 0},
                ],
                "sort_by": "grossed_up_yield", "sort_dir": "desc",
            },
            {
                "id":          "quality_undervalued",
                "name":        "Quality Undervalued",
                "description": "High-quality businesses trading at a discount — low PE with strong fundamentals",
                "icon":        "search",
                "premium":     True,
                "min_plan":    "pro",
                "filters": [
                    {"field": "pe_ratio",          "operator": "lte", "value": 15},
                    # piotroski_f_score >= 7 removed: NULL for all 2,128
                    # companies, so this screen matched nothing. See the
                    # docstring. ROE, net margin and D/E carry the "quality"
                    # half of the name and are populated.
                    {"field": "roe",               "operator": "gte", "value": 12},
                    {"field": "debt_to_equity",    "operator": "lte", "value": 0.5},
                    {"field": "net_margin",        "operator": "gt",  "value": 5},
                ],
                # Was piotroski_f_score, which is computed for none of the
                # 2,113 companies: the preset promised an ordering it could
                # not deliver, and until 5 Nov 2026 that ordering also emptied
                # the page. ROE is this screen's other quality criterion and
                # is measurably populated. The Piotroski FILTER stays — it is
                # what the screen is for, and the page now says plainly that
                # it cannot be answered yet.
                "sort_by": "roe", "sort_dir": "desc",
            },
            {
                "id":          "high_growth",
                "name":        "Fast Growing Companies",
                "description": "Top-line and earnings accelerating — identify tomorrow's compounders today",
                "icon":        "trending-up",
                "premium":     True,
                "min_plan":    "pro",
                "filters": [
                    {"field": "revenue_growth_1y",  "operator": "gte", "value": 20},
                    {"field": "earnings_growth_1y", "operator": "gte", "value": 15},
                    {"field": "net_margin",         "operator": "gt",  "value": 0},
                    {"field": "market_cap",         "operator": "gte", "value": 50},
                ],
                "sort_by": "earnings_growth_1y", "sort_dir": "desc",
            },
            {
                "id":          "ma_crossover",
                "name":        "50/200-Day MA Crossover",
                "description": "Golden cross signal — price above both key moving averages with momentum",
                "icon":        "bar-chart-2",
                "premium":     True,
                "min_plan":    "pro",
                "filters": [
                    {"field": "above_sma50",  "operator": "eq",  "value": True},
                    {"field": "above_sma200", "operator": "eq",  "value": True},
                    {"field": "return_1m",    "operator": "gte", "value": 3},
                    {"field": "market_cap",   "operator": "gte", "value": 100},
                ],
                "sort_by": "return_1m", "sort_dir": "desc",
            },
            {
                "id":          "new_52w_highs",
                "name":        "New 52-Week Highs",
                "description": "Stocks at or near all-time highs — breakout candidates with strong momentum",
                "icon":        "arrow-up",
                "premium":     True,
                "min_plan":    "pro",
                "filters": [
                    {"field": "pct_from_52w_high", "operator": "gte", "value": -5},
                    {"field": "return_3m",         "operator": "gte", "value": 5},
                    {"field": "volume",            "operator": "gte", "value": 100000},
                ],
                "sort_by": "return_3m", "sort_dir": "desc",
            },
            {
                "id":          "deep_value_growth",
                "name":        "P/E < 10 + EPS Growth",
                "description": "Deep value stocks with earnings growth — the rarest and most rewarding combination",
                "icon":        "star",
                "premium":     True,
                "min_plan":    "pro",
                "filters": [
                    {"field": "pe_ratio",          "operator": "lte", "value": 10},
                    {"field": "pe_ratio",          "operator": "gt",  "value": 0},
                    {"field": "earnings_growth_1y","operator": "gte", "value": 5},
                    {"field": "market_cap",        "operator": "gte", "value": 50},
                ],
                "sort_by": "earnings_growth_1y", "sort_dir": "desc",
            },
            {
                "id":          "halfyearly_acceleration",
                "name":        "Half-Yearly Acceleration",
                "description": "Revenue and EPS accelerating half-over-half — unique ASX reporting insight",
                "icon":        "activity",
                "premium":     True,
                "min_plan":    "pro",
                "filters": [
                    {"field": "revenue_growth_hoh",    "operator": "gte", "value": 10},
                    {"field": "net_income_growth_hoh", "operator": "gte", "value": 10},
                    {"field": "net_margin",            "operator": "gt",  "value": 0},
                ],
                "sort_by": "revenue_growth_hoh", "sort_dir": "desc",
            },
            {
                "id":          "new_52w_lows",
                "name":        "Near 52-Week Lows",
                "description": "Stocks hammered to multi-month lows — mean-reversion and recovery candidates",
                "icon":        "arrow-down",
                "premium":     True,
                "min_plan":    "pro",
                "filters": [
                    {"field": "pct_from_52w_low", "operator": "lte", "value": 10},
                    {"field": "rsi_14",           "operator": "lte", "value": 40},
                    {"field": "market_cap",       "operator": "gte", "value": 50},
                    {"field": "volume",           "operator": "gte", "value": 50000},
                ],
                "sort_by": "rsi_14", "sort_dir": "asc",
            },
            {
                "id":          "volume_breakout",
                "name":        "Volume Breakout",
                "description": "Unusual volume surge with positive price action — institutional accumulation signal",
                "icon":        "bar-chart-2",
                "premium":     True,
                "min_plan":    "pro",
                "filters": [
                    {"field": "volume_ratio", "operator": "gte", "value": 2.0},
                    {"field": "return_1w",    "operator": "gte", "value": 3},
                    {"field": "market_cap",   "operator": "gte", "value": 50},
                    {"field": "adx_14",       "operator": "gte", "value": 20},
                ],
                "sort_by": "volume", "sort_dir": "desc",
            },
            {
                "id":          "rsi_oversold",
                "name":        "RSI Oversold (< 30)",
                "description": "Technically oversold stocks — potential snap-back rally candidates",
                "icon":        "trending-down",
                "premium":     True,
                "min_plan":    "pro",
                "filters": [
                    {"field": "rsi_14",     "operator": "lte", "value": 30},
                    {"field": "market_cap", "operator": "gte", "value": 100},
                    {"field": "volume",     "operator": "gte", "value": 50000},
                ],
                "sort_by": "rsi_14", "sort_dir": "asc",
            },
            {
                "id":          "rsi_overbought",
                "name":        "RSI Overbought (> 70)",
                "description": "Technically extended stocks — watch for profit-taking or confirm with strong trend",
                "icon":        "flame",
                "premium":     True,
                "min_plan":    "pro",
                "filters": [
                    {"field": "rsi_14",     "operator": "gte", "value": 70},
                    {"field": "market_cap", "operator": "gte", "value": 100},
                    {"field": "return_3m",  "operator": "gte", "value": 5},
                ],
                "sort_by": "rsi_14", "sort_dir": "desc",
            },


            # ── New Pro Screens ──────────────────────────────────────────────────
            {
                "id":          "cash_flow_champion",
                "name":        "Cash Flow Champion",
                "description": "Superior FCF generators — high free cash flow yield with strong returns and low debt",
                "icon":        "dollar-sign",
                "premium":     True,
                "min_plan":    "pro",
                "filters": [
                    {"field": "fcf_yield",      "operator": "gte", "value": 5},
                    {"field": "fcf_fy0",        "operator": "gt",  "value": 0},
                    {"field": "roe",            "operator": "gte", "value": 12},
                    {"field": "debt_to_equity", "operator": "lte", "value": 0.5},
                    {"field": "market_cap",     "operator": "gte", "value": 200},
                ],
                "sort_by": "fcf_yield", "sort_dir": "desc",
            },
            {
                "id":          "dividend_growth_machine",
                "name":        "Dividend Growth Machine",
                "description": "Consistent dividend growers — 5+ years consecutive payments with accelerating payout growth",
                "icon":        "trending-up",
                "premium":     True,
                "min_plan":    "pro",
                "filters": [
                    {"field": "dividend_consecutive_yrs", "operator": "gte", "value": 5},
                    {"field": "dividend_cagr_3y",         "operator": "gte", "value": 5},
                    {"field": "payout_ratio",             "operator": "lte", "value": 80},
                    {"field": "net_margin",               "operator": "gt",  "value": 0},
                    {"field": "market_cap",               "operator": "gte", "value": 200},
                ],
                "sort_by": "dividend_cagr_3y", "sort_dir": "desc",
            },
            {
                "id":          "earnings_momentum_surge",
                "name":        "Earnings Momentum Surge",
                "description": "Accelerating EPS and revenue growth with price trend confirmation — tomorrow's leaders today",
                "icon":        "zap",
                "premium":     True,
                "min_plan":    "pro",
                "filters": [
                    {"field": "earnings_growth_1y", "operator": "gte", "value": 25},
                    {"field": "revenue_growth_1y",  "operator": "gte", "value": 15},
                    {"field": "net_margin",         "operator": "gte", "value": 5},
                    {"field": "above_sma200",       "operator": "eq",  "value": True},
                    {"field": "market_cap",         "operator": "gte", "value": 100},
                ],
                "sort_by": "earnings_growth_1y", "sort_dir": "desc",
            },
            {
                "id":          "roic_compounder",
                "name":        "ROIC Compounder",
                "description": "Capital-efficient businesses with durable above-cost returns on invested capital",
                "icon":        "activity",
                "premium":     True,
                "min_plan":    "pro",
                "filters": [
                    {"field": "avg_roic_3y",       "operator": "gte", "value": 15},
                    {"field": "roic",              "operator": "gte", "value": 12},
                    {"field": "revenue_growth_1y", "operator": "gte", "value": 8},
                    {"field": "net_margin",        "operator": "gte", "value": 6},
                    {"field": "market_cap",        "operator": "gte", "value": 200},
                ],
                "sort_by": "avg_roic_3y", "sort_dir": "desc",
            },
            {
                "id":          "gross_margin_fortress",
                "name":        "Gross Margin Fortress",
                "description": "Durable pricing power — sustained high gross margins signal a genuine competitive moat",
                "icon":        "shield",
                "premium":     True,
                "min_plan":    "pro",
                "filters": [
                    {"field": "avg_gross_margin_5y", "operator": "gte", "value": 40},
                    {"field": "gross_margin",        "operator": "gte", "value": 35},
                    {"field": "roe",                 "operator": "gte", "value": 15},
                    {"field": "net_margin",          "operator": "gte", "value": 8},
                    {"field": "revenue_growth_1y",   "operator": "gte", "value": 5},
                    {"field": "market_cap",          "operator": "gte", "value": 200},
                ],
                "sort_by": "avg_gross_margin_5y", "sort_dir": "desc",
            },

            # ── Premium-only presets ──────────────────────────────────────────
            {
                "id":          "ai_top5",
                "name":        "AI Ranked Top 5",
                "description": "Composite quality + momentum model — mirrors the monthly AI-ranked Top 5 picks from ASX200",
                "icon":        "sparkles",
                "premium":     True,
                "min_plan":    "premium",
                "filters": [
                    # piotroski_f_score >= 7 removed (NULL for the whole
                    # universe; see the docstring). The composite model this
                    # preset mirrors is unaffected -- it is scored in the
                    # engine, not by this filter list.
                    {"field": "roe",                "operator": "gte", "value": 15},
                    {"field": "earnings_growth_1y", "operator": "gte", "value": 10},
                    {"field": "net_margin",         "operator": "gte", "value": 8},
                    {"field": "above_sma200",       "operator": "eq",  "value": True},
                    {"field": "market_cap",         "operator": "gte", "value": 500},
                ],
                # Was piotroski_f_score (barren). composite_score would match
                # the description better, but no preset references it, so the
                # satisfiability checker has never measured its coverage and
                # this would be swapping one unmeasured sort for another. ROE
                # is the quality side of the model and is populated.
                "sort_by": "roe", "sort_dir": "desc",
            },
            {
                "id":          "mining_value",
                "name":        "Advanced Mining Value Screen",
                "description": "ASX miners with low PE, positive margins, strong balance sheet — value-grade mining exposure",
                "icon":        "pickaxe",
                "premium":     True,
                "min_plan":    "premium",
                "filters": [
                    {"field": "is_miner",           "operator": "eq",  "value": True},
                    {"field": "pe_ratio",           "operator": "lte", "value": 15},
                    {"field": "pe_ratio",           "operator": "gt",  "value": 0},
                    # piotroski_f_score >= 6 removed (see the docstring). The
                    # "strong balance sheet" claim now rests on net_margin
                    # alone; the description is unchanged because it never
                    # named the F-Score.
                    {"field": "net_margin",         "operator": "gt",  "value": 0},
                    {"field": "market_cap",         "operator": "gte", "value": 100},
                ],
                "sort_by": "pe_ratio", "sort_dir": "asc",
            },
            {
                "id":          "areit_income",
                "name":        "A-REIT Income Screen",
                "description": "Australian REITs with high distribution yield and positive earnings — income investor's shortlist",
                "icon":        "building-2",
                "premium":     True,
                "min_plan":    "premium",
                "filters": [
                    {"field": "is_reit",        "operator": "eq",  "value": True},
                    {"field": "dividend_yield", "operator": "gte", "value": 5},
                    {"field": "net_margin",     "operator": "gt",  "value": 0},
                ],
                "sort_by": "dividend_yield", "sort_dir": "desc",
            },
            {
                "id":          "franking_optimiser",
                "name":        "Franking Credit Optimiser",
                "description": "100% fully-franked stocks with grossed-up yield ≥ 7% from profitable companies",
                "icon":        "dollar-sign",
                "premium":     True,
                "min_plan":    "premium",
                "filters": [
                    {"field": "franking_pct",       "operator": "eq",  "value": 100},
                    {"field": "grossed_up_yield",   "operator": "gte", "value": 7},
                    {"field": "net_margin",         "operator": "gt",  "value": 0},
                    # piotroski_f_score >= 5 removed (see the docstring). The
                    # description said "solid Piotroski score" and has been
                    # rewritten: a screen must not advertise a criterion it
                    # does not apply.
                ],
                "sort_by": "grossed_up_yield", "sort_dir": "desc",
            },
            {
                "id":          "short_interest_risk",
                "name":        "Short Interest Risk Screen",
                "description": "High short interest stocks — identify squeeze candidates or distribution risk using ASIC data",
                "icon":        "alert-triangle",
                "premium":     True,
                "min_plan":    "premium",
                "filters": [
                    {"field": "short_pct",  "operator": "gte", "value": 5},
                    {"field": "market_cap", "operator": "gte", "value": 100},
                ],
                "sort_by": "short_pct", "sort_dir": "desc",
            },
            {
                "id":          "multi_factor_qm",
                "name":        "Multi-Factor Quality + Momentum",
                "description": "Elite compounders — strong ROE, growing revenue, high margins, above 200-day MA with positive 3M return",
                "icon":        "layers",
                "premium":     True,
                "min_plan":    "premium",
                "filters": [
                    {"field": "roe",                "operator": "gte", "value": 15},
                    {"field": "net_margin",         "operator": "gte", "value": 8},
                    {"field": "revenue_growth_1y",  "operator": "gte", "value": 10},
                    # piotroski_f_score >= 6 removed (see the docstring). The
                    # description said "high Piotroski" and has been
                    # rewritten. ROE and net margin are the quality factors
                    # that remain; return_3m and above_sma200 are the momentum
                    # half, so both halves of the name still hold.
                    {"field": "return_3m",          "operator": "gte", "value": 5},
                    {"field": "above_sma200",       "operator": "eq",  "value": True},
                ],
                # Was piotroski_f_score (barren). This is the screen the
                # defect was reported on: with the Piotroski filter removed
                # it matched 9 companies and showed none of them, because the
                # preset's SORT survived the filter's deletion. Momentum is
                # half the screen's name and return_3m is populated.
                "sort_by": "return_3m", "sort_dir": "desc",
            },

            # ── New Premium Screens ──────────────────────────────────────────────
            {
                "id":          "asx_dividend_aristocrats",
                "name":        "ASX Dividend Aristocrats",
                "description": "7+ years of consecutive dividends with 5-year CAGR growth and franking credits — the gold standard for income",
                "icon":        "award",
                "premium":     True,
                "min_plan":    "premium",
                "filters": [
                    {"field": "dividend_consecutive_yrs", "operator": "gte", "value": 7},
                    {"field": "dividend_cagr_5y",         "operator": "gte", "value": 5},
                    {"field": "franking_pct",             "operator": "gte", "value": 50},
                    {"field": "payout_ratio",             "operator": "lte", "value": 75},
                    {"field": "debt_to_equity",           "operator": "lte", "value": 1},
                    {"field": "market_cap",               "operator": "gte", "value": 500},
                ],
                "sort_by": "dividend_consecutive_yrs", "sort_dir": "desc",
            },
            {
                "id":          "quality_elite_compounder",
                "name":        "Quality Elite Compounder",
                "description": "Best-in-class ASX businesses — elite ROE, 5-year ROIC track record, minimal debt and consistent growth",
                "icon":        "star",
                "premium":     True,
                "min_plan":    "premium",
                "filters": [
                    {"field": "roe",            "operator": "gte", "value": 20},
                    {"field": "avg_roic_5y",    "operator": "gte", "value": 15},
                    {"field": "net_margin",     "operator": "gte", "value": 12},
                    {"field": "revenue_growth_1y", "operator": "gte", "value": 12},
                    {"field": "debt_to_equity", "operator": "lte", "value": 0.3},
                    # piotroski_f_score >= 7 removed (see the docstring). This
                    # screen is the least affected: ROE >= 20, 5y ROIC >= 15,
                    # net margin >= 12 and D/E <= 0.3 already make it the
                    # strictest quality filter in the set.
                    {"field": "market_cap",     "operator": "gte", "value": 500},
                ],
                "sort_by": "roe", "sort_dir": "desc",
            },
            {
                "id":          "altman_safety_screen",
                "name":        "Altman Z-Score Safety",
                "description": "Financially bulletproof companies — Altman Z > 3 with strong liquidity and zero distress risk",
                "icon":        "shield",
                "premium":     True,
                "min_plan":    "premium",
                "filters": [
                    {"field": "altman_z_score",    "operator": "gte", "value": 3},
                    {"field": "current_ratio",     "operator": "gte", "value": 2},
                    {"field": "debt_to_equity",    "operator": "lte", "value": 0.5},
                    {"field": "net_margin",        "operator": "gte", "value": 5},
                    # piotroski_f_score >= 6 removed (see the docstring). The
                    # screen's named signal is altman_z_score >= 3, which IS
                    # populated -- the Piotroski filter was emptying a screen
                    # whose own criterion works.
                    {"field": "market_cap",        "operator": "gte", "value": 100},
                ],
                "sort_by": "altman_z_score", "sort_dir": "desc",
            },
            # Was "Low Beta Income Shield", filtering beta_1y <= 0.8.
            #
            # beta is not computed for any company -- yearly_metrics.beta_1y
            # is populated on 0 of 33,864 rows -- so this premium screen
            # returned nothing, and a customer could not tell a strict screen
            # from an unavailable metric. The field is now withdrawn, which
            # would make the preset answer 422.
            #
            # Renamed rather than kept, because the beta criterion was its
            # defining claim: without it, "low market correlation" is a
            # promise nothing in the query tests. Volatility was NOT
            # substituted -- dispersion is not correlation to the market, and
            # swapping one for the other keeps the name honest-looking while
            # the screen measures something else.
            #
            # Restore the criterion and the name together when a beta
            # producer exists.
            {
                "id":          "franked_income_shield",
                "name":        "Franked Income Shield",
                "description": "Defensive income fortress — heavily franked dividends from profitable, financially sound companies",
                "icon":        "dollar-sign",
                "premium":     True,
                "min_plan":    "premium",
                "filters": [
                    {"field": "dividend_yield", "operator": "gte", "value": 3},
                    {"field": "franking_pct",   "operator": "gte", "value": 50},
                    {"field": "net_margin",     "operator": "gt",  "value": 0},
                    # piotroski_f_score >= 5 removed (see the docstring).
                    # "financially sound" now rests on net_margin > 0; the
                    # yield and franking criteria are what the screen is for.
                    {"field": "market_cap",     "operator": "gte", "value": 500},
                ],
                "sort_by": "grossed_up_yield", "sort_dir": "desc",
            },
            {
                "id":          "small_cap_hidden_gems",
                "name":        "Small Cap Hidden Gems",
                "description": "Quality small caps before they go mainstream — strong fundamentals in the $50M-$500M space",
                "icon":        "search",
                "premium":     True,
                "min_plan":    "premium",
                "filters": [
                    {"field": "market_cap",        "operator": "gte", "value": 50},
                    {"field": "market_cap",        "operator": "lte", "value": 500},
                    # piotroski_f_score >= 7 removed (see the docstring).
                    # "strong fundamentals" remains revenue growth >= 20,
                    # net margin >= 5 and D/E <= 0.5.
                    {"field": "revenue_growth_1y", "operator": "gte", "value": 20},
                    {"field": "net_margin",        "operator": "gte", "value": 5},
                    {"field": "debt_to_equity",    "operator": "lte", "value": 0.5},
                ],
                "sort_by": "revenue_growth_1y", "sort_dir": "desc",
            },

        ]
    }


# ── GET /screener/query/fields ────────────────────────────────────────────────

@router.get("/query/fields")
async def get_query_fields(
    _user: dict = Depends(require_query_access),
):
    """
    Returns all filterable fields with their keys, labels, units, categories,
    and human-readable aliases for use in the Query Mode field reference panel.

    Admin-only endpoint (same access control as the query runner).
    """
    return {"fields": get_field_reference(ALLOWED_FIELDS)}


# ── POST /screener/query ──────────────────────────────────────────────────────

@router.post("/query", response_model=ScreenerResponse)
async def query_screener(
    req: QueryScreenerRequest,
    db: AsyncSession = Depends(get_db),
    _user: dict = Depends(require_query_access),
):
    """
    Run a stock screen using a SQL-like WHERE expression against screener.universe.

    Supports AND / OR logic and parenthesised grouping — unlike the standard
    filter endpoint which only supports AND.

    Admin-only for now; planned for Pro / Premium once the feature matures.

    Example queries:
        roe > 10 AND roce > 10 AND roic > 10
        roe > 10 AND (roce > 10 OR roic > 10)
        sales growth 5years > 10 AND average return on equity 3years > 15
        sector = 'Materials' AND market_cap > 1000
        is_reit = true AND dividend_yield > 5
        is_miner AND pe_ratio < 15 AND sector != 'Energy'

    Field names are case-insensitive. The field reference endpoint
    (GET /api/v1/screener/query/fields) lists all available fields and aliases.

    Value types:
      number  — enter the human-readable value (e.g. "roe > 10" means ROE > 10%)
      text    — quote the value, e.g. sector = 'Materials' (use = or !=)
      boolean — is_reit = true / false, or just "is_reit" to mean true
    """
    # Parse the text query into a parameterized SQL WHERE fragment
    try:
        parsed = parse_query_typed(req.query, ALLOWED_FIELDS)
    except QueryParseError as exc:
        _log_parse_error(req.query, exc)
        raise HTTPException(status_code=422,
                            detail=_query_error(ERROR_PARSE, exc))

    # AI Query interprets language and then stops. From here the path is
    # identical to the ordinary screener: canonical identity, the same
    # validated scope, the same builder. There is no AI-specific SQL branch,
    # because two implementations of the same semantics diverge eventually.
    try:
        parsed = canonicalise(parsed, FIELD_REGISTRY)
        if req.sort_by:
            parsed = ParsedQuery(
                parsed.expression,
                Ordering(req.sort_by.lower(),
                         Direction.DESC if req.sort_dir.lower() == "desc"
                         else Direction.ASC),
                parsed.raw)
            parsed = canonicalise(parsed, FIELD_REGISTRY)
    except WithdrawnField as exc:
        raise HTTPException(status_code=422, detail={
            "error": "filter_unavailable",
            "field": exc.field,
            "message": str(exc),
            "reason": exc.reason,
        })
    except UnknownField as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    snapshot = await resolve_snapshot(db)
    scope = snapshot.for_filtering(parsed)
    contract_cols = ", u.metric_states, u.compute_run_id" if snapshot.available else ""

    try:
        plan = plan_screen(parsed, FIELD_REGISTRY, scope,
                           dialect="postgres", table_alias="u",
                           paramstyle="named")
    except UnknownOperator as exc:
        # The request is the problem and retrying will not help. 503 here
        # would tell the client to come back later for an operator we are
        # never going to support.
        raise HTTPException(status_code=400, detail=str(exc))
    except ComparisonUnsupported as exc:
        # A capability this build does not have, not a transient failure.
        _log_parse_error(req.query, exc)
        raise HTTPException(
            status_code=422,
            detail=_query_error(ERROR_COMPARISON_UNSUPPORTED, exc))
    except CompileError as exc:
        raise HTTPException(status_code=503, detail=str(exc))

    where  = _membership_where(plan)
    params = dict(plan.params)

    sort_expr = plan.order_column or "u.market_cap"
    sort_dir  = plan.order_direction

    # This path already kept non-participants in the result set — the
    # restriction was built here once and never used. It is now the rule
    # everywhere rather than an accident here, and the ordering states it:
    # participation first, so a withheld metric's residual column value can
    # never position a row.
    order_by  = _order_by(plan, sort_expr, sort_dir)
    count_sql = f"SELECT COUNT(*) FROM screener.universe u WHERE {where}"

    data_sql = f"""
        SELECT
            u.asx_code, u.company_name, u.sector, u.industry, u.stock_type, u.status,
            -- NOT coalesced. 563 universe rows have never been classified,
            -- and FALSE here claimed we had checked. The index flags below
            -- keep their COALESCE: absence from a closed-world index list is
            -- real evidence of non-membership; absence of an industry is not.
            u.is_reit, u.is_miner,
            COALESCE(u.is_asx200, FALSE) AS is_asx200, COALESCE(u.is_asx300, FALSE) AS is_asx300,
            u.price, u.high_52w, u.low_52w, u.volume, u.avg_volume_20d, u.market_cap,
            u.pe_ratio, u.forward_pe, u.price_to_book, u.price_to_sales,
            u.ev_to_ebitda, u.peg_ratio, u.price_to_fcf, u.fcf_yield,
            u.dividend_yield, u.grossed_up_yield, u.franking_pct,
            u.dps_ttm, u.payout_ratio, u.dividend_consecutive_yrs, u.dividend_cagr_3y,
            u.gross_margin, u.ebitda_margin, u.net_margin, u.operating_margin,
            u.roe, u.roa, u.roce, u.avg_roe_3y,
            u.revenue_growth_1y, u.revenue_growth_3y_cagr, u.revenue_cagr_5y,
            u.earnings_growth_1y, u.earnings_growth_3y_cagr, u.eps_growth_3y_cagr,
            u.revenue_growth_yoy_q, u.eps_growth_yoy_q,
            u.revenue_growth_hoh, u.net_income_growth_hoh, u.eps_growth_hoh,
            u.debt_to_equity, u.current_ratio, u.net_debt, u.total_debt,
            u.book_value_per_share, u.total_assets, u.total_equity,
            u.fcf_fy0, u.cfo_fy0,
            u.piotroski_f_score, u.altman_z_score,
            u.percent_insiders, u.percent_institutions, u.short_pct,

            -- Governed fields ScreenerRow advertises. Inside a validated
            -- contract every one of these must be fetched or the projector
            -- raises MissingProjectedColumn: a field the response promises
            -- and the query omits is an application defect, not a claim that
            -- the company has no data. Gate A found them arriving null with
            -- no cause because nothing selected them.
            u.net_debt_to_ebitda, u.interest_coverage, u.working_capital,
            u.asset_turnover, u.roic,
            u.revenue_cagr_7y, u.revenue_cagr_10y, u.net_income_cagr_5y,
            u.eps_cagr_5y, u.ebitda_cagr_3y, u.ebitda_cagr_5y,
            u.fcf_cagr_3y, u.fcf_cagr_5y, u.bvps_cagr_3y, u.bvps_cagr_5y,
            u.composite_score, u.value_score, u.quality_score,
            u.growth_score, u.momentum_score, u.income_score,
            u.avg_roe_5y, u.avg_roa_3y, u.avg_roa_5y,
            u.avg_roce_3y, u.avg_roce_5y, u.avg_roic_3y, u.avg_roic_5y,
            u.avg_gross_margin_3y, u.avg_gross_margin_5y,
            u.avg_ebitda_margin_3y, u.avg_ebitda_margin_5y,
            u.avg_operating_margin_3y, u.avg_operating_margin_5y,
            u.avg_net_margin_3y, u.avg_net_margin_5y,
            u.avg_eps_growth_3y, u.avg_eps_growth_5y,
            u.rsi_14, u.adx_14, u.macd, u.macd_signal,
            u.sma_20, u.sma_50, u.sma_200, u.ema_20,
            u.bb_upper, u.bb_lower, u.atr_14, u.obv,
            u.volatility_20d, u.volatility_60d, u.beta_1y, u.sharpe_1y,
            u.return_1w, u.return_1m, u.return_3m, u.return_6m,
            u.return_1y, u.return_ytd, u.return_3y, u.return_5y,
            u.drawdown_from_ath,
            u.price_date, u.universe_built_at{contract_cols}
        FROM screener.universe u
        WHERE {where}
        ORDER BY {order_by}
        LIMIT :_limit OFFSET :_offset
    """

    # Execute count
    count_result = await db.execute(text(count_sql), params)
    total = count_result.scalar() or 0

    offset = (req.page - 1) * req.page_size
    params["_limit"]  = req.page_size
    params["_offset"] = offset

    if req.page_size > 0:
        data_result = await db.execute(text(data_sql), params)
        rows = data_result.mappings().all()
    else:
        rows = []

    # Same question as the ordinary screener asks on an empty result, and for
    # the same reason: `piotroski_f_score >= 6` typed into Query Mode returns
    # nothing, and the customer is owed the difference between "no company
    # qualifies" and "no company can be evaluated".
    unevaluable = None
    if total == 0:
        unevaluable = await diagnose_empty_screen(
            db, parsed, FIELD_REGISTRY, DIAGNOSIS_POPULATION, {})

    return ScreenerResponse(
        # Identical projection semantics to the ordinary screener, from the
        # same snapshot object. AI Query interprets language and then stops;
        # a second projection implementation here would diverge eventually,
        # and the divergence would be invisible until it served a number.
        data=snapshot.project(rows),
        unevaluable_criteria=unevaluable,
        total=total,
        page=req.page,
        page_size=req.page_size,
        total_pages=math.ceil(total / req.page_size) if total else 0,
        filters_applied=1,   # 1 = the custom query counts as one expression
        is_capped=False,
        free_limit=None,
        snapshot=snapshot.identifier,
        run_ids=list(snapshot.run_ids) if snapshot.run_ids else None,
    )


# ── POST /screener/query/export ───────────────────────────────────────────────

@router.post("/query/export")
async def export_query_screener(
    req: QueryScreenerRequest,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_query_access),
):
    """CSV export for Query Mode — same as /query but streams a CSV file."""
    if user.get("plan", "free") == "free":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="CSV export is available on Pro and Premium plans.",
        )

    try:
        parsed = parse_query_typed(req.query, ALLOWED_FIELDS)
    except QueryParseError as exc:
        _log_parse_error(req.query, exc)
        raise HTTPException(status_code=422,
                            detail=_query_error(ERROR_PARSE, exc))

    try:
        parsed = canonicalise(
            ParsedQuery(parsed.expression,
                        Ordering(req.sort_by.lower(),
                                 Direction.DESC if req.sort_dir.lower() == "desc"
                                 else Direction.ASC),
                        parsed.raw),
            FIELD_REGISTRY)
    except WithdrawnField as exc:
        raise HTTPException(status_code=422, detail={
            "error": "filter_unavailable",
            "field": exc.field,
            "message": str(exc),
            "reason": exc.reason,
        })
    except UnknownField as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    snapshot = await resolve_snapshot(db)
    scope = snapshot.for_filtering(parsed)
    contract_cols = (", u.metric_states, u.compute_run_id"
                     if snapshot.available else "")
    try:
        plan = plan_screen(parsed, FIELD_REGISTRY, scope,
                           dialect="postgres", table_alias="u",
                           paramstyle="named")
    except UnknownOperator as exc:
        # The request is the problem and retrying will not help. 503 here
        # would tell the client to come back later for an operator we are
        # never going to support.
        raise HTTPException(status_code=400, detail=str(exc))
    except ComparisonUnsupported as exc:
        # A capability this build does not have, not a transient failure.
        _log_parse_error(req.query, exc)
        raise HTTPException(
            status_code=422,
            detail=_query_error(ERROR_COMPARISON_UNSUPPORTED, exc))
    except CompileError as exc:
        raise HTTPException(status_code=503, detail=str(exc))

    where      = _membership_where(plan)
    params     = dict(plan.params)
    sort_expr  = plan.order_column or "u.market_cap"
    sort_dir   = plan.order_direction

    # Export membership must match the interactive route exactly; only the
    # row limit differs. It did not: the participation clause was appended to
    # {where} here, so an export sorted by a governed metric silently omitted
    # every member the metric could not rank — the comment above claimed the
    # agreement while the line below it broke the agreement. Membership and
    # ordering are now separated here as they are on the interactive route.
    order_by = _order_by(plan, sort_expr, sort_dir)

    export_sql = f"""
        SELECT {', '.join(f'u.{c}' for c in _EXPORT_COLS)}{contract_cols}
        FROM screener.universe u
        WHERE {where}
        ORDER BY {order_by}
        LIMIT {_EXPORT_MAX_ROWS}
    """
    result = await db.execute(text(export_sql), params)
    rows = result.mappings().all()

    def generate() -> Any:
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([_HEADER_LABELS.get(c, c) for c in _EXPORT_COLS])
        yield buf.getvalue()
        for row in rows:
            buf.truncate(0)
            buf.seek(0)
            served = snapshot.projected_values(row, _EXPORT_COLS)
            writer.writerow([_fmt_val(col, served.get(col))
                             for col in _EXPORT_COLS])
            yield buf.getvalue()

    filename = f"asx_query_export_{date_type.today().isoformat()}.csv"
    return StreamingResponse(
        generate(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
