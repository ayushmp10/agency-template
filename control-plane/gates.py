"""Quality and approval gates for the control plane.

Three gates sit between a lead and an email:
  1. material   - before any design work: enough real photos, hours and menu items to build
                  a page with no gaps. Thin leads are skipped and remembered, not built.
  2. finish     - after the build: no visible placeholder text, no open sloplint FAILs, and a
                  fresh finish review that says "ship". A page that misses any of these is
                  held on a review branch for you instead of going live.
  3. approval   - a page that passes goes live, but its email waits in Notion as
                  "Review concept" until you set Outreach Status to Queued yourself.

Thresholds are env vars so you can tune them without code changes.
"""

import json
import os
import re
from pathlib import Path

MIN_PHOTOS = int(os.environ.get("AGENCY_MIN_PHOTOS", "3"))
MIN_ITEMS = int(os.environ.get("AGENCY_MIN_MENU_ITEMS", "3"))
REQUIRE_HOURS = os.environ.get("AGENCY_REQUIRE_HOURS", "1") != "0"

# Outreach Status a freshly built lead gets when its contact email is known. Apps Script
# only sends "Queued", so nothing goes out until you change it.
APPROVAL_STATUS = os.environ.get("AGENCY_APPROVAL_STATUS", "Review concept")
# Notion Status for a page held back by the finish gate.
HELD_STATUS = "Held for review"


class LeadSkipped(Exception):
    """The lead is not worth building (thin material). Not an error."""


# ---------------------------------------------------------------- 1. material
def material_problems(photo_count: int, hours: list[str], catalog: dict) -> list[str]:
    """What is missing for a page with no gaps. Empty list means the lead can be built."""
    problems = []
    if photo_count < MIN_PHOTOS:
        problems.append(f"only {photo_count} real photo(s), need {MIN_PHOTOS}")
    if REQUIRE_HOURS and not [h for h in hours if h and h.strip()]:
        problems.append("no opening hours")
    items = sum(len(c.get("items", [])) for c in catalog.get("categories", []))
    if items < MIN_ITEMS:
        problems.append(f"only {items} menu item(s), need {MIN_ITEMS}")
    return problems


def _skip_file(work_dir: Path) -> Path:
    return work_dir / "skipped.json"


def load_skipped(work_dir: Path) -> dict:
    f = _skip_file(work_dir)
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def remember_skip(work_dir: Path, name: str, reasons: list[str]) -> None:
    """So the next campaign doesn't spend Claude usage judging the same thin lead again.
    Delete .work/skipped.json (or one entry in it) to reconsider."""
    data = load_skipped(work_dir)
    data[name] = reasons
    work_dir.mkdir(parents=True, exist_ok=True)
    _skip_file(work_dir).write_text(json.dumps(data, indent=2), encoding="utf-8")


# ------------------------------------------------------------ 2. placeholders
# Phrases that only appear when the page admits a fact is missing. Matched in the visible
# text of page.tsx (JSX text and string literals), case-insensitive.
_PLACEHOLDER_PATTERNS = [
    r"\bto be (?:added|confirmed|announced|updated)\b",
    r"\bcoming soon\b",
    r"\bTBD\b",
    r"\bTBA\b",
    r"\blorem ipsum\b",
    r"\bplaceholder\b",
    r"\b(?:add|insert) (?:your|the|a) [a-z ]{2,30}here\b",
    r"\{\{\s*[A-Za-z_ ]+\s*\}\}",
    r"\[(?:insert|add|your|todo|tbd)[^\]]{0,40}\]",
    r"\bTODO\b",
    r"\bFIXME\b",
    r"\bxxx-xxxx\b",
    r"\b555-\d{4}\b",
]
_PLACEHOLDER_RE = re.compile("|".join(_PLACEHOLDER_PATTERNS), re.IGNORECASE)


def _visible_text(tsx: str) -> str:
    """Drop comments and CSS-in-attribute noise so code identifiers like `placeholder=` on
    inputs and `// TODO` comments in code don't count, but text a visitor reads does."""
    tsx = re.sub(r"/\*.*?\*/", " ", tsx, flags=re.S)          # block comments
    tsx = re.sub(r"(?m)//.*$", " ", tsx)                     # line comments
    tsx = re.sub(r"\{/\*.*?\*/\}", " ", tsx, flags=re.S)     # JSX comments
    tsx = re.sub(r"\bplaceholder\s*=\s*(\"[^\"]*\"|'[^']*'|\{[^}]*\})", " ", tsx)  # input hint attributes
    tsx = re.sub(r"\bclassName\s*=\s*(\"[^\"]*\"|'[^']*'|\{[^}]*\})", " ", tsx)
    return tsx


def find_placeholders(tsx: str) -> list[str]:
    """Distinct placeholder snippets a visitor would see, with a little context."""
    text = _visible_text(tsx)
    found = []
    for m in _PLACEHOLDER_RE.finditer(text):
        start, end = max(0, m.start() - 40), min(len(text), m.end() + 40)
        snippet = re.sub(r"\s+", " ", text[start:end]).strip()
        if snippet not in found:
            found.append(snippet)
    return found[:12]


# ------------------------------------------------------------- 2. the verdict
def finish_gate(*, review_ran: bool, review_verdict: str | None, lint_fails: int, placeholders: list[str]) -> list[str]:
    """Reasons to hold the page. Empty list means it may go live."""
    reasons = []
    if not review_ran:
        reasons.append("no visual review ran (no render screenshots), so nobody has looked at it")
    elif review_verdict != "ship":
        reasons.append(f"the final design review said '{review_verdict}', not 'ship'")
    if lint_fails:
        reasons.append(f"{lint_fails} sloplint FAIL(s) still open")
    if placeholders:
        reasons.append(f"visible placeholder text: {'; '.join(placeholders[:3])}")
    return reasons


# ------------------------------------------------------------ held lead record
def held_file(work: Path) -> Path:
    return work / "held.json"


def save_held(work: Path, meta: dict) -> None:
    held_file(work).write_text(json.dumps(meta, indent=2), encoding="utf-8")


def load_held(work: Path) -> dict | None:
    try:
        return json.loads(held_file(work).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
