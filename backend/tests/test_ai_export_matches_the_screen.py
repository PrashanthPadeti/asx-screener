"""
The AI screen said 200 results and the CSV held 2,147
=====================================================
"give me the list of Monopoly Stocks" resolved entirely to PREFERRED
criteria -- market_cap, net_margin, roe, piotroski_f_score -- which RANK
rather than restrict. So the screen's hard-filter list was empty, and the
export button posted it to /screener/export, which matched everything.

    screen:  200 results   (2,146 met the criteria, top 200 by preference)
    CSV:     2,147 rows

It was not a wrong limit. The 200 is a RANKED SLAB: every eligible row
scored against the preferred criteria, then cut. A filter query cannot
express an ordering, so no better filter list would have fixed it -- the
export has to come from the thing that did the ranking.

What is asserted here
---------------------
  * the export exists and is reached by a plan, not a natural-language
    query -- re-parsing would cost money per button press and, being
    non-deterministic, could produce a file that disagrees with the screen
    it came from
  * it uses the SAME ranking function as the screen, not a copy
  * it cuts at the cap the screen cut at, and both read one constant
  * it projects governed values, so a withheld metric exports empty rather
    than as the stored number the screen refused to show
  * the frontend no longer sends hard filters to the generic export

Structural, because importing this route pulls in FastAPI, SQLAlchemy and
the Anthropic client. The behaviour itself was verified against production
on 19 December 2026: 200 rows out, against 2,150 active companies.

Run under pytest, or standalone:
    cd backend && ../asx-venv/bin/python tests/test_ai_export_matches_the_screen.py
"""

import ast
import re
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
AI = BACKEND / "app/api/v1/routes/ai.py"
FRONTEND = BACKEND.parent / "frontend"
PAGE = FRONTEND / "app/screener/page.tsx"
API_TS = FRONTEND / "lib/api.ts"

sys.path.insert(0, str(BACKEND))


class Skipped(Exception):
    """Needs a tree this checkout does not have."""


def _export_fn() -> ast.AsyncFunctionDef:
    tree = ast.parse(AI.read_text(encoding="utf-8"))
    fn = next((n for n in ast.walk(tree)
               if isinstance(n, ast.AsyncFunctionDef)
               and n.name == "export_nl_screener"), None)
    assert fn is not None, (
        "export_nl_screener is gone; the AI screen's CSV would fall back to "
        "whatever the button calls instead")
    return fn


def _export_src() -> str:
    src = AI.read_text(encoding="utf-8")
    fn = _export_fn()
    return "\n".join(src.splitlines()[fn.lineno - 1:fn.end_lineno])


def test_the_export_is_registered_as_a_route():
    src = AI.read_text(encoding="utf-8")
    assert '@router.post("/nl-screener/export")' in src, (
        "the export handler exists but is not routed, so the button reaches "
        "a 404 and the old behaviour is whatever the client falls back to")


def test_the_export_takes_a_plan_and_never_calls_the_model():
    """Determinism, and not paying Anthropic for a download.

    A second parse of the same words can interpret them differently, so an
    export keyed on the query could hand back a file that disagrees with
    the screen it was taken from.
    """
    body = _export_src()
    assert "anthropic" not in body.lower(), (
        "the export path reaches the model; it must work from the resolved "
        "plan the response already returned")
    assert "NLExportRequest" in AI.read_text(encoding="utf-8"), (
        "no request model for the plan")
    fn = _export_fn()
    args = [a.arg for a in fn.args.args]
    assert "body" in args, f"unexpected signature: {args}"


def test_the_export_ranks_with_the_same_function_as_the_screen():
    """Not a copy. Two implementations of one ranking drift."""
    body = _export_src()
    assert "rank_candidates(" in body, (
        "the export does not call rank_candidates, so it either skips the "
        "ranking or has its own")
    # And no second implementation smuggled in beside it.
    assert "W_PREFERRED" not in body, (
        "the export re-implements the scoring weights; that is a second "
        "answer to the question the screen already answered")
    assert "percentiles" not in body, (
        "the export re-implements the percentile ranking")


def test_the_cap_is_one_constant_read_by_both():
    """Two 200s would be two decisions, and they would diverge."""
    src = AI.read_text(encoding="utf-8")
    assigns = [n for n in ast.walk(ast.parse(src))
               if isinstance(n, ast.Assign)
               for t in n.targets
               if isinstance(t, ast.Name) and t.id == "CANDIDATE_CAP"]
    assert len(assigns) == 1, (
        f"CANDIDATE_CAP is assigned {len(assigns)} times; the screen and the "
        f"export must cut at the same number by reading the same name")
    assert "CANDIDATE_CAP" in _export_src(), (
        "the export does not bound its limit by CANDIDATE_CAP, so a caller "
        "could ask for more rows than the ranking ever scored")


def test_the_export_bounds_a_caller_supplied_limit():
    """`limit` arrives from the client and is not trusted.

    Beyond CANDIDATE_CAP there are no ranked rows to give: the slab was
    only ever scored that far. Returning more would mean returning rows in
    an order nothing established.
    """
    body = _export_src()
    assert re.search(r"min\(\s*body\.limit\s*,\s*CANDIDATE_CAP\s*\)", body), (
        "the client's limit is not clamped to CANDIDATE_CAP")


def test_the_export_projects_governed_values():
    """A CSV is kept and analysed long after the contract that withheld a
    metric. An empty cell is lossy; a stale number is wrong."""
    body = _export_src()
    assert "project_dicts(" in body, (
        "the export writes stored rows, so a governed value the screen "
        "withheld is written into a file the customer keeps")
    assert "scope_for_request(" in body, (
        "the export compiles its query without a resolved scope")


def test_the_export_is_plan_gated():
    body = _export_src()
    assert "403" in body and "free" in body, (
        "CSV export is a paid feature everywhere else; this path must not "
        "be the way around that")


# ── The client ──────────────────────────────────────────────────────────────

def test_the_ai_screen_no_longer_exports_through_the_generic_endpoint():
    """The defect, at its origin.

    `exportScreener(nlResult.filters, ...)` sent the hard filters, which for
    a preference-only query is an empty list.
    """
    if not PAGE.exists():
        raise Skipped("the frontend tree")
    src = PAGE.read_text(encoding="utf-8")
    offenders = [i for i, line in enumerate(src.splitlines(), 1)
                 if "exportScreener(" in line and "nlResult" in line]
    assert not offenders, (
        f"line(s) {offenders} still export the AI screen through the generic "
        f"screener export, which knows nothing about the ranking or the cap")
    assert "exportNlScreener(" in src, (
        "the AI export button no longer calls exportNlScreener")


def test_the_client_sends_the_plan_not_the_query():
    if not API_TS.exists():
        raise Skipped("the frontend tree")
    src = API_TS.read_text(encoding="utf-8")
    m = re.search(r"export const exportNlScreener[\s\S]*?\n\}", src)
    assert m, "exportNlScreener is gone from lib/api.ts"
    body = m.group(0)
    for field in ("filters", "preferred", "ranking", "sort_by", "limit"):
        assert field in body, (
            f"the export request omits {field!r}; without it the server "
            f"cannot reproduce the ordering the screen showed")
    assert re.search(r"\bquery\s*:", body) is None, (
        "the client sends the natural-language query, which makes the "
        "export call the model again and risks a different interpretation")


if __name__ == "__main__":
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    failures, skipped = [], []
    for name, fn in tests:
        try:
            fn()
            print(f"  PASS  {name}")
        except Skipped as e:
            skipped.append(name)
            print(f"  SKIP  {name}  - needs {e}")
        except AssertionError as e:
            failures.append(name)
            print(f"  FAIL  {name}  - {e}")
        except Exception as e:                                 # noqa: BLE001
            failures.append(name)
            print(f"  ERROR {name}  - {type(e).__name__}: {e}")
    passed = len(tests) - len(failures) - len(skipped)
    print(f"\n{passed}/{len(tests)} passed"
          + (f", {len(skipped)} skipped" if skipped else ""))
    sys.exit(1 if failures else 0)
