"""
A stylesheet must not declare a theme the components do not implement
=====================================================================
Finding 31. A customer wrote in to say the screener's filter controls were
unreadable -- the field and operator dropdowns showed as near-blank boxes while
the list that opened when she clicked one was perfectly legible.

The cause was four lines of Next.js starter boilerplate that had never been
removed from `frontend/app/globals.css`:

    @media (prefers-color-scheme: dark) {
      :root {
        --background: #0a0a0a;
        --foreground: #ededed;
      }
    }

and, further down:

    body { background: var(--background); color: var(--foreground); }

So for any visitor whose operating system is set to dark, `body` inherited
`color: #ededed`. Almost nothing switched with it. The application has no dark
design: nothing consumes `bg-background` or `text-foreground`, and the only
`dark:` Tailwind variants anywhere in the tree were 26 of them in a single
file, `app/news/page.tsx`, on the announcement-type badges -- the same kind of
orphan styling as the CSS block, painting a dark badge on a card that stays
white. They were removed in the same change. Every surface otherwise stayed
painted with its explicit light class: `bg-white` on a card, `#ededed` on the
text inside it.

Why it showed up on form controls first
---------------------------------------
Most text in this app carries its own colour (`text-gray-900`, `text-gray-500`
and so on), which shadows the inherited value. Form controls were written
without one. Measured across the tree at the time of the fix:

    form controls (select / input / textarea):          102
    with no explicit text colour of their own:          101

Those 101 are the ones that inherited #ededed. They are not confined to the
screener; they are on 20-odd pages including the registration and contact
forms:

    17  app/screener/page.tsx
    14  app/portfolio/page.tsx
     8  app/contact/page.tsx
     6  app/news/page.tsx
     5  app/alerts/page.tsx

The fix is to delete the override rather than to paint 101 controls, because
the override is the defect: it declares a palette for a theme that does not
exist. `color-scheme: light` was added alongside it so the browser also paints
its own chrome -- scrollbars, autofill, date pickers, the popup list a <select>
opens -- in the scheme the page is actually built in.

What this test asserts
----------------------
The property, not the four lines, and stated as one implication so that
building a real dark theme later is not blocked by this file:

    if a dark block redefines a colour token that `body` reads,
    then no element may be left inheriting it.

Today the left side is false and the check passes on that. Reintroduce the
override and the right side has to hold instead -- 101 colourless form
controls, so it fails and names them. Colour every control, as a real dark
theme would have to, and it passes again. There is no branch to return early
down, and no judgement call about whether a dark design "exists".

The parse is structural: @media at-rules are located by brace matching and
their declarations read from the block, not by matching the text of the
historical defect. A guard written against the wording of its own explanation
tests the explanation.
"""

import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
CSS = ROOT / "frontend" / "app" / "globals.css"
FRONTEND = ROOT / "frontend"
SKIP_DIRS = {"node_modules", ".next", "out", "dist"}

# Properties whose value, if it resolves to a colour, is visible to a reader.
VISUAL = ("color", "background", "background-color")


# ---------------------------------------------------------------- parsing ---

def _strip_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", " ", css, flags=re.S)


def _blocks(css: str, prelude_re: re.Pattern) -> list[str]:
    """Bodies of every at-rule or rule whose prelude matches, by brace match."""
    out: list[str] = []
    for m in prelude_re.finditer(css):
        i = css.find("{", m.end() - 1)
        if i == -1:
            continue
        depth, j = 0, i
        while j < len(css):
            if css[j] == "{":
                depth += 1
            elif css[j] == "}":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        out.append(css[i + 1:j])
    return out


def _declarations(block: str) -> dict[str, str]:
    """`prop: value` pairs declared directly in a block, nested rules included."""
    decls: dict[str, str] = {}
    for prop, value in re.findall(r"([-\w]+)\s*:\s*([^;{}]+)[;}]?", block):
        decls[prop.strip().lower()] = value.strip()
    return decls


def _dark_media_blocks(css: str) -> list[str]:
    return _blocks(css, re.compile(
        r"@media[^{]*prefers-color-scheme\s*:\s*dark[^{]*", re.I))


def _tokens_body_reads(css: str) -> set[str]:
    """Custom properties `body` resolves for a visual colour."""
    tokens: set[str] = set()
    for body in _blocks(css, re.compile(r"(?:^|[},;])\s*body\s*(?=\{)", re.M)):
        for prop, value in _declarations(body).items():
            if prop in VISUAL:
                tokens.update(re.findall(r"var\(\s*(--[-\w]+)", value))
    return tokens


def _dark_overrides(css: str) -> dict[str, str]:
    """Visual tokens `body` reads that a dark block redefines, with the value."""
    watched = _tokens_body_reads(css)
    found: dict[str, str] = {}
    for block in _dark_media_blocks(css):
        for prop, value in _declarations(block).items():
            if prop in watched:
                found[prop] = value
    return found


def _tsx_files() -> list[pathlib.Path]:
    return [p for p in FRONTEND.rglob("*.tsx")
            if not any(part in SKIP_DIRS for part in p.parts)]


def _dark_variant_count() -> int:
    n = 0
    for p in _tsx_files():
        n += len(re.findall(r"(?<![\w:-])dark:[\w\[\]/.-]+",
                            p.read_text(encoding="utf-8", errors="replace")))
    return n


CONTROL = re.compile(r"<(?:select|input|textarea)\b[^>]*?>", re.S)
HAS_COLOUR = re.compile(
    r"\btext-(?:gray|slate|zinc|neutral|stone|black|white|blue|red|green"
    r"|emerald|amber|indigo|purple|rose|teal|cyan|sky|violet|fuchsia|pink"
    r"|lime|orange|yellow)\b")


def _form_controls() -> list[tuple[str, int, str]]:
    """Every select / input / textarea opening tag in the app."""
    out: list[tuple[str, int, str]] = []
    for p in _tsx_files():
        src = p.read_text(encoding="utf-8", errors="replace")
        rel = p.relative_to(ROOT).as_posix()
        for m in CONTROL.finditer(src):
            out.append((rel, src[:m.start()].count("\n") + 1, m.group(0)))
    return out


def _colourless_controls() -> list[tuple[str, int]]:
    """Form controls that set no text colour, so they inherit body's."""
    return [(f, n) for f, n, tag in _form_controls() if not HAS_COLOUR.search(tag)]


# ------------------------------------------------------------------ tests ---

def test_the_stylesheet_exists_and_body_reads_its_colour_from_tokens():
    """The population this file protects. Without it everything else is vacuous."""
    assert CSS.is_file(), f"{CSS} is missing; this guard has no subject"
    tokens = _tokens_body_reads(_strip_comments(CSS.read_text(encoding="utf-8")))
    assert tokens, (
        "body no longer resolves any custom property for colour or background, "
        "so the token-override check below can no longer fail and this guard "
        "has silently lost its population. Re-aim it at whatever body now reads.")


def test_a_dark_override_implies_nothing_is_left_inheriting_it():
    """The property, as one implication. No branch, no early return."""
    css = _strip_comments(CSS.read_text(encoding="utf-8"))
    overrides = _dark_overrides(css)
    inheriting = _colourless_controls()

    assert (not overrides) or (not inheriting), (
        "globals.css redefines "
        + ", ".join(f"{k}: {v}" for k, v in sorted(overrides.items()))
        + " inside a prefers-color-scheme: dark block. body reads "
          f"{'/'.join(sorted(overrides))} for its colour, and {len(inheriting)} "
          "form controls set no colour of their own, so they inherit it on "
          "their light backgrounds. That is finding 31: near-white text on "
          "white controls for every visitor whose OS is set to dark. Either "
          "drop the override, or give those controls their own colour as a "
          "real dark theme would have to. First five: "
        + ", ".join(f"{f}:{n}" for f, n in inheriting[:5]))


def test_dark_styling_is_all_there_or_none_of_it():
    """Partial dark mode is the defect, in whichever direction it is partial.

    `dark:` utilities fire on exactly the media query the stylesheet block used,
    so the two have to agree. 26 of them lived on the announcement badges in
    app/news/page.tsx and painted a dark badge on a card that stayed white --
    the same orphan styling as the CSS block, reached a different way.
    """
    css = _strip_comments(CSS.read_text(encoding="utf-8"))
    has_palette = bool(_dark_media_blocks(css))
    variants = _dark_variant_count()

    assert has_palette == (variants > 0), (
        f"globals.css {'defines' if has_palette else 'defines no'} dark palette "
        f"while the components carry {variants} `dark:` utilities. One half of a "
        "dark theme is worse than none: the utilities and the palette switch on "
        "the same media query, so whichever side is missing leaves dark styling "
        "on a light surface, or a light surface under dark text. Ship both or "
        "neither.")


def test_the_app_declares_which_scheme_it_is_painted_in():
    """`color-scheme` keeps user-agent-painted widget chrome in step."""
    css = _strip_comments(CSS.read_text(encoding="utf-8"))
    root = _blocks(css, re.compile(r"(?:^|[},;])\s*:root\s*(?=\{)", re.M))
    assert root, ":root is no longer declared in globals.css"
    declared = {_declarations(b).get("color-scheme") for b in root}
    assert "light" in declared, (
        "globals.css no longer declares `color-scheme: light` on :root. Without "
        "it the browser paints its own chrome -- scrollbars, autofill, date "
        "pickers, the list a <select> opens -- in the visitor's OS scheme while "
        "every surface of this app stays light.")


def test_the_check_catches_the_defect_it_was_built_for():
    """The checker, exercised on a fixture rather than on the live file.

    Deliberately independent of what globals.css currently says, so that this
    test keeps testing the checker and does not turn into a second assertion
    about today's stylesheet -- which would make it fire on a legitimate dark
    theme built later.
    """
    base = (":root { --background: #ffffff; --foreground: #171717; }\n"
            "body { background: var(--background); color: var(--foreground); }\n")

    assert _tokens_body_reads(base) == {"--background", "--foreground"}, (
        "the checker cannot even see which tokens body reads in a two-line "
        f"stylesheet: {_tokens_body_reads(base)}")
    assert not _dark_overrides(base), "the clean fixture was reported in breach"

    historical = (
        "@media (prefers-color-scheme: dark) {\n"
        "  :root {\n"
        "    --background: #0a0a0a;\n"
        "    --foreground: #ededed;\n"
        "  }\n"
        "}\n")
    caught = _dark_overrides(base + historical)
    assert caught, (
        "the exact block that caused finding 31 was added to the fixture and "
        "the checker reported nothing. It is not watching what it claims.")
    assert caught.get("--foreground") == "#ededed", (
        f"the checker saw a dark override but read the wrong value: {caught}")

    # It must not fire on a dark block that touches nothing body reads.
    unrelated = "@media (prefers-color-scheme: dark) { :root { --grid: #333; } }\n"
    assert not _dark_overrides(base + unrelated), (
        "the checker fired on a dark block that redefines a token body never "
        "reads; it is matching the at-rule, not the property.")

    # Nor on a light-scheme block, which is not the media query in question.
    light = "@media (prefers-color-scheme: light) { :root { --foreground: #111; } }\n"
    assert not _dark_overrides(base + light), (
        "the checker fired on a prefers-color-scheme: light block")

    # And the comment stripper must not be what is doing the work: the defect
    # commented out is not a defect, but mentioned in prose it is not either.
    assert not _dark_overrides(_strip_comments(base + "/*" + historical + "*/")), (
        "a commented-out dark block was reported as live CSS")


def test_the_control_matcher_has_a_population_and_discriminates():
    """Keeps the implication above from passing because the matcher found nothing.

    It asserts the machinery, not the app's current styling: an app that gave
    every control an explicit colour would be in a *better* state, and must not
    fail here. At the time of finding 31, 101 of 102 controls were colourless.
    """
    controls = _form_controls()
    assert len(controls) >= 50, (
        f"only {len(controls)} form controls were found in frontend/; the tag "
        "matcher has lost its population, so the implication test above can no "
        "longer fail no matter what globals.css says.")
    files = {f for f, _, _ in controls}
    assert len(files) >= 10, (
        f"form controls were found in only {len(files)} files; this app has "
        "them on 20-odd pages, so the file sweep is not reaching them.")

    coloured = '<input className="text-gray-900 border" />'
    plain = '<input className="border rounded-lg px-2" />'
    assert HAS_COLOUR.search(coloured), (
        "the colour matcher does not recognise text-gray-900, so every control "
        "would be reported as colourless")
    assert not HAS_COLOUR.search(plain), (
        "the colour matcher fires on a control that sets no colour, so none "
        "would ever be reported")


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
        except Exception as e:                                     # noqa: BLE001
            failures.append(name)
            print(f"  ERROR {name}  - {type(e).__name__}: {e}")
    print(f"\n{len(tests) - len(failures)}/{len(tests)} passed")
    sys.exit(1 if failures else 0)
