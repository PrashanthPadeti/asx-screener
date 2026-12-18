"""
ASX Screener — AI Routes
POST /api/v1/ai/nl-screener   — Natural language → structured screener + results
POST /api/v1/ai/anomalies     — Detect anomalies across the universe (batch, admin)
GET  /api/v1/ai/anomalies/{code} — Anomaly flags for a specific stock
"""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import text
from pydantic import BaseModel
import hashlib
import json
import math
import logging
from datetime import datetime, timedelta, timezone

from app.db.session import get_db
from app.core.config import settings
from app.core.deps import get_current_user
from app.core.plans import get_limits
from app.schemas.screener import ScreenerRequest, ScreenerFilter
from app.api.v1.routes.screener import (
    ALLOWED_FIELDS, build_screener_sql, SORTABLE_COLS, scope_for_request,
    _EXPORT_COLS, _HEADER_LABELS, _fmt_val,
)
from fastapi.responses import StreamingResponse
from datetime import date as date_type
import csv
import io

#: Rows the ranking scores before the cap is applied. At module level because
#: the CSV export must cut at exactly the number the screen cut at, and a
#: constant living inside one handler cannot be read by the other.
CANDIDATE_CAP = 200
from app.core.market_taxonomy import describe_bands

log = logging.getLogger(__name__)

_TRUE  = {"true", "t", "yes", "y", "1"}
_FALSE = {"false", "f", "no", "n", "0"}


def coerce_filter_value(field: str, value):
    """(ok, coerced) — a model's value as the field's own type, or a refusal.

    Module level, not nested in the route, so the rule can be exercised
    directly. A validator that can only be reached by issuing an HTTP request
    is a validator nothing tests.

    Checked here rather than left to the driver: the driver's objection
    arrives as `could not convert string to float` after the statement is
    built, surfaces as a 500, and tells neither the customer nor an operator
    anything they can act on.
    """
    ftype = ALLOWED_FIELDS[field].get("type", "number")

    if ftype == "boolean":
        if isinstance(value, bool):
            return True, value
        s = str(value).strip().lower()
        if s in _TRUE:
            return True, True
        if s in _FALSE:
            return True, False
        return False, None

    if ftype == "number":
        # bool is a subclass of int; True is not a quantity here.
        if isinstance(value, bool):
            return False, None
        if isinstance(value, (int, float)):
            return True, value
        try:
            return True, float(str(value).replace(",", "").strip().rstrip("%"))
        except (TypeError, ValueError):
            return False, None

    # Text and anything else: a string is the only sensible shape, and an
    # empty one constrains nothing.
    s = str(value).strip()
    return (True, s) if s else (False, None)
router = APIRouter()


# ── Field reference for the prompt ───────────────────────────────────────────

def _build_field_reference() -> str:
    lines: list[str] = []
    current_cat = None
    for field, meta in ALLOWED_FIELDS.items():
        if meta["cat"] != current_cat:
            current_cat = meta["cat"]
            lines.append(f"\n[{current_cat}]")
        unit = f" ({meta['unit']})" if meta["unit"] else ""
        note = ""
        if meta["scale"] == 0.01:
            note = " [enter as percentage, e.g. 15 means 15%]"
        elif meta["scale"] == 1_000_000:
            note = " [enter in AUD millions, e.g. 500 means $500M]"
        lines.append(f"  {field}: {meta['label']}{unit}{note}  type={meta['type']}")
    return "\n".join(lines)

_FIELD_REF = _build_field_reference()

# Sector names are read from the database rather than hardcoded. They are not the
# GICS spellings — the data has "Healthcare" and "Technology" where GICS says
# "Health Care" and "Information Technology" — and a hardcoded list silently
# produced filters that matched zero rows.
_SECTOR_CACHE: dict[str, object] = {"at": 0.0, "values": []}
_SECTOR_TTL_SEC = 3600


async def _get_sector_values(db: AsyncSession) -> list[str]:
    """Distinct sector names as actually stored, cached for an hour."""
    import time
    now = time.time()
    if _SECTOR_CACHE["values"] and now - float(_SECTOR_CACHE["at"]) < _SECTOR_TTL_SEC:
        return list(_SECTOR_CACHE["values"])  # type: ignore[arg-type]
    try:
        result = await db.execute(text("""
            SELECT DISTINCT sector FROM screener.universe
            WHERE sector IS NOT NULL AND sector <> '' ORDER BY sector
        """))
        values = [r[0] for r in result.fetchall()]
        if values:
            _SECTOR_CACHE.update({"at": now, "values": values})
        return values
    except Exception as exc:
        log.warning(f"Could not load sector values for the AI prompt: {exc}")
        return list(_SECTOR_CACHE["values"])  # type: ignore[arg-type]

_NL_SYSTEM = """You are an expert Australian equities analyst assistant. Convert natural language stock screening queries into structured filter objects for the ASX screener."""

_NL_PROMPT = """Convert this query into an ASX screener plan.

Query: "{query}"

Available fields:
{fields}

Operator options: gte (>=), lte (<=), gt (>), lt (<), eq (=), neq (!=), in (IN list)
Boolean fields: operator must be "eq", value true or false
Text fields (sector, industry): operator "eq" or "in"

Sector values — use EXACTLY one of these strings, they are the only values that
exist in the database. Do not substitute the GICS spelling of a sector name:
{sectors}

Market capitalisation bands — use these for vague size words:
{cap_bands}

CLASSIFY EVERY CRITERION. This is the most important part of the task.
Putting everything in "mandatory" is the commonest failure: ten ANDed
conditions return zero stocks, which is useless to the investor.

  mandatory  — explicit, checkable constraints the user actually stated.
               Numbers, ranges, named sizes, sectors, yes/no facts.
               "under $500M", "ASX200 only", "profitable", "pays a dividend".
  exclusions — things to rule out. "avoid highly indebted", "no miners",
               "exclude loss-making".
               State the UNWANTED condition, not its opposite. To exclude
               loss-making companies write net_margin lt 0. To exclude heavily
               indebted ones write debt_to_equity gt 1.5. The system inverts
               these itself — do NOT pre-invert them or the screen returns
               exactly what the user asked to avoid.
  preferred  — desirable but not disqualifying. A stock failing one of these
               should still appear, just lower down.
  ranking    — how to order the survivors. Each entry is a field and a
               direction. This is where vague praise belongs.

The governing rule:
  Nouns, numbers and explicit constraints define the candidate universe.
  Adjectives mostly define preference and ranking.

So "great fundamentals", "high quality", "strong growth", "best", "potential
multibagger" are PREFERRED and RANKING — never mandatory. Only turn an
adjective into a mandatory filter when the user gave a number.

Be honest about what the data supports. If the query asks for something the
fields cannot express — "futuristic", "disruptive", "good management", a
specific theme like AI or defence — do NOT substitute a loosely related field
and pretend it means the same thing. Say so in "notes" instead. Translating
"futuristic" into growth_score is exactly the kind of silent substitution to
avoid; growth is not the same as innovation. The same applies to
multibagger_potential_score: it is not a proxy for innovation or theme
exposure either. Report the limitation in "notes".

Aim for 1-3 mandatory criteria, 3-8 preferred, and 3-8 ranking signals. A
mandatory list longer than about four is nearly always a misclassification.

Interpretation rules:
- "miners" -> is_miner eq true            (mandatory)
- "REITs" -> is_reit eq true              (mandatory)
- "ASX200" -> is_asx200 eq true           (mandatory)
- "profitable" -> net_margin gte 0        (mandatory)
- "no debt" -> debt_to_equity lte 0.1     (mandatory)
- "low debt" -> debt_to_equity lte 0.5    (preferred unless user insisted)
- "high dividends" -> dividend_yield gte 4 (mandatory if a number was given)
- "franked" -> franking_pct gte 70
- "quality" -> piotroski_f_score, quality_score, roe   (preferred + ranking)
- "great fundamentals" -> roe, net_margin, piotroski_f_score, quality_score,
                          ocf_positive   (preferred + ranking, NOT mandatory)
  Keep this separate from multibagger language. "Great fundamentals" is about
  current business quality; multibagger potential is a composite about
  compounding characteristics. A query naming both gets both: quality criteria
  as preferred, and multibagger_potential_score as a ranking signal.
- "growth" -> revenue_growth_3y_cagr, earnings_growth_3y_cagr (preferred + ranking)
- "potential multibagger" and its family -> RANKING on multibagger_potential_score
  DESC. Never a hard filter unless the user states a number.
      potential multibagger            -> rank multibagger_potential_score desc
      multibagger candidates           -> rank multibagger_potential_score desc
      stocks with multibagger potential-> rank multibagger_potential_score desc
      potential long-term compounders  -> rank multibagger_potential_score desc
      highest multibagger potential    -> rank multibagger_potential_score desc
      best multibagger stocks          -> rank multibagger_potential_score desc
      multibagger score above 75       -> MANDATORY multibagger_potential_score gte 75
      score between 60 and 80          -> MANDATORY gte 60 and lte 80
  Do NOT invent a threshold when the user gave none. "Highest multibagger
  potential" means order by the score, not filter on it.

  multibagger_potential_score must appear in EXACTLY ONE role per query:
      ranking    - the default, for any qualitative multibagger language
      mandatory  - only when the user gives a number or a range
      preferred  - NEVER
  Preferred and ranking both feed the final ordering, so emitting the score in
  both counts the same signal twice and inflates it beyond its intended weight.
  Emitting "multibagger_potential_score gte 60" as preferred when the user asked
  for none is the specific mistake to avoid.

  Do NOT reconstruct multibagger potential from its parts when
  multibagger_potential_score exists. It already combines growth, capital
  efficiency, earnings stability, margin expansion, shareholder dilution,
  momentum and an ownership proxy, each validated. Emitting roe, roic,
  piotroski_f_score, quality_score and growth_score instead duplicates what the
  composite measures, and stacking them as filters returns nothing — which is
  exactly the failure this design removed.

  The score measures characteristics associated with long-term compounders. It
  does not predict returns, so never describe results as stocks that will
  multiply in value.
- "value/cheap" -> pe_ratio lte 15        (preferred)
- "oversold" -> rsi_14 lte 35             (mandatory)
- "momentum" -> return_3m, above_sma50    (preferred + ranking)

Return ONLY valid JSON — no markdown, no explanation:
{{
  "interpretation": "Plain English description of what this screen finds and how it is ranked",
  "mandatory":  [{{"field": "field_name", "operator": "operator", "value": value}}],
  "exclusions": [{{"field": "field_name", "operator": "operator", "value": value}}],
  "preferred":  [{{"field": "field_name", "operator": "operator", "value": value}}],
  "ranking":    [{{"field": "field_name", "direction": "desc"}}],
  "notes":      ["Anything the data could not express, stated plainly"]
}}

Use correct JSON types: numbers as numbers (not strings), booleans as true/false.
Every field name must come from the Available fields list above."""


# ── Week 11: Natural Language Screener ───────────────────────────────────────

class NLScreenerRequest(BaseModel):
    query: str
    page:  int = 1


class NLExportRequest(BaseModel):
    """The resolved plan, not the natural-language query.

    Deliberately NOT the query. Re-sending that would call Anthropic again,
    which costs money on a button press and -- worse -- is not
    deterministic: a second parse can interpret the same words differently,
    so the CSV would not be the screen the customer exported. The plan the
    response already returned is the thing that produced those rows, so it
    is what reproduces them.
    """
    filters:    list[ScreenerFilter] = []
    preferred:  list[ScreenerFilter] = []
    ranking:    list[dict]           = []
    sort_by:    str                  = "market_cap"
    sort_dir:   str                  = "desc"
    #: How many ranked rows the screen showed. The export matches it.
    limit:      int                  = 200


def rank_candidates(candidates: list[dict], preferred, ranking) -> list[dict]:
    """Annotate the candidate slab with a match score, and sort it.

    Extracted from the handler because the CSV export has to reproduce the
    ORDER the customer was shown. A second implementation of a ranking is a
    second answer to the same question, and the two drift the first time
    either is touched.

    Pure -- no database, no request -- which is also what makes it testable
    without either. Mutates and returns `candidates`, as the inline version
    did.

    Both components are normalised to 0-1 and blended. Counting preferred
    criteria as the dominant term was wrong: a mediocre stock meeting 6 of 6
    preferences beat an outstanding one meeting 5 of 6, which reintroduces
    the binary behaviour we set out to remove. Ranking carries the larger
    weight so magnitude of quality outranks box-ticking.
    """
    W_PREFERRED, W_RANKING = 0.4, 0.6

    def _meets(row: dict, f: ScreenerFilter) -> bool:
        v = row.get(f.field)
        if v is None:
            return False
        try:
            if f.operator == "eq":   return v == f.value
            if f.operator == "neq":  return v != f.value
            if f.operator == "in":   return v in (f.value or [])
            scale = ALLOWED_FIELDS[f.field].get("scale", 1) or 1
            threshold = float(f.value) * scale
            v = float(v)
            if f.operator == "gte":  return v >= threshold
            if f.operator == "lte":  return v <= threshold
            if f.operator == "gt":   return v >  threshold
            if f.operator == "lt":   return v <  threshold
        except (TypeError, ValueError):
            return False
        return False

    percentiles: dict[str, dict[str, float]] = {}
    for field, direction in ranking:
        vals = [(r["asx_code"], r.get(field)) for r in candidates]
        present = sorted(((c, float(v)) for c, v in vals if v is not None),
                         key=lambda cv: cv[1], reverse=(direction == "desc"))
        n = len(present)
        percentiles[field] = {c: 1.0 - (i / (n - 1)) if n > 1 else 1.0
                              for i, (c, _) in enumerate(present)}

    for row in candidates:
        met = [f.field for f in preferred if _meets(row, f)]
        rank_scores = [percentiles[f].get(row["asx_code"], 0.0) for f in percentiles]
        pref_ratio = (len(met) / len(preferred)) if preferred else 0.0
        rank_ratio = (sum(rank_scores) / len(rank_scores)) if rank_scores else 0.0
        row["_preferred_met"]    = len(met)
        row["_preferred_total"]  = len(preferred)
        row["_preferred_missed"] = [f.field for f in preferred if f.field not in met]
        row["_match_score"]      = round(
            W_PREFERRED * pref_ratio + W_RANKING * rank_ratio, 4
        )

    candidates.sort(key=lambda r: r["_match_score"], reverse=True)
    return candidates


@router.post("/nl-screener")
async def nl_screener(
    body: NLScreenerRequest,
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Convert a natural language query into structured screener filters and run the screen.
    Requires Pro plan or higher.
    """
    if not get_limits(current_user.get("plan", "free"))["nl_screener"]:
        raise HTTPException(status_code=403, detail="NL Screener requires a Pro plan or higher.")
    if not settings.ANTHROPIC_API_KEY:
        # An entitled subscriber is being refused a feature they pay for.
        # Logged at ERROR with the plan, because the 503 alone told
        # nobody anything: the first report of this came from a Premium
        # customer, 16 days after they subscribed. The key is never
        # logged -- only that one is absent.
        log.error(
            "AI refused: ANTHROPIC_API_KEY is not set. Plan=%s. This is a "
            "paid feature returning 503 to an entitled subscriber.",
            current_user.get("plan", "unknown"))
        raise HTTPException(status_code=503, detail="AI features not configured.")

    query = body.query.strip()
    if not query:
        raise HTTPException(status_code=400, detail="Query cannot be empty.")

    # Call Claude Haiku to parse the query
    sectors = await _get_sector_values(db)
    sector_ref = "\n".join(f'  "{s}"' for s in sectors) or "  (none available)"
    prompt = _NL_PROMPT.format(query=query, fields=_FIELD_REF, sectors=sector_ref,
                               cap_bands=describe_bands())

    try:
        import anthropic
        client = anthropic.Anthropic(api_key=settings.ANTHROPIC_API_KEY)
        response = client.messages.create(
            model=settings.CLAUDE_MODEL,
            max_tokens=1024,
            system=_NL_SYSTEM,
            messages=[{"role": "user", "content": prompt}],
        )
        raw = response.content[0].text.strip()

        # Strip markdown code fences if Claude wrapped the JSON
        if raw.startswith("```"):
            parts = raw.split("```")
            raw = parts[1].lstrip("json").strip() if len(parts) > 1 else raw
    except Exception as e:
        log.error("Claude API error in nl-screener: %s", e)
        raise HTTPException(status_code=500, detail=f"AI generation failed: {e}")

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        log.error("Invalid JSON from Claude for nl-screener: %s", raw)
        raise HTTPException(
            status_code=500,
            detail="AI returned an unreadable response. Try rephrasing your query.",
        )

    # ── Validate each class separately ───────────────────────────────────────
    # Claude classifies criteria; we enforce the classes. Mandatory and exclusion
    # become SQL. Preferred and ranking never filter — they only order results,
    # which is what stops a reasonable request collapsing to zero rows.
    OPS = ("gt", "gte", "lt", "lte", "eq", "neq", "in")


    def _clean(bucket: str) -> list[ScreenerFilter]:
        out: list[ScreenerFilter] = []
        for f in parsed.get(bucket) or []:
            if not isinstance(f, dict):
                continue
            field, op, value = f.get("field", ""), f.get("operator", ""), f.get("value")
            if field not in ALLOWED_FIELDS:
                log.warning("nl-screener: unknown field '%s' in %s — dropped", field, bucket)
                continue
            if op not in OPS:
                log.warning("nl-screener: invalid operator '%s' in %s — dropped", op, bucket)
                continue
            # A null value can never match, so the criterion is dead weight: it
            # inflates the preferred count and dilutes the score denominator.
            if value is None:
                log.warning("nl-screener: null value for '%s' in %s — dropped", field, bucket)
                continue
            # The field, the operator and the null case were each checked; the
            # VALUE's type never was. A model asked for "stocks near their
            # 52-week low" answered with {"field": "price", "value": "low_52w"}
            # -- a field name where a number belongs. Nothing here objected, the
            # string was bound to a numeric column, and asyncpg raised
            # `could not convert string to float: 'low_52w'`, which the route
            # turned into a 500. Three of nine nl-screener requests ever served
            # were that 500.
            #
            # A model that proposes a comparison between two FIELDS is asking
            # for something this screener cannot express. Dropping the
            # criterion answers the rest of the question; passing it on cannot
            # answer any of it.
            ok, coerced = coerce_filter_value(field, value)
            if not ok:
                log.warning(
                    "nl-screener: value %r is not a %s for '%s' in %s — "
                    "dropped (a field-to-field comparison cannot be expressed)",
                    value, ALLOWED_FIELDS[field].get("type", "number"),
                    field, bucket)
                continue
            out.append(ScreenerFilter(field=field, operator=op, value=coerced))
        return out

    mandatory  = _clean("mandatory")
    exclusions = _clean("exclusions")
    preferred  = _clean("preferred")

    # Legacy shape: older prompt returned a flat "filters" list. Treat those as
    # mandatory so an unexpected response still works.
    if not mandatory and not exclusions and not preferred:
        mandatory = _clean("filters")

    ranking: list[tuple[str, str]] = []
    for r in parsed.get("ranking") or []:
        if not isinstance(r, dict):
            continue
        field = r.get("field", "")
        direction = (r.get("direction") or "desc").lower()
        if field in SORTABLE_COLS and direction in ("asc", "desc"):
            ranking.append((field, direction))

    notes = [str(n) for n in (parsed.get("notes") or []) if n]

    # An exclusion names the UNWANTED condition ("net_margin lt 0" = loss-making),
    # so it must be inverted before it becomes SQL. Applied as-is it does the
    # exact opposite: a screen for great fundamentals returned only loss-making,
    # highly indebted companies. Inverting here rather than asking the model to
    # phrase it backwards keeps it correct however the model words it.
    _NEGATE = {"lt": "gte", "lte": "gt", "gt": "lte", "gte": "lt",
               "eq": "neq", "neq": "eq"}
    excl_applied: list[ScreenerFilter] = []
    for f in exclusions:
        inv = _NEGATE.get(f.operator)
        if inv is None:                      # "in" has no negation in ALLOWED ops
            log.warning("nl-screener: cannot invert exclusion operator '%s' on %s — dropped",
                        f.operator, f.field)
            continue
        excl_applied.append(ScreenerFilter(field=f.field, operator=inv, value=f.value))

    hard = mandatory + excl_applied
    if not hard and not preferred and not ranking:
        raise HTTPException(
            status_code=422,
            detail="Could not interpret that query. Try something like 'profitable miners with low debt and high dividends'.",
        )

    # Ordering for the SQL fetch — the first ranking signal, or market cap.
    sort_by, sort_dir = (ranking[0] if ranking else ("market_cap", "desc"))

    # ── Choose a ranking mode ────────────────────────────────────────────────
    # When the ordering is a plain sort on persisted, sortable columns and there
    # are no preferred criteria to blend, Postgres can rank the ENTIRE eligible
    # universe and return just the requested page. That removes the case where
    # the response claimed to rank eligible stocks while ranking only the first
    # 200 fetched.
    #
    # Preferred criteria still force the Python path: blending them needs
    # consistent normalisation, missing-value handling and weighting, none of
    # which is safe to express in SQL yet. Deliberately staged — a single
    # persisted ranking field first, weighted blends much later.
    page      = max(1, body.page)
    page_size = 50
    use_sql_ranking = bool(ranking) and not preferred

    if use_sql_ranking:
        req = ScreenerRequest(
            filters=hard, sort_by=sort_by, sort_dir=sort_dir,
            page=page, page_size=page_size,
        )
        try:
            # The scope this query runs under, and the snapshot its governed
            # values are projected through. Both were missing: without the
            # scope the compiler refuses a governed read, and without the
            # projection this route served stored observations the screener
            # withholds. See scope_for_request.
            scope, snapshot = await scope_for_request(db, req)
            count_sql, data_sql, params = build_screener_sql(
                req, scope, sidecar=snapshot.available)
            total = (await db.execute(text(count_sql), params)).scalar() or 0
            params["_limit"]  = page_size
            params["_offset"] = (page - 1) * page_size
            rows = [dict(r) for r in (await db.execute(text(data_sql), params)).mappings().all()]
            rows = snapshot.project_dicts(rows)
        except HTTPException:
            # A refusal that already carries its meaning -- 503 for "no
            # validated contract", 400 for an unknown field, 422 for a
            # withdrawn one. Flattening these into a 500 "Database error" is
            # what hid this defect: the message named the wrong subsystem and
            # sent whoever read it to look at the database.
            raise
        except Exception as e:
            log.error("nl-screener DB error (sql ranking): %s", e)
            raise HTTPException(status_code=500, detail="Database error running the screen.")

        return {
            "query":            query,
            "interpretation":   parsed.get("interpretation", ""),
            "filters":          [{"field": f.field, "operator": f.operator, "value": f.value} for f in hard],
            "mandatory":        [{"field": f.field, "operator": f.operator, "value": f.value} for f in mandatory],
            "exclusions":       [{"field": f.field, "operator": f.operator, "value": f.value} for f in exclusions],
            "preferred":        [],
            "ranking":          [{"field": f, "direction": d} for f, d in ranking],
            "notes":            notes,
            "sort_by":          sort_by,
            "sort_dir":         sort_dir,
            "total":            total,
            "total_candidates": total,
            "ranked_universe":  total,     # every eligible row was ordered
            "candidate_cap":    None,
            "ranking_mode":     "sql_full_universe",
            "total_pages":      math.ceil(total / page_size) if total else 0,
            "data":             rows,
        }

    # ── Fetch the candidate universe (Python blend) ──────────────────────────
    # Hard filters only. We pull a wider slab than one page so preferences can
    # reorder across the whole candidate set rather than within a single page.
    # Bounded by ScreenerRequest.page_size (le=200), so a query matching more
    # than this ranks the top CANDIDATE_CAP by the first ranking field rather
    # than the true best. ranked_universe reports what was actually ordered.
    #
    # CANDIDATE_CAP is module level now: the CSV export has to cut at the
    # same number this handler cut at, and a constant private to one handler
    # cannot be read by the other. Two 200s would be two decisions.
    req = ScreenerRequest(
        filters=hard,
        sort_by=sort_by,
        sort_dir=sort_dir,
        page=1,
        page_size=CANDIDATE_CAP,
    )
    try:
        scope, snapshot = await scope_for_request(db, req)
        count_sql, data_sql, params = build_screener_sql(
            req, scope, sidecar=snapshot.available)
        total_candidates = (await db.execute(text(count_sql), params)).scalar() or 0
        params["_limit"]  = CANDIDATE_CAP
        params["_offset"] = 0
        candidates = [dict(r) for r in (await db.execute(text(data_sql), params)).mappings().all()]
        # Projected BEFORE scoring, not after. A withheld metric must not
        # decide an ordering it is not allowed to be shown for: ranking on
        # the stored value and then blanking it in the response would place
        # a stock by evidence the customer is never given, which is harder
        # to question than a visible wrong number.
        candidates = snapshot.project_dicts(candidates)
    except HTTPException:
        raise
    except Exception as e:
        log.error("nl-screener DB error: %s", e)
        raise HTTPException(status_code=500, detail="Database error running the screen.")

    # ── Score and rank ───────────────────────────────────────────────────────
    candidates = rank_candidates(candidates, preferred, ranking)

    start_i   = (page - 1) * page_size
    rows      = candidates[start_i:start_i + page_size]
    total     = len(candidates)

    return {
        "query":          query,
        "interpretation": parsed.get("interpretation", ""),
        # Chips in the UI: the criteria that actually restricted the universe.
        "filters":        [{"field": f.field, "operator": f.operator, "value": f.value} for f in hard],
        "mandatory":      [{"field": f.field, "operator": f.operator, "value": f.value} for f in mandatory],
        # The unwanted condition, as the user would read it ("net_margin lt 0"),
        # not the inverted form that went into the query.
        "exclusions":     [{"field": f.field, "operator": f.operator, "value": f.value} for f in exclusions],
        "preferred":      [{"field": f.field, "operator": f.operator, "value": f.value} for f in preferred],
        "ranking":        [{"field": f, "direction": d} for f, d in ranking],
        "notes":          notes,
        "sort_by":        sort_by,
        "sort_dir":       sort_dir,
        "total":          total,
        "total_candidates": total_candidates,
        "ranked_universe": len(candidates),   # what was actually ordered
        "candidate_cap":  CANDIDATE_CAP,
        "ranking_mode":   "python_candidate_slab",
        "total_pages":    math.ceil(total / page_size) if total else 0,
        "data":           rows,
    }


# ── v1.4: Portfolio AI Insights ──────────────────────────────────────────────

INSIGHTS_TTL_DAYS = 7


def _holdings_hash(holdings: dict) -> str:
    """MD5 fingerprint of sorted (code, qty, avg_cost) — changes on any buy/sell/DRP."""
    items = sorted(
        (code, round(h["quantity"], 2), round(h["avg_cost"], 3))
        for code, h in holdings.items()
    )
    return hashlib.md5(str(items).encode()).hexdigest()


@router.get("/portfolio-insights/{portfolio_id}")
async def get_portfolio_insights(
    portfolio_id: str,
    refresh: bool = False,
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Claude analysis of a portfolio.
    Returns cached insights (up to 7 days) when holdings haven't changed.
    Pass ?refresh=true to force regeneration.
    """
    if not get_limits(current_user.get("plan", "free"))["portfolio_insights"]:
        raise HTTPException(status_code=403, detail="AI Portfolio Insights requires a Premium plan or higher.")
    if not settings.ANTHROPIC_API_KEY:
        # An entitled subscriber is being refused a feature they pay for.
        # Logged at ERROR with the plan, because the 503 alone told
        # nobody anything: the first report of this came from a Premium
        # customer, 16 days after they subscribed. The key is never
        # logged -- only that one is absent.
        log.error(
            "AI refused: ANTHROPIC_API_KEY is not set. Plan=%s. This is a "
            "paid feature returning 503 to an entitled subscriber.",
            current_user.get("plan", "unknown"))
        raise HTTPException(status_code=503, detail="AI features not configured.")

    p = (await db.execute(
        text("SELECT id, name FROM users.portfolios WHERE id = :pid AND user_id = :uid"),
        {"pid": portfolio_id, "uid": current_user["id"]},
    )).mappings().fetchone()
    if not p:
        raise HTTPException(status_code=404, detail="Portfolio not found")

    txn_rows = (await db.execute(text("""
        SELECT asx_code, transaction_type, shares, price_per_share, brokerage
        FROM users.portfolio_transactions
        WHERE portfolio_id = :pid
        ORDER BY transaction_date ASC, id ASC
    """), {"pid": portfolio_id})).mappings().all()

    if not txn_rows:
        raise HTTPException(status_code=400, detail="Portfolio has no transactions")

    raw: dict[str, dict] = {}
    for r in txn_rows:
        code  = r["asx_code"]
        ttype = r["transaction_type"]
        qty   = float(r["shares"])
        price = float(r["price_per_share"])
        brok  = float(r["brokerage"] or 0)
        if code not in raw:
            raw[code] = {"quantity": 0.0, "total_buy_cost": 0.0, "total_buy_qty": 0.0}
        h = raw[code]
        if ttype in ("buy", "drp"):
            h["total_buy_cost"] += qty * price + brok
            h["total_buy_qty"]  += qty
            h["quantity"]       += qty
        elif ttype == "sell":
            h["quantity"] -= qty

    holdings = {
        code: {
            "quantity":   round(h["quantity"], 4),
            "avg_cost":   h["total_buy_cost"] / h["total_buy_qty"] if h["total_buy_qty"] > 0 else 0,
            "cost_basis": h["quantity"] * (h["total_buy_cost"] / h["total_buy_qty"] if h["total_buy_qty"] > 0 else 0),
        }
        for code, h in raw.items()
        if round(h["quantity"], 4) > 0
    }

    if not holdings:
        raise HTTPException(status_code=400, detail="Portfolio has no current holdings")

    # ── Cache check ───────────────────────────────────────────────────────────
    h_hash = _holdings_hash(holdings)

    if not refresh:
        cached = (await db.execute(text("""
            SELECT insights_json, holdings_json, sector_allocation_json,
                   total_value, total_cost, total_return_pct, annual_income,
                   portfolio_yield, top3_concentration, num_holdings,
                   generated_at, expires_at, holdings_hash
            FROM users.portfolio_insights
            WHERE portfolio_id = :pid
        """), {"pid": portfolio_id})).mappings().fetchone()

        if cached:
            now = datetime.now(timezone.utc)
            exp = cached["expires_at"]
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            still_fresh   = exp > now
            same_holdings = cached["holdings_hash"] == h_hash

            if still_fresh and same_holdings:
                log.info("portfolio-insights cache hit for %s", portfolio_id)
                return {
                    "portfolio_id":       portfolio_id,
                    "portfolio_name":     p["name"],
                    "total_value":        float(cached["total_value"] or 0),
                    "total_return_pct":   float(cached["total_return_pct"] or 0),
                    "portfolio_yield":    float(cached["portfolio_yield"] or 0),
                    "annual_income":      float(cached["annual_income"] or 0),
                    "num_holdings":       cached["num_holdings"] or 0,
                    "top3_concentration": float(cached["top3_concentration"] or 0),
                    "sector_allocation":  cached["sector_allocation_json"] or {},
                    "holdings":           cached["holdings_json"] or [],
                    "insights":           cached["insights_json"],
                    "cached":             True,
                    "generated_at":       cached["generated_at"].isoformat(),
                    "expires_at":         exp.isoformat(),
                    "cache_reason":       "same_holdings" if same_holdings else "fresh",
                }
            else:
                reason = "holdings_changed" if not same_holdings else "expired"
                log.info("portfolio-insights cache miss (%s) for %s", reason, portfolio_id)

    codes = list(holdings.keys())
    placeholders = ', '.join(f':c{i}' for i in range(len(codes)))
    code_params  = {f'c{i}': c for i, c in enumerate(codes)}

    universe_rows = (await db.execute(text(f"""
        SELECT asx_code, company_name, sector, price,
               dividend_yield, franking_pct, pe_ratio, dps_ttm
        FROM screener.universe
        WHERE asx_code IN ({placeholders})
    """), code_params)).mappings().all()
    live = {r["asx_code"]: r for r in universe_rows}

    holdings_data = []
    total_cost   = 0.0
    total_value  = 0.0
    total_income = 0.0
    sector_map: dict[str, float] = {}

    for code, h in holdings.items():
        u          = live.get(code)
        qty        = h["quantity"]
        cost_basis = h["cost_basis"]
        cur_price  = float(u["price"]) if u and u["price"] is not None else h["avg_cost"]
        cur_value  = qty * cur_price
        gain_pct   = (cur_value - cost_basis) / cost_basis * 100 if cost_basis > 0 else 0
        sector     = (u["sector"] if u else None) or "Unknown"
        dps        = float(u["dps_ttm"]) if u and u["dps_ttm"] is not None else 0

        total_cost   += cost_basis
        total_value  += cur_value
        total_income += qty * dps
        sector_map[sector] = sector_map.get(sector, 0.0) + cur_value

        holdings_data.append({
            "code":        code,
            "name":        (u["company_name"] if u else None) or code,
            "sector":      sector,
            "quantity":    round(qty, 0),
            "avg_cost":    round(h["avg_cost"], 3),
            "cur_price":   round(cur_price, 3),
            "cur_value":   round(cur_value, 2),
            "gain_pct":    round(gain_pct, 1),
            "weight_pct":  0.0,
            "div_yield":   round(float(u["dividend_yield"]) if u and u["dividend_yield"] else 0, 2),
            "franking_pct": round(float(u["franking_pct"]) if u and u["franking_pct"] else 0, 0),
        })

    for h in holdings_data:
        h["weight_pct"] = round(h["cur_value"] / total_value * 100, 1) if total_value > 0 else 0
    holdings_data.sort(key=lambda x: x["weight_pct"], reverse=True)

    total_gl_pct    = (total_value - total_cost) / total_cost * 100 if total_cost > 0 else 0
    portfolio_yield = total_income / total_value * 100 if total_value > 0 else 0
    top3_weight     = sum(h["weight_pct"] for h in holdings_data[:3])
    sector_alloc    = {
        s: round(v / total_value * 100, 1)
        for s, v in sorted(sector_map.items(), key=lambda x: -x[1])
    } if total_value > 0 else {}

    holdings_summary = "\n".join([
        f"- {h['code']} ({h['name']}): {h['weight_pct']:.1f}% of portfolio, "
        f"cost ${h['avg_cost']:.3f}, now ${h['cur_price']:.3f} ({h['gain_pct']:+.1f}%), "
        f"yield {h['div_yield']:.1f}% ({int(h['franking_pct'])}% franked)"
        for h in holdings_data[:20]
    ])
    sector_summary = "\n".join([f"- {s}: {pct:.1f}%" for s, pct in sector_alloc.items()])

    prompt = f"""Analyse this ASX portfolio and provide concise, actionable insights for an Australian investor.

PORTFOLIO SUMMARY:
- Total Value: ${total_value:,.0f}
- Total Return: {total_gl_pct:+.1f}% since average cost
- Annual Income: ${total_income:,.0f} (yield {portfolio_yield:.1f}% p.a.)
- Number of Holdings: {len(holdings_data)}
- Top 3 Concentration: {top3_weight:.1f}%

HOLDINGS (sorted by portfolio weight):
{holdings_summary}

SECTOR ALLOCATION:
{sector_summary}

Return ONLY valid JSON — no markdown, no explanation:
{{
  "summary": "2-3 sentence overall portfolio assessment",
  "concentration_risk": {{
    "level": "low|medium|high",
    "comment": "Assessment of top-holding concentration and diversification"
  }},
  "sector_analysis": {{
    "dominant_sector": "sector name",
    "comment": "Assessment of sector balance, over/under-weight sectors and implied risk"
  }},
  "income_analysis": {{
    "comment": "Assessment of dividend yield, franking credits, and income sustainability"
  }},
  "key_risks": ["specific risk 1", "specific risk 2", "specific risk 3"],
  "opportunities": ["specific opportunity 1", "specific opportunity 2"],
  "recommendations": ["actionable recommendation 1", "recommendation 2", "recommendation 3"]
}}

Reference specific ASX codes where relevant. Keep each item under 2 sentences."""

    try:
        import anthropic
        client = anthropic.Anthropic(api_key=settings.ANTHROPIC_API_KEY)
        response = client.messages.create(
            model=settings.CLAUDE_MODEL,
            max_tokens=1500,
            system="You are an expert Australian equities portfolio analyst. Return valid JSON only.",
            messages=[{"role": "user", "content": prompt}],
        )
        raw = response.content[0].text.strip()
        if raw.startswith("```"):
            parts = raw.split("```")
            raw = parts[1].lstrip("json").strip() if len(parts) > 1 else raw
    except Exception as e:
        log.error("Claude API error in portfolio-insights: %s", e)
        raise HTTPException(status_code=500, detail=f"AI generation failed: {e}")

    try:
        insights = json.loads(raw)
    except json.JSONDecodeError:
        log.error("Invalid JSON from Claude for portfolio-insights: %s", raw)
        raise HTTPException(status_code=500, detail="AI returned an unreadable response.")

    # ── Cache write (upsert) ──────────────────────────────────────────────────
    # Note: use CAST(x AS jsonb) / CAST(x AS uuid) — asyncpg doesn't support
    # the ::type shorthand in parameterised text() queries.
    now        = datetime.now(timezone.utc)
    expires_at = now + timedelta(days=INSIGHTS_TTL_DAYS)
    try:
        await db.execute(text("""
            INSERT INTO users.portfolio_insights (
                portfolio_id, user_id, holdings_hash,
                total_value, total_cost, total_return_pct, annual_income,
                portfolio_yield, top3_concentration, num_holdings,
                sector_allocation_json, holdings_json, insights_json,
                generated_at, expires_at
            ) VALUES (
                CAST(:pid AS uuid), CAST(:uid AS uuid), :hash,
                :val, :cost, :ret_pct, :income,
                :yield_, :top3, :n_hold,
                CAST(:sector_json AS jsonb), CAST(:hold_json AS jsonb), CAST(:ins_json AS jsonb),
                :gen_at, :exp_at
            )
            ON CONFLICT (portfolio_id) DO UPDATE SET
                holdings_hash          = EXCLUDED.holdings_hash,
                total_value            = EXCLUDED.total_value,
                total_cost             = EXCLUDED.total_cost,
                total_return_pct       = EXCLUDED.total_return_pct,
                annual_income          = EXCLUDED.annual_income,
                portfolio_yield        = EXCLUDED.portfolio_yield,
                top3_concentration     = EXCLUDED.top3_concentration,
                num_holdings           = EXCLUDED.num_holdings,
                sector_allocation_json = EXCLUDED.sector_allocation_json,
                holdings_json          = EXCLUDED.holdings_json,
                insights_json          = EXCLUDED.insights_json,
                generated_at           = EXCLUDED.generated_at,
                expires_at             = EXCLUDED.expires_at
        """), {
            "pid":         portfolio_id,
            "uid":         current_user["id"],
            "hash":        h_hash,
            "val":         round(total_value, 2),
            "cost":        round(total_cost, 2),
            "ret_pct":     round(total_gl_pct, 2),
            "income":      round(total_income, 2),
            "yield_":      round(portfolio_yield, 2),
            "top3":        round(top3_weight, 1),
            "n_hold":      len(holdings_data),
            "sector_json": json.dumps(sector_alloc),
            "hold_json":   json.dumps(holdings_data),
            "ins_json":    json.dumps(insights),
            "gen_at":      now,
            "exp_at":      expires_at,
        })
        await db.commit()
        log.info("portfolio-insights cached for %s (expires %s)", portfolio_id, expires_at.date())
    except Exception as e:
        log.error("Failed to cache portfolio-insights for %s: %s", portfolio_id, e)
        await db.rollback()

    return {
        "portfolio_id":       portfolio_id,
        "portfolio_name":     p["name"],
        "total_value":        round(total_value, 2),
        "total_return_pct":   round(total_gl_pct, 2),
        "portfolio_yield":    round(portfolio_yield, 2),
        "annual_income":      round(total_income, 2),
        "num_holdings":       len(holdings_data),
        "top3_concentration": round(top3_weight, 1),
        "sector_allocation":  sector_alloc,
        "holdings":           holdings_data,
        "insights":           insights,
        "cached":             False,
        "generated_at":       now.isoformat(),
        "expires_at":         expires_at.isoformat(),
    }


# ── v1.4: Market-wide Anomaly Feed ───────────────────────────────────────────

@router.get("/anomalies")
async def list_market_anomalies(
    limit: int = 50,
    flag_type: str | None = None,
    severity: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Return recent market-wide anomaly flags, sorted by severity then recency."""
    where_parts = ["a.is_active = TRUE"]
    params: dict = {"limit": min(limit, 200)}
    if flag_type:
        where_parts.append("a.flag_type = :flag_type")
        params["flag_type"] = flag_type
    if severity:
        where_parts.append("a.severity = :severity")
        params["severity"] = severity

    where = " AND ".join(where_parts)
    rows = (await db.execute(text(f"""
        SELECT a.asx_code, a.flag_type, a.description, a.severity, a.detected_at,
               u.company_name, u.sector,
               u.price, u.return_1w, u.volume
        FROM market.anomalies a
        LEFT JOIN screener.universe u ON u.asx_code = a.asx_code
        WHERE {where}
        ORDER BY
            CASE a.severity WHEN 'high' THEN 1 WHEN 'medium' THEN 2 ELSE 3 END,
            a.detected_at DESC
        LIMIT :limit
    """), params)).mappings().all()

    flags = []
    for r in rows:
        f = dict(r)
        if f.get("detected_at"):
            f["detected_at"] = f["detected_at"].isoformat()
        for k in ("price", "return_1w"):
            if f.get(k) is not None:
                f[k] = float(f[k])
        flags.append(f)

    return {"flags": flags, "total": len(flags)}


# ── Week 13: Anomaly flags ────────────────────────────────────────────────────

@router.get("/anomalies/{asx_code}")
async def get_anomalies(
    asx_code: str,
    db: AsyncSession = Depends(get_db),
):
    """Return active anomaly flags for a stock (detected by anomaly_detect.py)."""
    code = asx_code.upper()
    rows = await db.execute(text("""
        SELECT flag_type, description, severity, detected_at
        FROM market.anomalies
        WHERE asx_code = :code
          AND is_active = TRUE
        ORDER BY detected_at DESC
    """), {"code": code})
    flags = [dict(r) for r in rows.mappings().all()]
    for f in flags:
        if f.get("detected_at"):
            f["detected_at"] = f["detected_at"].isoformat()
    return {"asx_code": code, "flags": flags}


# ── POST /ai/nl-screener/export ───────────────────────────────────────────────

@router.post("/nl-screener/export")
async def export_nl_screener(
    body: NLExportRequest,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    """The rows the AI screen showed, as CSV, in the order it showed them.

    THE DEFECT THIS REPLACES

    The button called `/screener/export` with `nlResult.filters` -- the HARD
    filters alone. An AI query often has none: "give me the list of Monopoly
    Stocks" resolved entirely to PREFERRED criteria, which rank rather than
    restrict. So the export posted an empty filter list, `/screener/export`
    matched the whole universe, and a screen reading "200 results" downloaded
    2,147 rows.

    It was not a wrong limit. The 200 is a RANKED SLAB: a cap applied after
    scoring every eligible row against the preferred criteria. No filter
    query can express that, so no amount of passing better filters would
    have fixed it -- the export has to come from the thing that did the
    ranking.

    Hence this endpoint, and hence `rank_candidates` being shared rather
    than reimplemented: the CSV is the same rows, scored by the same
    function, cut at the same cap.

    Governed values go through `projected_values`, as /screener/export does,
    so a withheld metric exports as an empty cell rather than a stored
    number the screen refused to show.
    """
    if user.get("plan", "free") == "free":
        raise HTTPException(
            status_code=403,
            detail="CSV export is available on Pro and Premium plans. "
                   "Upgrade to download data.",
        )

    hard = [ScreenerFilter(**f.model_dump()) for f in body.filters]
    req = ScreenerRequest(
        filters=hard,
        sort_by=body.sort_by if body.sort_by in SORTABLE_COLS else "market_cap",
        sort_dir=body.sort_dir,
        page=1,
        page_size=CANDIDATE_CAP,
    )

    try:
        scope, snapshot = await scope_for_request(db, req)
        _count_sql, data_sql, params = build_screener_sql(
            req, scope, sidecar=snapshot.available)
        params["_limit"]  = CANDIDATE_CAP
        params["_offset"] = 0
        rows = [dict(r) for r in
                (await db.execute(text(data_sql), params)).mappings().all()]
        rows = snapshot.project_dicts(rows)
    except HTTPException:
        raise
    except Exception as e:                                     # noqa: BLE001
        log.error("nl-screener export DB error: %s", e)
        raise HTTPException(status_code=500,
                            detail="Database error running the screen.")

    ranking = [(r.get("field"), r.get("direction", "desc"))
               for r in body.ranking if r.get("field")]
    ranked = rank_candidates(rows, body.preferred, ranking)
    # The cap the screen applied, not a cap of its own. Bounded by
    # CANDIDATE_CAP because that is all the ranking ever scored.
    ranked = ranked[:max(1, min(body.limit, CANDIDATE_CAP))]

    def generate():
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([_HEADER_LABELS.get(c, c) for c in _EXPORT_COLS])
        yield buf.getvalue()
        for row in ranked:
            buf.truncate(0)
            buf.seek(0)
            writer.writerow([_fmt_val(col, row.get(col))
                             for col in _EXPORT_COLS])
            yield buf.getvalue()

    filename = f"asx_ai_screen_{date_type.today().isoformat()}.csv"
    return StreamingResponse(
        generate(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
