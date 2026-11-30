"""
A market-cap total whose name lied, and a liquidity floor of twenty dollars
===========================================================================
Findings 4a, 4b and 4c. One root cause: `screener.universe.market_cap` is raw
AUD (CBA = 278,727,622,656, measured 30 Nov 2026), and two things were written
as though it were not.

4a/4b — `total_market_cap_bn` holds THOUSANDS of AUD. Measured from
production on 30 Nov 2026:

    /api/v1/market/dashboard   asx200  total_market_cap_bn = 3,295,171,655.1
    /api/v1/market/sectors     Materials                   = 1,080,768,679.708

3.3 billion billion is not a number about the ASX; times 1,000 it is A$3.30
trillion, which is. The open-findings register said "display is correct" and
named two formatters to keep in step. There were FOUR consumers, each with its
own divisor, and three of them were wrong:

    /market page          v / 1e9            -> "$3.3T"            correct
    index detail (total)  v / 1e6 then / 1e3 -> "$3.30T"           correct
    homepage sectors      v / 1e3 + "T"      -> "$1080768.7T"      WRONG
    Browse Sectors        v.toFixed(0) + "B" -> "AUD $1080768680B" WRONG
    index constituents    v / 1e6 + "T"      -> "$278727.62T"      WRONG

That is the failure mode: a field whose name does not state its unit makes
every consumer guess, and a guess that happens to be right is indistinguishable
from one that is wrong until someone reads the rendered page. So the fix is not
"correct the divisors" -- it is to put the unit in the name and have one
formatter. These tests assert that, not the arithmetic.

4c — `liquid_filter` required `market_cap > 20`. Intent: twenty million.
Effect: twenty dollars, so no mover panel had a market-cap floor. The screener
route gets away with bare numbers because its field registry declares
`"scale": 1_000_000`; this module queries the table directly, with no registry.

Run under pytest, or standalone:
    cd backend && ../asx-venv/bin/python tests/test_market_cap_units.py
"""

import ast
import re
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
ENGINE = BACKEND / "compute/engine/market_snapshot.py"
ROUTE = BACKEND / "app/api/v1/routes/market.py"
INDICES = BACKEND / "app/api/v1/routes/indices_funds.py"
SCHEMA = BACKEND / "app/schemas/market.py"
MIGRATIONS = BACKEND.parent / "database/migrations"
FRONTEND = BACKEND.parent / "frontend"

#: Every surface that renders a market-cap total. Named explicitly, because a
#: glob would silently shrink if a file were renamed and these tests would go
#: on passing over a population that no longer contains the defect.
CONSUMERS = (
    "app/market/page.tsx",
    "app/page.tsx",
    "app/screener/components/BrowseSectors.tsx",
    "app/indices/[code]/IndexDetailContent.tsx",
)

sys.path.insert(0, str(BACKEND))


class Skipped(Exception):
    """Needs a tree this checkout does not have."""


def _literal(name: str, path: Path):
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        targets = ([node.target] if isinstance(node, ast.AnnAssign)
                   else node.targets if isinstance(node, ast.Assign) else [])
        for t in targets:
            if isinstance(t, ast.Name) and t.id == name:
                return ast.literal_eval(node.value)
    raise AssertionError(f"{name} not found in {path.name}")


# ── 4c: the liquidity floor ──────────────────────────────────────────────────

def test_the_mover_liquidity_floor_is_twenty_million_not_twenty():
    """The one finding with a behavioural consequence rather than a label.

    Asserted as a VALUE, not as the presence of a constant. A constant named
    MOVER_MIN_MARKET_CAP_AUD and set to 20 would satisfy any check that only
    looked for the name, and would be the identical defect.
    """
    floor = _literal("MOVER_MIN_MARKET_CAP_AUD", ENGINE)
    assert floor == 20_000_000, (
        f"the mover market-cap floor is {floor:,}. In whole AUD -- which is "
        f"what screener.universe.market_cap stores -- twenty million is "
        f"20000000. A value of 20 is twenty dollars, which is the defect: "
        f"six of eleven panels contained a constituent below A$20M, the "
        f"smallest at A$2.7M.")


def test_the_filter_uses_the_constant_rather_than_a_bare_number():
    """A constant nothing interpolates is a comment.

    The point of the named constant is that the unit travels with the number.
    If `liquid_filter` still carries a literal, the constant documents an
    intention the SQL does not implement.
    """
    src = ENGINE.read_text(encoding="utf-8")
    m = re.search(r"liquid_filter\s*=\s*f?\"\"\"(.*?)\"\"\"", src, re.S)
    assert m, "liquid_filter is gone; this test has lost its subject"
    body = m.group(1)
    assert "MOVER_MIN_MARKET_CAP_AUD" in body, (
        f"liquid_filter does not interpolate MOVER_MIN_MARKET_CAP_AUD:\n{body}")
    assert not re.search(r"market_cap\s*>\s*\d", body), (
        f"liquid_filter still compares market_cap against a bare literal, so "
        f"the constant is decorative:\n{body}")


# ── 4a: the stored unit ──────────────────────────────────────────────────────

def test_the_aud_total_is_not_divided():
    """`market_cap` is already AUD, so the AUD total is the plain SUM.

    Checked on every query that produces the field, in the engine and in the
    two live-computed API endpoints -- the register named only the engine, and
    the endpoints compute the same aggregate independently.
    """
    offences = []
    for path in (ENGINE, ROUTE):
        for line in path.read_text(encoding="utf-8").splitlines():
            if "AS total_market_cap_aud" not in line:
                continue
            if re.search(r"/\s*1000", line) or re.search(r"/\s*1e", line):
                offences.append(f"{path.name}: {line.strip()}")
    assert not offences, (
        "the AUD total is divided, so it is not in AUD:\n  "
        + "\n  ".join(offences))


def test_every_producer_of_the_total_emits_the_aud_field():
    """Three producers, not one.

    The engine writes the snapshot tables; market.py computes the summary and
    the sector list live from screener.universe; indices_funds.py sums
    constituents in Python. A fix applied to one of them leaves the others
    serving the old basis under the new name's absence.
    """
    missing = []
    for path in (ENGINE, ROUTE, INDICES):
        src = path.read_text(encoding="utf-8")
        if "total_market_cap_bn" in src and "total_market_cap_aud" not in src:
            missing.append(path.name)
    assert not missing, (
        f"these produce total_market_cap_bn but not total_market_cap_aud: "
        f"{missing}")


def test_the_deprecated_field_is_still_populated():
    """Deliberate: removing it in the same release would break any reader.

    It is kept for one release and documented as thousands. This test exists
    so that 'still there' is a decision with a reason, not an oversight -- and
    so that whoever removes it has to delete this test and read why.
    """
    src = ENGINE.read_text(encoding="utf-8")
    assert "total_market_cap_bn" in src, (
        "total_market_cap_bn is no longer written. That is the right end "
        "state, but it is a SECOND release: delete this test deliberately, "
        "after confirming nothing reads the field.")
    assert "DEPRECATED" in src, (
        "the deprecated field is written with no marker saying so")


def test_the_schema_offers_both_and_documents_which_lies():
    if not SCHEMA.exists():
        raise Skipped("the API tree")
    src = SCHEMA.read_text(encoding="utf-8")
    # FIELD DECLARATIONS, not mentions. The deprecation note names the AUD
    # field in prose, so counting occurrences of the string compared a
    # declaration count against a declaration-plus-prose count.
    aud = len(re.findall(r"^\s*total_market_cap_aud:", src, re.M))
    bn = len(re.findall(r"^\s*total_market_cap_bn:", src, re.M))
    assert aud == bn, (
        f"{aud} classes declare total_market_cap_aud and {bn} declare "
        f"total_market_cap_bn; a class carrying one and not the other would "
        f"omit the AUD total from its responses")
    assert aud > 0, "no schema class declares the AUD total"
    assert "THOUSANDS" in src, (
        "nothing in the schema records that the deprecated field is "
        "thousands, which is the only reason it is confusing")


# ── The migration ────────────────────────────────────────────────────────────

def _migration() -> str:
    """The migration's STATEMENTS, with `--` comments stripped.

    The file's own comment block quotes `UPDATE ... * 1000` while explaining
    the hazard, and matching statements in the raw text picked up the prose
    and reported the real, correctly-guarded UPDATE as missing a guard. A
    check on SQL has to read SQL.
    """
    found = sorted(MIGRATIONS.glob("*market_cap_total_in_aud*.sql"))
    assert found, "the migration adding total_market_cap_aud is missing"
    raw = found[-1].read_text(encoding="utf-8")
    return "\n".join(re.sub(r"--.*$", "", ln) for ln in raw.splitlines())


def test_the_backfill_is_idempotent():
    """migrate.sh runs EVERY migration on every invocation.

    An unguarded `UPDATE ... * 1000` would multiply the same rows again on
    the next run, and again after that. The guard is what makes a re-run a
    no-op, so it is asserted rather than trusted.
    """
    sql = _migration()
    updates = re.findall(r"UPDATE[^;]+;", sql, re.S | re.I)
    assert updates, "the migration adds a column but never backfills history"
    for stmt in updates:
        assert re.search(r"WHERE[^;]*total_market_cap_aud\s+IS\s+NULL",
                         stmt, re.S | re.I), (
            "an UPDATE is not guarded on the new column being NULL, so "
            f"re-running migrate.sh multiplies the rows again:\n{stmt}")


def test_every_backfill_converts_thousands_to_dollars():
    """x 1000, not / 1000 and not 1e6. The direction is the whole point.

    Asserted on EVERY update statement, not on the file. There are two
    backfills -- one per snapshot table -- and a version of this test that
    searched the whole migration for one correct multiplication passed a
    mutation that inverted the first of them, because the second still
    matched. The same shape as asserting an identifier appears somewhere in
    an INSERT rather than in its column list.
    """
    sql = _migration()
    updates = re.findall(r"UPDATE[^;]+;", sql, re.S | re.I)
    assert len(updates) >= 2, (
        f"{len(updates)} backfill statement(s) found; both index_snapshots "
        f"and sector_snapshots need one, and a test over fewer would not "
        f"cover the table it missed")
    for stmt in updates:
        assert re.search(r"total_market_cap_bn\s*\*\s*1000\b", stmt), (
            "a backfill does not multiply the thousands basis by 1,000; a "
            f"wrong factor silently rewrites every historical row:\n{stmt}")
        assert not re.search(r"total_market_cap_bn\s*/\s*1000\b", stmt), (
            f"a backfill DIVIDES, which converts in the wrong "
            f"direction:\n{stmt}")


def test_both_snapshot_tables_get_the_column():
    sql = _migration()
    for table in ("index_snapshots", "sector_snapshots"):
        assert re.search(rf"ALTER TABLE market\.{table}\s+ADD COLUMN", sql), (
            f"market.{table} does not gain total_market_cap_aud, so one of "
            f"the two snapshot tables keeps only the misnamed field")


# ── The consumers ────────────────────────────────────────────────────────────

def test_no_frontend_surface_reads_the_deprecated_total():
    """The defect was four consumers each guessing the unit.

    Reading `_aud` is what makes the guess unnecessary. A surface still
    reading `_bn` is either wrong by 1e6 or compensating locally, and the
    second is how this survived review for as long as it did.
    """
    if not (FRONTEND / "app").exists():
        raise Skipped("the frontend tree")
    offences = []
    for rel in CONSUMERS:
        path = FRONTEND / rel
        if not path.exists():
            offences.append(f"{rel}: FILE MISSING — the population moved")
            continue
        # A property ACCESS, not any mention. Two things legitimately name
        # the field without reading it for display: prose explaining why it is
        # deprecated, and an object literal that must still supply it because
        # the response type declares it. Matching the bare name flagged both.
        for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"\w+\s*\.\s*total_market_cap_bn", line):
                offences.append(f"{rel}:{i}: {line.strip()[:70]}")
    assert not offences, (
        "frontend surfaces still read total_market_cap_bn:\n  "
        + "\n  ".join(offences))


def test_the_consumers_share_one_formatter():
    """One unit needs one formatter; the local ones were the disagreement."""
    if not (FRONTEND / "app").exists():
        raise Skipped("the frontend tree")
    missing = [rel for rel in CONSUMERS
               if "formatMarketCap" not in (FRONTEND / rel).read_text(encoding="utf-8")]
    assert not missing, (
        f"these render a market-cap total without the shared formatter: "
        f"{missing}")


def test_no_consumer_reintroduces_a_local_market_cap_formatter():
    """The specific regression: a new fmtCap/fmtBn with its own divisor."""
    if not (FRONTEND / "app").exists():
        raise Skipped("the frontend tree")
    offences = []
    for rel in CONSUMERS:
        src = (FRONTEND / rel).read_text(encoding="utf-8")
        for m in re.finditer(r"function\s+(fmt\w*(?:Cap|Bn|MktCap)\w*)\s*\(",
                             src):
            offences.append(f"{rel}: {m.group(1)}()")
    assert not offences, (
        "local market-cap formatters are back; use formatMarketCap from "
        "lib/utils so there is one unit and one implementation:\n  "
        + "\n  ".join(offences))


def test_the_shared_formatter_still_takes_whole_aud():
    """Everything above rests on this. If it changed basis, all five surfaces
    would move together and silently."""
    utils = FRONTEND / "lib/utils.ts"
    if not utils.exists():
        raise Skipped("the frontend tree")
    src = utils.read_text(encoding="utf-8")
    m = re.search(r"export function formatMarketCap[^}]*?\{(.*?)\n\}", src, re.S)
    assert m, "formatMarketCap is gone from lib/utils"
    body = m.group(1)
    assert "1_000_000_000_000" in body, (
        "formatMarketCap no longer scales trillions from whole AUD, so the "
        "unit every consumer now passes it is no longer the unit it expects")


def test_the_wrong_unit_comments_are_gone():
    """4b. The arithmetic was right for a stated reason that was wrong, which
    is the state that breaks the next time somebody trusts the prose."""
    path = FRONTEND / "app/indices/[code]/IndexDetailContent.tsx"
    if not path.exists():
        raise Skipped("the frontend tree")
    src = path.read_text(encoding="utf-8")
    assert "is stored in millions of AUD despite" not in src, (
        "the comment claiming total_market_cap_bn is stored in millions is "
        "still there; it is thousands, and it contradicted the formula "
        "beneath it")
    assert "/** Format a constituent market cap stored in millions of AUD. */" not in src, (
        "the comment claiming constituent caps are in millions is still "
        "there; they are raw AUD, which is why CBA rendered as $278727.62T")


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
