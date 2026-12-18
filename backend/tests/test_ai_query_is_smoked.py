"""
AI Query ran broken for days because nothing executed it
========================================================
On 18 December 2026 AI Query returned "Database error running the screen."
for any query touching a governed metric. The route never resolved a
validated run scope, so `plan_screen` refused every governed read:

    this query reads governed metrics and no validated run scope was
    resolved; an absent sidecar entry cannot be read as APPLICABLE outside
    a known contract

A 503 with a precise meaning, flattened by `except Exception` into a 500
naming the wrong subsystem. It had been failing since at least 13 December,
across two releases, and every deploy reported healthy -- because the smoke
check for this feature was opt-in behind SMOKE_AI and printed
"NOT verified by this run".

Three properties are asserted here, and they are not the same property:

  1. the route resolves a scope and passes it, at EVERY call site
  2. it projects governed values through that snapshot, BEFORE ranking on
     them -- passing the scope alone would have turned a loud failure into
     a silent one, serving stored observations the screener withholds
  3. the smoke check actually runs, and can tell an upstream provider
     failure apart from one of ours

Structural rather than executed, because importing the route pulls in
FastAPI, SQLAlchemy and the Anthropic client, and a check that can only run
where all three are installed is a check that gets skipped exactly when it
matters.

Run under pytest, or standalone:
    cd backend && ../asx-venv/bin/python tests/test_ai_query_is_smoked.py
"""

import ast
import re
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
AI = BACKEND / "app/api/v1/routes/ai.py"
SCREENER = BACKEND / "app/api/v1/routes/screener.py"
SMOKE = BACKEND / "scripts/smoke_primary_features.py"

sys.path.insert(0, str(BACKEND))


def _ai_tree() -> ast.AST:
    return ast.parse(AI.read_text(encoding="utf-8"))


def _calls_to(tree, name: str) -> list:
    return [n for n in ast.walk(tree)
            if isinstance(n, ast.Call)
            and getattr(n.func, "id", None) == name]


# ── 1. The scope ─────────────────────────────────────────────────────────────

def test_every_screener_compile_in_the_ai_route_passes_a_scope():
    """The defect itself.

    `build_screener_sql(req)` is accepted by Python and refused by the
    compiler: `scope` defaults to None and a governed read without a contract
    cannot be planned. So the mistake is an omission, which no signature
    check catches -- it has to be asserted at the call site.
    """
    calls = _calls_to(_ai_tree(), "build_screener_sql")
    assert calls, (
        "no build_screener_sql call found in ai.py; this test has lost its "
        "subject and would pass over a route that no longer compiles screens")

    bare = []
    for call in calls:
        has_positional_scope = len(call.args) >= 2
        has_keyword_scope = any(kw.arg == "scope" for kw in call.keywords)
        if not (has_positional_scope or has_keyword_scope):
            bare.append(call.lineno)
    assert not bare, (
        f"build_screener_sql is called without a scope at line(s) {bare}. "
        f"Every governed query from that call raises a 503 the route reports "
        f"as 'Database error running the screen.'")


def test_the_scope_comes_from_the_shared_resolver():
    """Not reconstructed locally.

    `for_filtering` is what keeps membership and projection separate: an
    ungoverned query must not carry a compute_run predicate, or a newly
    listed company vanishes from results it belongs in. A route that
    resolved its own scope would be one edit away from losing that.
    """
    src = AI.read_text(encoding="utf-8")
    assert "scope_for_request" in src, (
        "ai.py does not use scope_for_request; if it resolves a scope some "
        "other way, it has its own copy of a rule that exists in one place")
    assert "scope_for_request" in SCREENER.read_text(encoding="utf-8"), (
        "scope_for_request is gone from screener.py, so ai.py imports "
        "something that no longer exists")


def test_a_refusal_keeps_its_meaning():
    """503, 400 and 422 must not be flattened into a 500.

    The message named the database, so whoever read it went and looked at
    the database. The handler that produced it is still there -- correctly,
    for real database faults -- so what matters is that HTTPException is
    re-raised before it.
    """
    tree = _ai_tree()
    offenders = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Try):
            continue
        body = ast.dump(node)
        if "build_screener_sql" not in body:
            continue
        names = []
        for handler in node.handlers:
            t = handler.type
            names.append(getattr(t, "id", None)
                         or getattr(getattr(t, "attr", None), "__str__", lambda: None)()
                         or ast.dump(t) if t is not None else "bare")
        if "HTTPException" not in names:
            offenders.append(node.lineno)
        elif names.index("HTTPException") > names.index("Exception") \
                if "Exception" in names else False:
            offenders.append(node.lineno)
    assert not offenders, (
        f"the try block(s) at line(s) {offenders} around build_screener_sql "
        f"catch Exception without re-raising HTTPException first, so a 503 "
        f"'no validated run scope' is reported as a 500 database error")


# ── 2. The projection ────────────────────────────────────────────────────────

def test_the_route_projects_governed_values():
    """Passing the scope alone would be worse than the bug.

    The route returns `"data": rows` straight from SQL. With a scope and no
    projection it would serve governed values the screener withholds -- a
    loud failure replaced by a silent one, which this codebase ranks as the
    worse outcome.
    """
    src = AI.read_text(encoding="utf-8")
    assert "project_dicts" in src, (
        "ai.py does not project its rows through the snapshot, so governed "
        "values leave this route without the contract that governed the "
        "request")
    assert "project_dicts" in SCREENER.read_text(encoding="utf-8"), (
        "Snapshot.project_dicts is gone; ai.py calls something that does "
        "not exist")


def test_rows_are_projected_before_they_are_ranked():
    """Order matters, and it is the whole point.

    Ranking on a stored value and then blanking it in the response would
    place a stock by evidence the customer is never shown. The projection
    has to happen before the scoring loop reads those fields.
    """
    # Inside the HANDLER, not the file. The ranking was extracted into
    # `rank_candidates`, which is defined above the handler, so comparing
    # positions in the whole file said the ranking came first and reported a
    # correct route as broken. Position in a file is not order of execution.
    src = AI.read_text(encoding="utf-8")
    fn = next((n for n in ast.walk(ast.parse(src))
               if isinstance(n, ast.AsyncFunctionDef) and n.name == "nl_screener"),
              None)
    assert fn is not None, "nl_screener is gone; this test lost its subject"
    body = "\n".join(src.splitlines()[fn.lineno - 1:fn.end_lineno])

    i_project = body.find("snapshot.project_dicts(")
    assert i_project != -1, (
        "the candidate slab is never projected, so the Python ranking path "
        "scores on unprojected values")
    i_rank = body.find("rank_candidates(")
    assert i_rank != -1, "the ranking call is gone; this test lost its subject"
    assert i_project < i_rank, (
        "the handler ranks before it projects, so preferences and "
        "percentiles are computed on values the response then withholds")


# ── 3. The smoke check ───────────────────────────────────────────────────────

def test_ai_query_is_smoked_unless_explicitly_disabled():
    """It existed and never ran.

    Opt-in behind SMOKE_AI, it printed "NOT verified by this run" on every
    deploy while the feature was broken. A check that never runs is
    indistinguishable from one that does not exist.
    """
    src = SMOKE.read_text(encoding="utf-8")
    assert "def smoke_ai_query" in src, "the AI Query smoke check is gone"
    assert not re.search(r"if\s+not\s+_truthy\(_env_value\(\"SMOKE_AI\"\)\):",
                         src), (
        "AI Query is skipped whenever SMOKE_AI is unset, which is the "
        "opt-in that hid this outage. It must run unless SMOKE_AI is "
        "explicitly falsy.")
    assert 'if _env_value("SMOKE_AI") is not None' in src, (
        "there is no explicit opt-OUT; a host that genuinely cannot reach "
        "Anthropic needs one, or it will disable the whole smoke run")


def test_an_upstream_failure_does_not_fail_the_release():
    """The original reasoning still holds and is honoured.

    A rate limit or key problem at Anthropic must not fail a deploy for a
    reason unrelated to the code being shipped. It is a SKIP; a refusal
    raised on our side of that call is a FAIL.
    """
    src = SMOKE.read_text(encoding="utf-8")
    assert "UPSTREAM_FAILURE_PREFIX" in src, (
        "nothing distinguishes a provider failure from one of ours, so "
        "either Anthropic's outages fail releases or our own 500s do not")
    # Within smoke_ai_query, not the file. `if code != 200:` appears in every
    # check in this script, so searching the whole text compared the AI
    # skip-branch against the FIRST such line anywhere -- which belongs to a
    # different function. Same mistake as the INSERT column list and the bind
    # detector: asserting on a region wider than the property.
    fn = next((n for n in ast.walk(ast.parse(src))
               if isinstance(n, ast.FunctionDef) and n.name == "smoke_ai_query"),
              None)
    assert fn is not None, "smoke_ai_query is gone"
    body = "\n".join(src.splitlines()[fn.lineno - 1:fn.end_lineno])

    i_skip = body.find("UPSTREAM_FAILURE_PREFIX)")
    i_fail = body.find("if code != 200:")
    assert i_skip != -1, "smoke_ai_query never consults UPSTREAM_FAILURE_PREFIX"
    assert i_fail != -1, "smoke_ai_query no longer fails on a non-200"
    assert i_skip < i_fail, (
        "the upstream check must come before the generic non-200 failure, "
        "or an upstream 500 fails the deploy anyway")


def test_the_upstream_marker_matches_what_the_route_actually_says():
    """A matcher pinned to a message is pinned to a message.

    If the route's wording changes and this does not, the smoke check
    silently starts failing releases for Anthropic's outages -- the exact
    class of defect this project has filed twice as a false positive.
    """
    smoke_src = SMOKE.read_text(encoding="utf-8")
    m = re.search(r'UPSTREAM_FAILURE_PREFIX\s*=\s*"([^"]+)"', smoke_src)
    assert m, "UPSTREAM_FAILURE_PREFIX is not a plain string literal"
    prefix = m.group(1)

    ai_src = AI.read_text(encoding="utf-8")
    assert re.search(r'detail=f?"' + re.escape(prefix), ai_src), (
        f"the smoke check looks for a detail starting {prefix!r}, and no "
        f"raise in ai.py produces that. The marker and the message have "
        f"drifted apart.")


def test_our_own_failure_is_still_a_failure():
    """The other outcome. A check that skips on every 500 guards nothing."""
    # EXECUTABLE lines only. The first version of this matched the bare
    # string anywhere in the file and flagged the comment that explains why
    # our own error must fail -- a matcher reading its own documentation as
    # the offence it warns about, which is finding 22's exact shape and the
    # third time this project has hit it.
    code = "\n".join(line.split("#", 1)[0]
                     for line in SMOKE.read_text(encoding="utf-8").splitlines())
    assert "Database error running the screen" not in code, (
        "the smoke check treats our own database-error message as a skip "
        "condition; that is the exact failure it exists to catch")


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
        except Exception as e:                                 # noqa: BLE001
            failures.append(name)
            print(f"  ERROR {name}  - {type(e).__name__}: {e}")
    print(f"\n{len(tests) - len(failures)}/{len(tests)} passed")
    sys.exit(1 if failures else 0)
