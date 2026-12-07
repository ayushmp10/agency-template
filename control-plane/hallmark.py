"""Hallmark (MIT, ~/.claude/skills/hallmark) driven from the pipeline.

Hallmark is written for an interactive coding agent: it deals a theme, draws a
page shape, scaffolds tokens, builds, then sweeps with its own linter and a
fresh-context review. Running that whole loop as one autonomous agent would
re-read ~140KB of references on every tool call, which a Pro plan can't
afford per lead. So this module runs Hallmark's own scripts directly (no model
usage) and gives each Claude call only the Hallmark files its step needs:

  deal + draw      theme.mjs (script)        3 themes fitted to the business, a shape for each
  direction        Sonnet + Shape/Direction  picks the theme from the pictures, plans the page
  scaffold         theme.mjs (script)        tokens.css + base.css beside page.tsx
  build            Sonnet + Build/layout/imagery/craft/genre/theme/gates/patterns
  sweep            sloplint.mjs (script)     static + render tiers, device screenshots
  finish review    Sonnet + review-finish.md the skill's fresh-context reviewer
  log              theme.mjs (script)        rotation log, so consecutive sites don't converge

What is not run, and why: Step 1 "ask once" (headless; Hallmark itself says not
to ask when no one can answer), the hero-first review (saves a full build
pass), library stand-in photos (a demo for a real business uses its real
photos only), and the Together AI comp step (paid).
"""

import asyncio
import json
import os
import re
import shutil
from pathlib import Path

HALLMARK_DIR = Path(os.environ.get("HALLMARK_DIR", Path.home() / ".claude" / "skills" / "hallmark"))
SCRIPTS = HALLMARK_DIR / "scripts"
REFS = HALLMARK_DIR / "references"
CONTROL_DIR = Path(__file__).parent
LOG_FILE = CONTROL_DIR / ".hallmark" / "log.json"
NODE_BIN_DIR = os.environ.get("NODE_BIN_DIR", "/Users/ayushparambath/.nvm/versions/node/v24.13.0/bin")
NEXT_FONT_DATA = (
    CONTROL_DIR.resolve().parent / "node_modules/next/dist/compiled/@next/font/dist/google/font-data.json"
)
FONTSHARE = {
    "Boska", "Cabinet Grotesk", "Chillax", "Gambarino", "General Sans", "Ranade", "Sentient", "Switzer",
    "Satoshi", "Clash Display", "Clash Grotesk", "Supreme", "Erode", "Zodiak", "Tanker", "Bespoke Serif",
}


def version() -> str:
    m = re.search(r"(?m)^version:\s*(\S+)", (HALLMARK_DIR / "SKILL.md").read_text(encoding="utf-8"))
    return m.group(1) if m else "unknown"


def available() -> bool:
    return (SCRIPTS / "theme.mjs").exists() and (SCRIPTS / "sloplint.mjs").exists()


# ---------------------------------------------------------------- text helpers
def _read(rel: str) -> str:
    return (HALLMARK_DIR / rel).read_text(encoding="utf-8")


def _section(text: str, heading: str, level: int) -> str:
    """Return one markdown section (heading line through the next heading of the same or higher level)."""
    marks = "#" * level
    lines, out, on = text.splitlines(), [], False
    for line in lines:
        m = re.match(r"^(#{1,6}) ", line)
        if on and m and len(m.group(1)) <= level:
            break
        if line.startswith(f"{marks} {heading}"):
            on = True
        if on:
            out.append(line)
    if not out:
        raise RuntimeError(f"Hallmark file is missing section '{heading}'; check the skill version")
    return "\n".join(out).strip()


def _gates(upto_section: int = 4) -> str:
    text = _read("references/gates.md")
    cut = text.find(f"\n## {upto_section + 1}.")
    return text[: cut if cut > 0 else len(text)]


def _anatomy(job: str) -> str:
    text = _read("references/anatomy.md")
    intro = text.split("\n## ", 1)[0]
    return "\n\n".join([intro, _section(text, job, 2), _section(text, "How pages end", 2)])


def _macrostructure(shape: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", shape.lower()).strip("-")
    for f in sorted((REFS / "macrostructures").glob("*.md")):
        if f.stem.split("-", 1)[-1] == slug:
            return f.read_text(encoding="utf-8")
    return ""


# ------------------------------------------------------------- genre and job
def genre_for(primary_type: str) -> str:
    """Hallmark's silent genre rule, applied to a Google Places category."""
    t = primary_type.lower()
    if any(k in t for k in ["night club", "nightclub", "music", "bar", "lounge", "cocktail", "hookah", "cinema", "recording"]):
        return "atmospheric"
    if any(k in t for k in ["toy", "children", "kids", "candy", "ice cream", "arcade", "game", "party", "amusement", "pet"]):
        return "playful"
    if any(k in t for k in ["software", "it service", "computer", "technology", "saas"]):
        return "modern-minimal"
    return "editorial"


def job_for(primary_type: str, has_reservations: bool) -> str:
    """The visitor's job (anatomy.md) for a local business."""
    t = primary_type.lower()
    if has_reservations or any(k in t for k in ["salon", "spa", "barber", "clinic", "dentist", "studio", "fitness", "yoga", "gym", "massage", "tattoo", "nail"]):
        return "book"
    if any(k in t for k in ["contractor", "plumber", "electrician", "roofing", "landscap", "cleaning", "lawyer", "accountant", "agency", "repair", "mover", "painter", "architect"]):
        return "hire"
    if any(k in t for k in ["store", "shop", "boutique", "florist", "market", "grocery"]) and not any(
        k in t for k in ["coffee", "cafe", "bakery", "restaurant"]
    ):
        return "buy"
    return "visit"


# -------------------------------------------------------------- scripts
def _env() -> dict:
    return {
        **os.environ,
        "PATH": f"{NODE_BIN_DIR}:{os.environ.get('PATH', '')}",
        "HALLMARK_PUPPETEER": str(CONTROL_DIR / "tools"),
        "CHROME_PATH": os.environ.get("CHROME_BIN", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
    }


async def _node(args: list[str], cwd: Path | None = None, timeout: int = 120) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        "node", *args, cwd=str(cwd or CONTROL_DIR), env=_env(),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise RuntimeError(f"Hallmark script timed out: {args[0]}")
    return proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


async def deal(genre: str, prompt: str) -> dict:
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    rc, out, err = await _node([str(SCRIPTS / "theme.mjs"), "deal", "--genre", genre, "--prompt", prompt, "--log", str(LOG_FILE), "--json"])
    if rc != 0:
        raise RuntimeError(f"theme deal failed: {err[-300:]}")
    return json.loads(out)


async def draw(job: str, theme: str, material: str = "photo") -> str:
    rc, out, err = await _node([str(SCRIPTS / "theme.mjs"), "draw", "--material", material, "--job", job, "--theme", theme, "--log", str(LOG_FILE)])
    if rc != 0:
        raise RuntimeError(f"theme draw failed: {err[-300:]}")
    return out.strip()


async def scaffold(theme: str, dealt: str, out_dir: Path) -> str:
    rc, out, err = await _node([str(SCRIPTS / "theme.mjs"), "scaffold", theme, "--dealt", dealt, "--dir", str(out_dir), "--force"])
    if rc != 0:
        raise RuntimeError(f"theme scaffold failed: {err[-300:]}")
    return out.strip()


async def log_build(entry: dict) -> None:
    await _node([str(SCRIPTS / "theme.mjs"), "log", "--entry", json.dumps(entry), "--log", str(LOG_FILE)])


async def sloplint(target: Path, genre: str, url: str, work: Path, stage: str = "page") -> dict:
    """Hallmark's linter: static gates on the source plus the render tier on the live route.

    Returns the parsed JSON report; screenshots land in work/.hallmark/shots.
    """
    shots = work / ".hallmark" / "shots"
    shutil.rmtree(shots, ignore_errors=True)
    rc, out, err = await _node(
        [str(SCRIPTS / "sloplint.mjs"), str(target), "--genre", genre, "--render", "--url", url, "--json", "--stage", stage],
        cwd=work, timeout=420,
    )
    try:
        report = json.loads(out)
    except json.JSONDecodeError:
        raise RuntimeError(f"sloplint gave no report: {err[-300:]}")
    report["screenshots"] = sorted(str(p) for p in shots.glob("*.png"))
    report["render_note"] = err.strip().splitlines()[-1] if err.strip() else ""
    return report


def open_findings(report: dict) -> list[dict]:
    return [f for f in report.get("findings", []) if f.get("grade") in ("FAIL", "REFLEX")]


def format_findings(findings: list[dict]) -> str:
    return "\n".join(
        f"- [{f['grade']} gate {f['gate']}] {Path(str(f.get('file', ''))).name}:{f.get('line', '')} {f.get('evidence', '')} -> {f.get('fix', '')}"
        for f in findings
    )


# ----------------------------------------------------------------- fonts
def font_links(tokens_css: str) -> str:
    """JSX <link> tags that load the theme's faces under the exact family names tokens.css uses.

    next/font would rename the families, which breaks Hallmark's token block, so
    the page loads them as stylesheets (React 19 hoists these into <head>).
    """
    families = []
    for var in ("--font-display", "--font-body", "--font-outlier", "--font-label", "--font-mono"):
        m = re.search(rf'{var}:\s*"([^"]+)"', tokens_css)
        if m and m.group(1) not in families:
            families.append(m.group(1))
    try:
        data = json.loads(NEXT_FONT_DATA.read_text(encoding="utf-8"))
    except Exception:
        data = {}
    google, fontshare = [], []
    for fam in families:
        info = data.get(fam)
        if fam in FONTSHARE or not info:
            fontshare.append(fam)
            continue
        axes = {a["tag"]: a for a in info.get("axes", [])}
        if "wght" in axes:
            spec = f"wght@{axes['wght']['min']}..{axes['wght']['max']}"
        else:
            ws = [w for w in info.get("weights", []) if w.isdigit() and 300 <= int(w) <= 900] or ["400"]
            spec = "wght@" + ";".join(ws)
        google.append(f"family={fam.replace(' ', '+')}:{spec}")
    tags = []
    if google:
        tags.append('<link rel="preconnect" href="https://fonts.gstatic.com" crossOrigin="" />')
        tags.append(f'<link rel="stylesheet" precedence="default" href="https://fonts.googleapis.com/css2?{"&".join(google)}&display=swap" />')
    if fontshare:
        q = "&".join(f"f[]={f.lower().replace(' ', '-')}@300,400,500,600,700" for f in fontshare)
        tags.append(f'<link rel="stylesheet" precedence="default" href="https://api.fontshare.com/v2/css?{q}&display=swap" />')
    return "\n".join(tags)


# --------------------------------------------------------------- prompts
FRAMEWORK_NOTES = """# This project (Next.js App Router, unattended pipeline)
- You write two files in the current folder: ./page.tsx and ./page.css. tokens.css and base.css are already there (Hallmark's scaffold). Do not edit them.
- ./page.css: its first lines are the filled Hallmark stamp and critique line, then `@import url("./tokens.css");` and `@import url("./base.css");`, then the page's styles. All styling lives here as plain CSS on semantic class names. No Tailwind utility classes in page.tsx (sloplint reads them), no inline style colours.
- ./page.tsx: line 1 is "use client"; then `import "./page.css";`, React hooks from "react", icons only from "lucide-react" if needed (sparingly). Everything else in this one file. Default export `ClientSitePage`. Do not export `metadata` (client component).
- Fonts: paste the FONT LINKS given in the brief at the top of the returned JSX; they load the faces under the names tokens.css uses.
- Photos: plain <img> with width, height and alt, using only the URLs given. The hero image gets fetchPriority="high"; the rest loading="lazy". Never use Hallmark's photo library or any other image source: this page is for a real business and shows only its real photos. If a section needs a picture you do not have, leave the picture out.
- No library photo credits are needed (no library photos). Credit Google Maps photographers in the footer's small style when you use their photos, using the captions given.
- Escape apostrophes and quotes in JSX text (&apos; &ldquo; &rdquo;).
- Write each file with the Write tool in one go, then reply with only the filled Picks block (markdown). Do not repeat the code.
"""


def direction_system(job: str, genre: str) -> str:
    skill = _read("SKILL.md")
    return f"""You are the designer on a Hallmark build (Hallmark v{version()}, a design skill for pages that look made, not generated). This run is unattended: no one can answer questions, so you never ask; you decide, and every decision is stated.
Your output is the plan another designer builds from, plus the outreach copy that sends the page to the business owner.

{_section(skill, "The Floor", 2)}

{_section(skill, "2. Shape", 3)}

{_section(skill, "3. Direction", 3)}

# Adaptations for this pipeline
- The pipeline already ran `theme.mjs deal` (three themes fitted to the business) and `theme.mjs draw` once per dealt theme. You pick the theme by looking at its picture and at the business's real photos: which material can carry this place. Take that theme's draw unless the material refuses a pick; name any swap.
- Material: the business's real photos, its Google reviews (real quotes with names), its catalog as extracted, hours, address, phone and links. Nothing else exists. Library photos are not used. Never invent a number, a quote, a price or a logo.
- The job is `{job}` and the genre is `{genre}`.

# The job's anatomy
{_anatomy(job)}

# Genre
{_read(f"references/genres/{genre}.md")}

# Outreach (internal, for the CRM)
friction_points: specific problems with the business's current site or listing, from the screenshot and the facts.
email_problem: the single problem a customer would notice first, as one plain sentence that completes "I came across your business and noticed ...". Start lower-case, no jargon, under 25 words, true to what you saw (e.g. "your menu only opens as a PDF that is hard to read on a phone.").
email_outreach: from Apex Digital, 4 to 6 sentences, praises one concrete detail from the reviews, names the main problem, links the concept page as {{{{PREVIEW_URL}}}}. Plain words, no filler.
ig_dm: two sentences, casual, same link placeholder.
"""


def build_system(theme_slug: str, genre: str, job: str, shape: str) -> str:
    skill = _read("SKILL.md")
    macro = _macrostructure(shape)
    return f"""You are building a page under Hallmark v{version()}: a design skill for pages that look made, not generated. You are a capable designer; the Floor is a hard floor under your taste. The plan (theme, shape, draw, signature, sections, copy) is already decided and comes in the brief: build it.

{_section(skill, "The Floor", 2)}
(Floor 16: the pipeline runs sloplint with the render tier after you finish and sends you its findings; you do not run it.)

{_section(skill, "6. Build", 3)}
(The scaffold has run already; tokens.css and base.css are in the folder. Hero-first staging is skipped in this pipeline: build the whole page in one pass, hero first in your own order of work. The log is written by the pipeline.)

{FRAMEWORK_NOTES}

# layout.md
{_read("references/layout.md")}

# anatomy.md (this job)
{_anatomy(job)}

# imagery.md
{_read("references/imagery.md")}

# craft.md
{_read("references/craft.md")}

# genre: {genre}
{_read(f"references/genres/{genre}.md")}

# theme: {theme_slug}
{_read(f"references/themes/{theme_slug}.md")}

{"# macrostructure: " + shape + chr(10) + macro if macro else ""}

# patterns.md
{_read("references/patterns.md")}

# gates.md § 1 to § 4
{_gates(4)}
"""


def fix_system() -> str:
    skill = _read("SKILL.md")
    return f"""You make targeted fixes to a Hallmark page in this folder: ./page.tsx and ./page.css (tokens.css and base.css are the scaffold; do not edit them).
Use the Edit tool for each change; never rewrite a whole file. Keep the theme, the stamp block at the top of page.css, the plan and all real content. Never add invented facts. A REFLEX finding is fixed, or waived in the stamp block with a real reason (gates.md § 2), never ignored.
When done, reply with one line per finding: resolved, waived (reason) or unresolved (reason).

{_section(skill, "The Floor", 2)}

{FRAMEWORK_NOTES}

{_gates(4)}
"""


def review_system() -> str:
    return f"""{_read("references/review-finish.md")}

# How to answer here
You are running unattended. Read the files named in the prompt (screenshots first) before you judge. Return the structured result: the first word as `verdict`, then the findings (at most eight, ranked), the answer about the stamp's idea or theme as `idea_gap`, and the closing line as `protect`.

# gates.md § 4
{_gates(4).split(chr(10) + "## 4.", 1)[-1]}
"""
