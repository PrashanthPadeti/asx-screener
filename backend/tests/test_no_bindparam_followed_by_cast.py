#!/usr/bin/env python
"""
`:param::type` is never substituted, and registers a truncated phantom
=====================================================================
`fetch_announcements` failed every night with

    asyncpg.exceptions.PostgresSyntaxError: syntax error at or near ":"

from `notification_service._log_notification`, which wrote `:meta::jsonb`.

Measured against SQLAlchemy 2.0.36, not reasoned about:

    text("INSERT INTO t (a,b) VALUES (:meta::jsonb, :attempts)")
      binds    -> ['attempts', 'met']
      compiled -> INSERT INTO t (a,b) VALUES (:meta::jsonb, $1)

Two things go wrong at once:

1. **The cast expression is left in the SQL verbatim.** `:attempts`
   became `$1`; `:meta::jsonb` was not substituted at all. Postgres
   received a literal colon and stopped there. That is the reported error.
2. **A truncated phantom parameter is registered.** Not `meta`, and not
   `jsonb` — `met`. The scanner stops one character short of the `::` and
   keeps the shortened name. It is registered as a bind and then never
   rendered, so nothing supplies it and nothing complains.

`:uid::uuid` behaves identically, registering `ui`.

The correct form substitutes cleanly:

    text("... VALUES (CAST(:meta AS jsonb), :attempts)")
      binds    -> ['attempts', 'meta']
      compiled -> ... VALUES (CAST($1 AS jsonb), $2)

The general property, which is what this file actually enforces: **every
bind parameter a statement registers must appear as a `$n` placeholder in
the compiled SQL.** The broken form registers two and renders one. That
holds regardless of what the scanner's regex happens to be, and it catches
any construct that defeats substitution, not only `::`.

Run:  python tests/test_no_bindparam_followed_by_cast.py
      (requires sqlalchemy: /opt/asx-screener/asx-venv/bin/python)
"""

import ast
import re
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parents[1]
BACKEND = _HERE if (_HERE / "app").is_dir() else Path.cwd()

#: A BIND PARAMETER immediately followed by a Postgres cast.
#:
#: The lookbehind is the whole fix. Without it this matched `:regclass::o`
#: inside psycopg2's `SELECT %s::regclass::oid` -- a DOUBLE CAST containing
#: no bind parameter at all -- and so failed at every commit, on
#: scripts/stm/census_unwritten.py:85, for weeks. A permanently red test is
#: worse than no test: it teaches everyone to read a gate failure as noise,
#: and this one sat in the gate output of eight consecutive release gates.
#:
#: A bind's colon is never preceded by another colon, by a word character,
#: or by the `%s` of a psycopg2 placeholder. Verified against:
#:
#:   %s::regclass::oid    no    psycopg2 double cast
#:   a::text::int         no    plain double cast, no bind
#:   $1::regclass::oid    no    asyncpg positional
#:   :meta::jsonb         YES   the defect this suite exists for
#:   :name::text          YES
#:
#: This is the same root cause as the prose-reading false positive in
#: test_company_reads_are_current.py: a text matcher that cannot tell the
#: thing it is looking for from something that merely looks like it.
BAD = re.compile(r'(?<![:\w%]):[a-zA-Z_][a-zA-Z0-9_]*::[a-zA-Z]')

#: An asyncpg positional placeholder in compiled output.
PLACEHOLDER = re.compile(r'\$\d+')


def _executable_sql(sql: str) -> str:
    """The statement with `--` comments removed, as Postgres sees it.

    THE SECOND FALSE POSITIVE IN THIS FILE, and the same root cause as the
    first (finding 22): a matcher that cannot tell the thing it looks for
    from something that merely looks like it.

    On 30 November 2026 a SQL comment was added to the sector aggregate in
    `app/api/v1/routes/market.py` recording what the deprecated
    `total_market_cap_bn` field had been rendering:

        -- were reading AS billions, rendering Materials -- A$1.08
        -- trillion -- as "$1080768.7T" and "AUD $1080768680B".

    `PLACEHOLDER` is `\\$\\d+`, so `A$1.08`, `$1080768.7T` and
    `$1080768680B` counted as three asyncpg placeholders. The query has no
    bind parameters at all, so the check reported "registers 0 bind(s) but
    renders 3 placeholder(s)" and blocked the release gate over prose.

    Stripping comments is not a relaxation: a `$1` inside a comment cannot be
    an unsubstituted parameter, because the comment never reaches the
    planner. It is applied BEFORE `text()` as well as after, so both sides of
    the comparison see the same statement -- counting registered binds over
    the full text while counting rendered placeholders over the stripped text
    would make a `:name` written inside a comment fail for the opposite
    reason.

    A `--` inside a single-quoted literal is left alone, which is what
    Postgres does.
    """
    out = []
    for line in sql.splitlines():
        idx, in_str = None, False
        i = 0
        while i < len(line):
            ch = line[i]
            if ch == "'":
                in_str = not in_str
            elif not in_str and ch == "-" and line[i + 1:i + 2] == "-":
                idx = i
                break
            i += 1
        out.append(line if idx is None else line[:idx])
    return "\n".join(out)

SEARCH_ROOTS = ("app", "compute", "scripts")


def _python_files():
    for root in SEARCH_ROOTS:
        base = BACKEND / root
        if base.is_dir():
            yield from base.rglob("*.py")


def _text_literals():
    """Every `text("...")` string literal in the searched tree, by AST.

    Read out of the source rather than retyped, so these tests exercise
    what ships.
    """
    for path in _python_files():
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, SyntaxError):
            continue
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call)
                    and getattr(node.func, "id", None) == "text"
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)):
                yield path, node.lineno, node.args[0].value


# ── The property: what is registered must be what is rendered ───────────────

def test_every_registered_bind_is_actually_rendered():
    """The real defect, as a property over every text() in the tree.

    `:meta::jsonb` registers `met` and renders nothing. Any construct that
    defeats substitution leaves a literal colon in the SQL for Postgres to
    choke on, so this is the check that would have caught the outage —
    unlike a list of known-bad type names, which `met` would have passed.
    """
    from sqlalchemy.dialects import postgresql

    dialect = postgresql.asyncpg.dialect()
    offenders, checked = [], 0
    for path, lineno, sql in _text_literals():
        from sqlalchemy import text as _text
        # Comments stripped before text(), so registered and rendered are
        # counted over the same statement. See _executable_sql.
        stmt = _text(_executable_sql(sql))
        registered = set(stmt._bindparams)
        try:
            compiled = str(stmt.compile(dialect=dialect))
        except Exception as exc:                               # noqa: BLE001
            offenders.append(
                f"{path.relative_to(BACKEND)}:{lineno} failed to compile: "
                f"{type(exc).__name__}: {exc}")
            continue
        rendered = set(PLACEHOLDER.findall(compiled))
        checked += 1
        if len(rendered) != len(registered):
            offenders.append(
                f"{path.relative_to(BACKEND)}:{lineno} registers "
                f"{len(registered)} bind(s) {sorted(registered)} but renders "
                f"{len(rendered)} placeholder(s) — a parameter was not "
                f"substituted and its colon reaches Postgres")
    assert not offenders, (
        "bind parameters are registered but not rendered:\n  "
        + "\n  ".join(offenders))
    assert checked >= 20, (
        f"only {checked} text() statements compiled; the AST extraction is "
        f"not reading the population it claims to cover")


def test_a_dollar_figure_in_a_comment_is_not_a_placeholder():
    """The exact false positive, as a regression test.

    This blocked a release gate: three dollar amounts written in a SQL
    comment were counted as asyncpg placeholders against a statement with no
    bind parameters.
    """
    from sqlalchemy import text as _text
    from sqlalchemy.dialects import postgresql

    sql = """
        SELECT SUM(market_cap) AS total_market_cap_aud,
               -- rendering Materials -- A$1.08 trillion -- as
               -- "$1080768.7T" and "AUD $1080768680B".
               SUM(market_cap) / 1000.0 AS total_market_cap_bn
        FROM screener.universe
    """
    stmt = _text(_executable_sql(sql))
    compiled = str(stmt.compile(dialect=postgresql.asyncpg.dialect()))
    assert len(set(PLACEHOLDER.findall(compiled))) == len(set(stmt._bindparams)) == 0, (
        "a dollar figure inside a SQL comment is still counted as a bind "
        "placeholder, so prose in a comment can block the gate")


def test_stripping_comments_does_not_hide_a_real_unsubstituted_bind():
    """The other outcome, which is the one that matters.

    A fix that made the check pass by looking at less would be worse than
    the false positive. `:meta::jsonb` registers `met` and renders nothing;
    it must still be caught after comment stripping, and it must be caught
    when it sits on a line that ALSO carries a comment.
    """
    from sqlalchemy import text as _text
    from sqlalchemy.dialects import postgresql

    dialect = postgresql.asyncpg.dialect()
    for sql in (
        "UPDATE t SET meta = :meta::jsonb WHERE id = :id",
        "UPDATE t SET meta = :meta::jsonb  -- $1 is not a real placeholder\n"
        "WHERE id = :id",
    ):
        stmt = _text(_executable_sql(sql))
        compiled = str(stmt.compile(dialect=dialect))
        rendered = set(PLACEHOLDER.findall(compiled))
        registered = set(stmt._bindparams)
        assert len(rendered) != len(registered), (
            f"comment stripping blinded the detector to the defect it "
            f"exists for: {sql!r} registered {sorted(registered)} and "
            f"rendered {sorted(rendered)}")


def test_a_double_dash_inside_a_string_literal_is_not_a_comment():
    """Postgres does not treat it as one, so neither may the stripper.

    Getting this wrong would truncate a statement mid-literal and the
    comparison would then be run against SQL that does not exist.
    """
    sql = "SELECT 'a--b' AS s, :x AS v"
    assert "'a--b'" in _executable_sql(sql), (
        "the stripper cut inside a single-quoted literal")
    assert ":x" in _executable_sql(sql), (
        "the stripper removed executable SQL after a literal containing --")


def test_the_property_catches_the_statement_that_broke_production():
    """Mutation control, on the exact statement from the traceback.

    If this stops failing, the check above is no longer protecting
    anything and the whole file needs re-reading.
    """
    from sqlalchemy import text as _text
    from sqlalchemy.dialects import postgresql

    broken = _text("INSERT INTO t (a,b) VALUES (:meta::jsonb, :attempts)")
    compiled = str(broken.compile(dialect=postgresql.asyncpg.dialect()))
    registered = set(broken._bindparams)
    rendered = set(PLACEHOLDER.findall(compiled))

    assert len(rendered) < len(registered), (
        f"the broken form now substitutes correctly (registered "
        f"{sorted(registered)}, rendered {sorted(rendered)}). SQLAlchemy's "
        f"behaviour has changed; re-derive the defect before trusting the "
        f"check above.")
    assert ":meta::jsonb" in compiled, (
        "the cast expression is no longer left verbatim in the SQL; the "
        "documented mechanism has changed")


def test_the_phantom_parameter_is_truncated_not_the_type_name():
    """Recorded because the first fix got this wrong.

    I claimed `:meta::jsonb` registered `jsonb` as a second parameter. It
    does not — it registers `met`, one character short. A guard written
    around the wrong story (rejecting SQL type names) would have passed
    the live defect.
    """
    from sqlalchemy import text as _text

    assert set(_text(":meta::jsonb")._bindparams) == {"met"}
    assert set(_text(":uid::uuid")._bindparams) == {"ui"}


def test_the_fixed_form_substitutes_cleanly():
    from sqlalchemy import text as _text
    from sqlalchemy.dialects import postgresql

    fixed = _text(
        "INSERT INTO t (a,b) VALUES (CAST(:meta AS jsonb), :attempts)")
    compiled = str(fixed.compile(dialect=postgresql.asyncpg.dialect()))
    assert set(fixed._bindparams) == {"meta", "attempts"}
    assert "CAST($1 AS jsonb)" in compiled, compiled
    assert ":" not in compiled, f"a colon survived compilation: {compiled}"


# ── The cheap textual guard, kept as a fast tripwire ────────────────────────

def test_no_bind_parameter_is_followed_by_a_double_colon_cast():
    """Subsumed by the property above, but runs without a database or a
    dialect and names the offending line directly.

    Comment lines are skipped. The first version of this check was not
    comment-aware and blocked the very next release by flagging a comment
    in announcement_worker.py that quotes `:meta::jsonb` while explaining
    this defect -- a matcher reading its own explanation as the offence it
    warns about, which is a mistake this repo has made repeatedly and has a
    helper for (`_code()` in test_alert_isolation).

    Prose cannot reach Postgres. The executable property is the AST-based
    check above, which parses real statements and is unaffected by any of
    this; losing a commented-out occurrence here costs nothing.
    """
    offenders = []
    for path in _python_files():
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for i, line in enumerate(source.splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#") or stripped.startswith("--"):
                continue
            if BAD.search(line):
                offenders.append(
                    f"{path.relative_to(BACKEND)}:{i}  {stripped[:80]}")
    assert not offenders, (
        "a bind parameter is followed by `::`, which defeats substitution "
        "and sends a literal colon to Postgres — use CAST(:name AS type):"
        "\n  " + "\n  ".join(offenders))


def _scan(source: str) -> list:
    """The textual scan, over a string, so the skipping rule is testable."""
    hits = []
    for i, line in enumerate(source.splitlines(), 1):
        stripped = line.strip()
        if stripped.startswith("#") or stripped.startswith("--"):
            continue
        if BAD.search(line):
            hits.append(i)
    return hits


def test_skipping_comments_does_not_blind_the_detector():
    """The control on the fix that unblocked this release.

    Skipping comment lines is only safe if executable lines are still
    caught. Both halves asserted together, so a future broadening of the
    skip rule that swallows real code fails here.
    """
    source = (
        '# the `:meta::jsonb` defect left a literal colon in the SQL\n'   # 1
        'VALUES (CAST(:meta AS jsonb), :attempts)\n'                      # 2
        '    -- VALUES (:meta::jsonb, :attempts)   historical, commented\n'  # 3
        'VALUES (:payload::json, :id)\n'                                  # 4
    )
    assert _scan(source) == [4], (
        "the scan must ignore the two comment lines and catch line 4; "
        f"it reported {_scan(source)}")


def test_the_detector_catches_the_shape_it_exists_for():
    assert BAD.search("             :status, :error, :meta::jsonb, :attempts,")
    assert BAD.search("VALUES (:uid, 'x', 'user', :meta::jsonb)")
    assert BAD.search("CAST(:uid AS uuid), :payload::json")


def test_the_detector_does_not_flag_the_correct_form():
    for ok in ("VALUES (CAST(:meta AS jsonb), :attempts)",
               "WHERE user_id = CAST(:uid AS uuid)",
               "SELECT a::text FROM t",          # a cast with no bind param
               "WHERE ts > NOW() - INTERVAL '1 day'"):
        assert not BAD.search(ok), f"false positive on: {ok}"


def test_the_codebase_already_preferred_the_safe_form():
    """The convention existed; the three failures were the exceptions."""
    casts = 0
    for path in _python_files():
        try:
            casts += len(re.findall(r'CAST\(:[a-zA-Z_][a-zA-Z0-9_]* AS ',
                                    path.read_text(encoding="utf-8")))
        except (OSError, UnicodeDecodeError):
            continue
    assert casts >= 5, (
        f"only {casts} uses of CAST(:x AS y) found; the claim that this was "
        f"already the house style no longer holds")


if __name__ == "__main__":
    failures = []
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  PASS  {name}")
            except AssertionError as exc:
                print(f"  FAIL  {name}\n        {exc}")
                failures.append(name)
            except Exception as exc:                           # noqa: BLE001
                print(f"  ERROR {name}: {type(exc).__name__}: {exc}")
                failures.append(name)
    total = len([n for n in globals() if n.startswith("test_")])
    print(f"\n{total - len(failures)}/{total} passed")
    sys.exit(1 if failures else 0)
