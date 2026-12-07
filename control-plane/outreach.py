"""Outreach, laptop side.

The laptop only prepares and thinks; Google sends. Notion is the hand-off:

  laptop (this file)                         Google Apps Script (apps_script/Code.gs)
  ------------------                         ----------------------------------------
  find the contact email                     picks a send time for Queued leads
  write the first email + nudge from          sends from your Gmail at that time
    outreach_templates.md                     sends the nudge 5 business days later
  set Outreach Status = Review concept       catches replies, bounces, opt-outs, out-of-office
  (you check it and set Queued yourself)
                                              pushes "X replied" to your phone (Notion @mention)
  reads replies (Status = Replied):          turns a Reply Draft into a Gmail draft in the
    Haiku sorts them, Sonnet drafts             thread and pushes "draft ready"
    an answer (Status = Draft ready)          you press send in Gmail

So with the laptop closed, emails still go out and replies still reach your
phone; only the suggested answers wait until the laptop is next on.
"""

import asyncio
import json
import os
import re
import urllib.parse
from pathlib import Path

import httpx
from bs4 import BeautifulSoup

import crm
import gates
import usage
from llm import UsageLimitReached, call_claude
from schemas import ProblemLine, ReplyTriage

TEMPLATES = Path(__file__).parent / "outreach_templates.md"
SUPPRESSED = Path(__file__).parent / ".work" / "suppressed.txt"
TRIAGE_EVERY_S = int(os.environ.get("OUTREACH_TRIAGE_EVERY_S", "600"))

HOME_TOWNS = {"weehawken", "hoboken", "union city", "west new york", "jersey city", "north bergen", "edgewater"}
HUDSON_TOWNS = HOME_TOWNS | {"bayonne", "east newark", "guttenberg", "harrison", "kearny", "secaucus"}
FOOD_WORDS = ("restaurant", "cafe", "café", "coffee", "bakery", "bar", "pizza", "deli", "diner", "food",
              "bistro", "grill", "kitchen", "tea", "dessert", "ice cream", "brewery", "pub", "taqueria", "sushi")
PROPER = {"indian", "italian", "mexican", "chinese", "japanese", "thai", "korean", "vietnamese", "french", "greek",
          "spanish", "mediterranean", "middle eastern", "american", "cuban", "peruvian", "colombian", "turkish",
          "lebanese", "ethiopian", "caribbean", "filipino", "portuguese", "brazilian", "pakistani", "ecuadorian",
          "dominican", "salvadoran", "venezuelan", "argentinian", "egyptian", "moroccan", "polish", "irish", "german"}
JUNK_EMAIL = re.compile(
    r"(sentry|wixpress|example\.|domain\.com|yourdomain|email\.com|godaddy|squarespace|cloudflare|"
    r"noreply|no-reply|donotreply|privacy@|abuse@|webmaster@|postmaster@|\.png|\.jpg|\.gif|\.webp|@2x)", re.I)
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


# ---------------------------------------------------------------- helpers
def town_of(address: str) -> str:
    """'79 Hudson St, Hoboken, NJ 07030, USA' -> 'Hoboken'."""
    parts = [p.strip() for p in address.split(",") if p.strip()]
    if len(parts) >= 3 and re.match(r"^[A-Z]{2}\b", parts[-2]):
        return parts[-3]
    if len(parts) >= 2:
        return parts[-2] if not re.match(r"^[A-Z]{2}\b", parts[-2]) else parts[0]
    return ""


def area_line(town: str) -> str:
    t = town.lower().strip()
    if t in HOME_TOWNS:
        return "a web designer based in Weehawken"
    if t in HUDSON_TOWNS:
        return "a web designer in Hudson County"
    return "a web designer in North Jersey"


def category_words(primary_type: str) -> str:
    words = primary_type.strip().lower()
    for p in sorted(PROPER, key=len, reverse=True):
        words = re.sub(rf"\b{p}\b", p.title(), words)
    return words


def looking_at(primary_type: str, town: str) -> str:
    is_food = any(w in primary_type.lower() for w in FOOD_WORDS)
    where = f" in {town}" if town else ""
    return f"local {category_words(primary_type)} spots{where}" if is_food else f"local businesses{where}"


def send_window(primary_type: str) -> str:
    return "Afternoon" if any(w in primary_type.lower() for w in FOOD_WORDS) else "Morning"


def _templates() -> dict:
    text = TEMPLATES.read_text(encoding="utf-8")
    out = {}
    for block in re.split(r"(?m)^## ", text)[1:]:
        head, _, body = block.partition("\n")
        lines = [ln for ln in body.splitlines() if not ln.startswith(">")]
        out[head.strip().lower()] = "\n".join(lines).strip()
    return out


def compose(business: str, primary_type: str, address: str, problem: str, preview_url: str) -> dict:
    first = os.environ.get("OUTREACH_FIRST_NAME", "").strip()
    mail_addr = os.environ.get("OUTREACH_MAILING_ADDRESS", "").strip()
    if not first or not mail_addr:
        raise RuntimeError("Set OUTREACH_FIRST_NAME and OUTREACH_MAILING_ADDRESS in control-plane/.env")
    town = town_of(address)
    problem = problem.strip()
    if problem and problem[0].isupper() and not problem.split()[0].isupper():
        problem = problem[0].lower() + problem[1:]
    if problem and problem[-1] not in ".!?":
        problem += "."
    values = {
        "first_name": first, "area_line": area_line(town), "business": business,
        "looking_at": looking_at(primary_type, town), "problem": problem, "preview_url": preview_url,
        "footer": f"{mail_addr}. Not interested? Reply \"no thanks\" and I won't email again.",
    }
    t = _templates()
    fill = lambda s: s.format(**values)  # noqa: E731
    return {"subject": fill(t["subject"]), "body": fill(t["first email"]), "nudge": fill(t["nudge"])}


# --------------------------------------------------------- contact discovery
async def find_contact(http: httpx.AsyncClient, website: str | None) -> tuple[str | None, str]:
    """Best public contact email on the business's own site, and where it was found."""
    if not website:
        return None, "no website"
    headers = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/120 Safari/537.36"}
    found: dict[str, str] = {}

    def harvest(html: str, url: str):
        soup = BeautifulSoup(html, "html.parser")
        for a in soup.find_all("a", href=True):
            if a["href"].lower().startswith("mailto:"):
                e = urllib.parse.unquote(a["href"][7:].split("?")[0]).strip()
                if EMAIL_RE.fullmatch(e):
                    found.setdefault(e.lower(), url)
        for e in EMAIL_RE.findall(soup.get_text(" ")):
            found.setdefault(e.lower(), url)
        return soup

    try:
        r = await http.get(website, headers=headers, follow_redirects=True, timeout=10.0)
    except Exception:
        return None, "site unreachable"
    if r.status_code != 200:
        return None, f"site returned {r.status_code}"
    base = str(r.url)
    soup = harvest(r.text, base)
    domain = urllib.parse.urlparse(base).netloc.replace("www.", "")
    links = []
    for a in soup.find_all("a", href=True):
        full = urllib.parse.urljoin(base, a["href"])
        p = urllib.parse.urlparse(full)
        if p.netloc.replace("www.", "") == domain and any(k in p.path.lower() for k in ("contact", "about", "cater", "location", "visit", "reserv", "info")):
            if full not in links:
                links.append(full)
    for url in links[:4]:
        try:
            sub = await http.get(url, headers=headers, follow_redirects=True, timeout=8.0)
            if sub.status_code == 200:
                harvest(sub.text, url)
        except Exception:
            pass

    candidates = [e for e in found if not JUNK_EMAIL.search(e)]
    if not candidates:
        return None, "no email on the site"

    def rank(e: str) -> tuple:
        local, _, dom = e.partition("@")
        return (dom.replace("www.", "") != domain, local not in ("info", "contact", "hello", "hi", "orders", "catering", "office"), len(e))

    best = sorted(candidates, key=rank)[0]
    return best, found[best]


def suppressed(email: str) -> bool:
    try:
        return email.lower() in {ln.strip().lower() for ln in SUPPRESSED.read_text().splitlines()}
    except FileNotFoundError:
        return False


def suppress(email: str) -> None:
    if email and not suppressed(email):
        SUPPRESSED.parent.mkdir(parents=True, exist_ok=True)
        with SUPPRESSED.open("a") as f:
            f.write(email.lower() + "\n")


async def _closed_elsewhere(email: str) -> bool:
    pages = await crm.query({"and": [
        {"property": "Contact Email", "email": {"equals": email}},
        {"or": [{"property": "Outreach Status", "select": {"equals": s}} for s in ("Not interested", "Bounced")]},
    ]}, page_size=1)
    return bool(pages)


# ------------------------------------------------------------------ queueing
async def queue_lead(page_id: str, business: str, website: str | None, primary_type: str,
                     address: str, problem: str, preview_url: str) -> str:
    """Prepare the first email for a published demo. It waits for your approval in Notion
    (APPROVAL_STATUS) unless that is set to "Queued". Returns the new status."""
    async with httpx.AsyncClient() as http:
        email, source = await find_contact(http, website)
    if email and (suppressed(email) or await _closed_elsewhere(email)):
        await crm.update(page_id, {"Outreach Status": {"select": {"name": "Not interested"}}, "Contact Email": {"email": email}})
        return "Not interested"
    # The email is always written, so adding an address later is the only step left.
    msg = compose(business, primary_type, address, problem, preview_url)
    # With an address the email waits for your OK (APPROVAL_STATUS); Apps Script only sends "Queued".
    status = gates.APPROVAL_STATUS if email else "Needs contact"
    await crm.update(page_id, {
        **({"Contact Email": {"email": email}} if email else {}),
        "Outreach Status": {"select": {"name": status}},
        "Send Window": {"select": {"name": send_window(primary_type)}},
        "Email Subject": crm.rich(msg["subject"]),
        "Email Body": crm.rich(msg["body"]),
        "Nudge Body": crm.rich(msg["nudge"]),
    })
    if not email:
        await crm.notify(page_id, f"{business}: no contact email found ({source}). The email is written; add an address in Contact Email and set Outreach Status to Queued, or reach out another way.")
        return "Needs contact"
    usage.record("outreach_queued", lead=business, email_source=source)
    if status != "Queued":
        await crm.notify(page_id, f"{business}: the concept page and first email are ready for your review. "
                                  f"If both look right, set Outreach Status to Queued and it will be scheduled.")
    return status


async def problem_line_from_page(page_id: str, business: str) -> str:
    """For demos built before the design step wrote email_problem: one Haiku call from the page's problem list."""
    blocks = await crm.notion.blocks.children.list(block_id=page_id, page_size=100)
    text = []
    for b in blocks["results"]:
        t = b["type"]
        text.append("".join(x["plain_text"] for x in b.get(t, {}).get("rich_text", [])))
    res, _ = await call_claude(
        "triage",
        "You write one plain sentence for a cold email to a local business owner. Be specific and true to the notes; no jargon, no flattery.",
        f"Business: {business}\nNotes about their current website:\n" + "\n".join(t for t in text if t)[:6000],
        lambda s, m: None, output_format=ProblemLine,
    )
    return res.email_problem


async def backfill(log=lambda s, m: None) -> list[str]:
    """Queue every published demo that has no Outreach Status yet."""
    # Notion filters nest at most two levels, so the "needs contact but never written" case is filtered here.
    pages = [p for p in await crm.query({"property": "Status", "select": {"equals": "Demo Ready"}}, page_size=100)
             if not crm.prop_text(p, "Outreach Status")
             or (crm.prop_text(p, "Outreach Status") == "Needs contact" and not crm.prop_text(p, "Email Body"))]
    out = []
    for p in pages:
        name = crm.prop_text(p, "Business Name")
        usage.context.set({"job": "outreach", "lead": name})
        details = await _place_details(name)
        problem = await problem_line_from_page(p["id"], name)
        status = await queue_lead(p["id"], name, crm.prop_text(p, "Current Site") or None, details["type"],
                                  details["address"], problem, crm.prop_text(p, "Preview URL"))
        log("OUTREACH", f"{name}: {status}")
        out.append(f"{name}: {status}")
    return out


async def _place_details(name: str) -> dict:
    """Category and address for an older lead, from one Google Places text search."""
    async with httpx.AsyncClient() as http:
        usage.record("google_places_search")
        r = await http.post(
            "https://places.googleapis.com/v1/places:searchText",
            headers={"X-Goog-Api-Key": os.environ["GOOGLE_MAPS_API_KEY"],
                     "X-Goog-FieldMask": "places.formattedAddress,places.primaryTypeDisplayName"},
            json={"textQuery": name + " NJ", "maxResultCount": 1},
        )
    p = (r.json().get("places") or [{}])[0]
    return {"address": p.get("formattedAddress", ""), "type": p.get("primaryTypeDisplayName", {}).get("text", "local business")}


# ------------------------------------------------------------------ replies
TRIAGE_SYSTEM = (
    "You sort replies to a cold email that offered a local business owner a free concept website. "
    "interested: wants to talk, see more, or know next steps. question: asks something specific (price, timing, who you are). "
    "not_interested: declines, asks to stop, or is hostile. other: anything else (wrong person, unclear, automated)."
)
REPLY_SYSTEM = (
    "You draft a short reply for {first}, a freelance web designer in New Jersey, to a business owner who answered a cold email "
    "about a free concept website. Plain text, warm and brief (under 120 words), sign with '{first}'. Answer only what you know from "
    "the thread. Never state a price, date, guarantee or commitment: where one is needed, leave a bracketed placeholder such as "
    "[your price] or [a time that works for you] for {first} to fill in. No marketing language."
)


async def triage_pending(log=lambda s, m: None) -> int:
    pages = await crm.query({"property": "Outreach Status", "select": {"equals": "Replied"}}, page_size=10)
    for p in pages:
        name = crm.prop_text(p, "Business Name")
        reply = crm.prop_text(p, "Last Reply")
        if not reply:
            continue
        usage.context.set({"job": "outreach", "lead": name})
        tri, _ = await call_claude("triage", TRIAGE_SYSTEM, f"Business: {name}\nTheir reply:\n{reply[:4000]}", log, output_format=ReplyTriage)
        if tri.label == "not_interested":
            suppress(crm.prop_text(p, "Contact Email"))
            await crm.update(p["id"], {"Outreach Status": {"select": {"name": "Not interested"}}, "Reply Class": {"select": {"name": "Not interested"}}})
            log("OUTREACH", f"{name}: not interested; closed")
            continue
        if tri.label == "other":
            await crm.update(p["id"], {"Outreach Status": {"select": {"name": "Needs you"}}, "Reply Class": {"select": {"name": "Other"}}})
            await crm.notify(p["id"], f"{name} replied and it needs your eyes: {tri.summary}")
            continue
        first = os.environ.get("OUTREACH_FIRST_NAME", "").strip() or "me"
        draft, _ = await call_claude(
            "reply", REPLY_SYSTEM.format(first=first),
            f"Business: {name}\nConcept page: {crm.prop_text(p, 'Preview URL')}\n\nOur first email:\n{crm.prop_text(p, 'Email Body')}\n\n"
            f"Their reply ({tri.summary}):\n{reply[:4000]}\n\nWrite only the reply text.",
            log,
        )
        await crm.update(p["id"], {
            "Outreach Status": {"select": {"name": "Draft ready"}},
            "Reply Class": {"select": {"name": "Interested" if tri.label == "interested" else "Question"}},
            "Reply Draft": crm.rich(draft.strip()),
        })
        log("OUTREACH", f"{name}: {tri.label} ({tri.summary}); reply drafted")
    return len(pages)


async def triage_loop(log) -> None:
    """Runs inside the daemon while the laptop is awake. Costs nothing unless a reply is waiting."""
    while True:
        try:
            await triage_pending(log)
        except UsageLimitReached as e:
            log("OUTREACH", f"Claude usage limit reached; replies will be drafted later ({str(e)[:80]})")
        except Exception as e:
            log("OUTREACH", f"Reply check failed: {str(e)[:120]}")
        await asyncio.sleep(TRIAGE_EVERY_S)


def preview(business: str, primary_type: str, address: str, problem: str, preview_url: str) -> str:
    m = compose(business, primary_type, address, problem, preview_url)
    return json.dumps(m, indent=2)
