"""Apex Digital control plane.

Finds local businesses with a weak web presence, builds each one a concept
website, checks and reviews it, publishes it, and logs the lead (with outreach
drafts) in Notion. All model calls run on a Claude subscription through
Claude Code (see llm.py).

Per lead:
  prepare (no model)  -> scrape site, phone screenshot of current site, reviews, hours
  qualify (Haiku)     -> rule fast-paths, else screenshot + text judgment
  curate  (Haiku)     -> menu/services catalog as JSON, nothing invented
  deal + draw         -> Hallmark scripts deal 3 themes and a page shape for each (no model)
  direct  (Sonnet)    -> picks the theme from its picture + the real photos, plans the page, outreach copy
  scaffold            -> Hallmark tokens.css + base.css
  code    (Sonnet)    -> writes page.tsx + page.css under Hallmark's Floor and build rules
  check + fix         -> tsc + dev-server render; Sonnet edits on failure (2 tries)
  sweep               -> Hallmark sloplint (static + render tiers); one fix batch
  finish review       -> Hallmark's review-finish.md on the render screenshots; one fix batch,
                         then a second review of the fixed page
  gate                -> live only with a 'ship' review, no open sloplint FAILs and no visible
                         placeholder text; otherwise held on a review/<slug> branch for you
  publish             -> one GitHub commit, wait for Vercel, then Notion record; the first
                         email waits as 'Review concept' until you set it to Queued
See gates.py for the thresholds.
See hallmark.py for what of Hallmark runs where, and what is left out.
"""

import asyncio
import json
import os
import re
import shutil
import time
import urllib.parse
import uuid
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse

load_dotenv(Path(__file__).parent / ".env")

import crm  # noqa: E402
import gates  # noqa: E402
import outreach  # noqa: E402
import usage  # noqa: E402
import hallmark as hm  # noqa: E402
import site_builder as sb  # noqa: E402
from llm import API_METRICS, STEP_MODELS, UsageLimitReached, call_claude  # noqa: E402
from schemas import CuratorOutput, FinishReview, HallmarkPlan, LeadEvaluation  # noqa: E402
from scrape import (  # noqa: E402
    download_images,
    capture_phone_screenshot,
    fetch_places_photos,
    scrape_comprehensive_website,
    slugify,
)

AGENCY_NAME = "Apex Digital"
MAX_LEADS_PER_CAMPAIGN = int(os.environ.get("AGENCY_MAX_LEADS", "3"))
FIX_ATTEMPTS = 2
REVIEW_ENABLED = os.environ.get("AGENCY_REVIEW", "1") != "0"
PREFETCH_AHEAD = 2  # candidates prepared in the background while one is being worked on


@asynccontextmanager
async def lifespan(_app):
    triage = asyncio.create_task(outreach.triage_loop(lambda s, m: log_event("outreach", s, m)))
    yield
    triage.cancel()
    await sb.stop_dev_server()


app = FastAPI(title=f"{AGENCY_NAME} Control Plane", lifespan=lifespan)

EVENT_LOGS = deque(maxlen=200)
JOBS: dict[str, dict] = {}
# One campaign at a time keeps subscription usage steady, so your other
# Claude work is never starved by a burst of parallel builds.
CAMPAIGN_LOCK = asyncio.Lock()
_pending_publishes: set[asyncio.Task] = set()

QUALIFIER_SYSTEM = (
    "You are the lead qualification reviewer at a small web studio. You decide, strictly, whether a local "
    "business's current web presence is weak enough that a new website is worth pitching. Base every "
    "judgment on the screenshot and scraped text you are given; do not guess about things you cannot see."
)
CURATOR_SYSTEM = (
    "You are a data specialist. You turn scraped website text into a clean, complete catalog as JSON. "
    "This is pure extraction: copy names, prices and descriptions as published, never invent or embellish, "
    "and leave a field empty when the source does not have it."
)


def log_event(job_id: str, step: str, message: str, preview_url: str = ""):
    EVENT_LOGS.appendleft(
        {"time": time.strftime("%H:%M:%S"), "job_id": job_id, "step": step, "message": message, "preview_url": preview_url}
    )
    print(f"[{job_id}] {step}: {message}", flush=True)
    if job_id in JOBS:
        JOBS[job_id]["step"] = step
        JOBS[job_id]["last_message"] = message


# =====================================================================
# 1. PREPARE (no model calls)
# =====================================================================
async def prepare_candidate(http: httpx.AsyncClient, p: dict) -> dict:
    name = p["displayName"]["text"]
    slug = sb.safe_slug(slugify(name))
    address = p.get("formattedAddress", "")
    raw_website = (p.get("websiteUri") or "").strip()
    website = raw_website if raw_website and raw_website != "NONE" else None
    if website and not website.startswith(("http://", "https://")):
        website = f"https://{website}"

    lead = {
        "place": p,
        "name": name,
        "slug": slug,
        "website": website,
        "phone": p.get("nationalPhoneNumber", ""),
        "address": address,
        "rating": p.get("rating"),
        "review_count": p.get("userRatingCount", 0),
        "price_level": p.get("priceLevel", "unknown"),
        "primary_type": p.get("primaryTypeDisplayName", {}).get("text", "Local business"),
        "neighborhood": outreach.town_of(address),
        "existing_status": None,
    }

    lead["existing_status"] = await crm.find_existing(name)
    if lead["existing_status"] or (sb.PREVIEWS_DIR / slug).exists():
        return lead
    lead["skipped_before"] = gates.load_skipped(sb.WORK_DIR).get(name)
    if lead["skipped_before"]:
        return lead

    work = sb.WORK_DIR / slug
    shutil.rmtree(work, ignore_errors=True)
    (work / "inputs").mkdir(parents=True, exist_ok=True)
    lead["work"] = work

    lead["shot_file"] = None
    shot = work / "inputs" / "current-site.png"
    if website and await capture_phone_screenshot(website, shot):
        lead["shot_file"] = shot

    lead["scraped"] = (
        await scrape_comprehensive_website(http, website)
        if website
        else {"has_scraped_site": False, "pages": [], "all_discovered_images": [], "ordering_links": {}}
    )

    reviews = []
    for rev in p.get("reviews", [])[:5]:
        text = rev.get("text", {}).get("text", "") or rev.get("originalText", {}).get("text", "")
        if text:
            reviews.append({
                "author": rev.get("authorAttribution", {}).get("displayName", "Google reviewer"),
                "text": text if len(text) <= 700 else text[:697].rsplit(" ", 1)[0] + "...",
                "rating": rev.get("rating"),
                "relativeTime": rev.get("relativePublishTimeDescription", ""),
            })
    lead["reviews"] = reviews
    lead["reviews_summary"] = "\n".join(f"- {r['author']} ({r['rating']} stars): {r['text']}" for r in reviews) or "No written reviews."
    hours_raw = p.get("regularOpeningHours", {})
    lead["hours"] = {"schedule": hours_raw.get("weekdayDescriptions", [])}
    lead["pages_text"] = "\n".join(
        f"=== PAGE: {sp['title']} ({sp['url']}) ===\n{sp['text']}" for sp in lead["scraped"].get("pages", [])
    )
    return lead


# =====================================================================
# 2. QUALIFY
# =====================================================================
async def qualify(job_id: str, lead: dict) -> tuple[dict, str]:
    name, website = lead["name"], lead["website"]
    rc, rating = lead["review_count"], lead["rating"]
    if not website:
        return {
            "verdict": "QUALIFIED", "opportunity_score": 10, "primary_deficiency": "NO_WEBSITE",
            "justification": f"{name} has {rating} stars from {rc} Google reviews but no website of its own; customers only find the Google Maps listing.",
            "target_client_pitch": "A site of your own where customers can see what you offer, your hours, and call or order in one tap.",
        }, "rule"
    if any(s in website.lower() for s in ["facebook.com", "instagram.com", "linktr.ee", "yelp.com", ".business.site"]):
        return {
            "verdict": "QUALIFIED", "opportunity_score": 9.5, "primary_deficiency": "SOCIAL_MEDIA_ONLY",
            "justification": f"{name} uses a social or directory profile ({website}) as its website, which is hard to browse on a phone and shows no menu or prices clearly.",
            "target_client_pitch": "Move from a social profile to a real site that shows your offerings and lets people call, book or order directly.",
        }, "rule"

    scraped = lead["scraped"]
    prompt = f"""Decide whether this business needs a new website and is a likely client.
{"Read ./" + lead["shot_file"].name + " first: it is their current website on a phone." if lead.get("shot_file") else "No phone screenshot of the site is available."}

We only pitch businesses whose current web presence is clearly weak, outdated or missing compared with their real-world reputation.

Business:
- Name: {name}
- Category: {lead["primary_type"]}
- Address: {lead["address"]}
- Google rating: {rating} ({rc} reviews)
- Website: {website}
- Online ordering link found: {scraped.get("ordering_links", {}).get("order_online", "none")}
- Reservations link found: {scraped.get("ordering_links", {}).get("reservations", "none")}

Scraped text from the site:
{lead["pages_text"][:12000] or "Nothing could be scraped."}

DISQUALIFY if: the site is modern, fast and works well on phones; it uses a polished ordering/booking platform; it is a chain or franchise with central web management; or there is no clear problem to pitch.
QUALIFY if: the site looks dated or amateur; the menu is a PDF or image; it is broken or hard to use on a phone; it lacks clear ways to call, order or book; or it looks far worse than the business's reputation.

opportunity_score: 1-10 (1 = modern site, no need; 10 = broken or urgent).
justification: 2-3 sentences naming the specific weakness you saw.
target_client_pitch: one sentence on the value that would make this owner want a new site.
"""
    result, model = await call_claude(
        "qualify", QUALIFIER_SYSTEM, prompt, lambda s, m: log_event(job_id, s, m),
        output_format=LeadEvaluation, workdir=lead["work"] / "inputs",
    )
    return result.model_dump(), model


# =====================================================================
# 3. BUILD ONE LEAD
# =====================================================================
async def build_lead(job_id: str, http: httpx.AsyncClient, lead: dict, qual: dict, label: str) -> None:
    name, slug, work = lead["name"], lead["slug"], lead["work"]
    log = lambda s, m: log_event(job_id, s, m)  # noqa: E731
    run_notes: list[str] = []
    page_dir = sb.PREVIEWS_DIR / slug
    public_dir = sb.TEMPLATE_DIR / "public" / "previews" / slug

    def cleanup_local():
        shutil.rmtree(page_dir, ignore_errors=True)
        shutil.rmtree(public_dir, ignore_errors=True)

    try:
        # ---- curate -------------------------------------------------
        log_event(job_id, "CURATOR", f"{label} Extracting the catalog for {name}...")
        if lead["scraped"].get("has_scraped_site"):
            curator_prompt = f"""Extract the COMPLETE menu / services catalog from these scraped pages of {lead["website"]}.

1. Extract ALL categories and ALL items. Do not truncate or sample.
2. Copy names, prices and descriptions as published. If an item has no price on the site, leave price empty.
3. Match an image URL from the discovered photography only when its alt text or page clearly shows that item.
4. Set an item badge only if the site itself marks it (e.g. "Signature", "Spicy"). Do not add your own.
5. If the business really offers build-your-own steps (sauces, spice levels, packages), put them in interactive_customizer; otherwise null.
6. authentic_story: only real history/founder details that appear in the text. If there are none, null.
7. data_gaps: anything a website would normally need that is missing here (prices, story, photos of items...).

Discovered photography:
{json.dumps(lead["scraped"].get("all_discovered_images", [])[:15], indent=2)}

Page contents:
{lead["pages_text"]}
"""
        else:
            curator_prompt = f"""This {lead["primary_type"]} has no website. Build the catalog ONLY from items customers mention by name in these Google reviews.
Do not invent items, prices or descriptions: leave price empty and keep descriptions to what reviewers said.
If reviews mention fewer than 3 items, return a single category with what there is. authentic_story must be null.
List every missing fact (menu, prices, story) in data_gaps.

Reviews:
{lead["reviews_summary"]}
"""
        try:
            cur, curator_model = await call_claude("curate", CURATOR_SYSTEM, curator_prompt, log, output_format=CuratorOutput)
            if lead["scraped"].get("has_scraped_site") and not cur.comprehensive_catalog.categories:
                # Haiku sometimes returns nothing from messy menu pages; one Sonnet retry.
                log_event(job_id, "CURATOR", f"{label} No catalog found on the first pass; retrying with Sonnet...")
                cur, curator_model = await call_claude(
                    "curate", CURATOR_SYSTEM, curator_prompt, log, output_format=CuratorOutput, model="sonnet"
                )
            curated = cur.model_dump()
        except UsageLimitReached:
            raise
        except Exception as e:
            log_event(job_id, "CURATOR", f"Catalog extraction failed for {name} ({str(e)[:80]}); continuing without a catalog")
            curated, curator_model = {}, "failed"
        catalog = curated.get("comprehensive_catalog") or {"categories": []}
        story = curated.get("authentic_story")
        data_gaps = curated.get("data_gaps") or []
        run_notes.append(f"Curator: {curator_model}, {len(catalog.get('categories', []))} categories")

        # ---- photos (only now, so rejected leads cost no Places photo calls)
        places_photos, places_bytes = await fetch_places_photos(http, lead["place"].get("photos", []), max_photos=4)
        photos = list(places_photos)
        for img in lead["scraped"].get("all_discovered_images", [])[:12]:
            if not any(p["url"] == img["url"] for p in photos):
                photos.append({"url": img["url"], "caption": img.get("alt") or "Photo from their website"})
        image_files = []
        for i, (data, mime) in enumerate(places_bytes or await download_images(http, [p["url"] for p in photos], 4), 1):
            f = work / "inputs" / f"photo-{i}.{mime.split('/')[-1].replace('jpeg', 'jpg')}"
            f.write_bytes(data)
            image_files.append(f.name)

        # ---- gate: enough real material for a page with no gaps? ----------
        thin = gates.material_problems(len(image_files), lead["hours"]["schedule"], catalog)
        if thin:
            raise gates.LeadSkipped("; ".join(thin))

        # ---- Hallmark: deal + draw (scripts, no model usage) ----------
        genre = hm.genre_for(lead["primary_type"])
        res_url = lead["scraped"].get("ordering_links", {}).get("reservations") or ""
        order_url = lead["scraped"].get("ordering_links", {}).get("order_online") or ""
        job = hm.job_for(lead["primary_type"], bool(res_url))
        deal_prompt = f"{lead['primary_type']} in {lead['neighborhood'] or lead['address']}: " + "; ".join(
            filter(None, [story.get("headline") if story else "", ", ".join(c.get("category_name", "") for c in catalog.get("categories", [])[:5])])
        )
        dealt = await hm.deal(genre, deal_prompt)
        themes = dealt["deal"]
        draws = {t["slug"]: await hm.draw(job, t["slug"]) for t in themes}
        for i, t in enumerate(themes, 1):
            shutil.copy(hm.HALLMARK_DIR / t["picture"], work / "inputs" / f"theme-{i}-{t['slug']}.jpg")
        log_event(job_id, "DIRECTOR", f"{label} Hallmark dealt {', '.join(t['name'] for t in themes)} ({genre}, job: {job}); choosing...")

        # ---- direction (Sonnet) ------------------------------------------
        maps_url = f"https://www.google.com/maps/search/?api=1&query={urllib.parse.quote(name + ' ' + lead['address'])}"
        outline = [
            {"category": c.get("category_name"), "items": [i.get("name") for i in c.get("items", [])][:12],
             "has_prices": any(i.get("price") for i in c.get("items", []))}
            for c in catalog.get("categories", [])
        ]
        business_imgs = ([lead["shot_file"].name] if lead.get("shot_file") else []) + image_files
        dealt_text = "\n\n".join(
            f"## Theme {i}: {t['name']} (slug: {t['slug']}), picture ./theme-{i}-{t['slug']}.jpg\n"
            f"Material: {t['material']}\nFit: {t.get('fit')} {t.get('hits', [])}\n\n### Its draw\n{draws[t['slug']]}\n\n"
            f"### Theme file\n{(hm.HALLMARK_DIR / t['file']).read_text(encoding='utf-8')}"
            for i, t in enumerate(themes, 1)
        )
        direction_prompt = f"""Plan this business's concept page under Hallmark.

First Read these images in the current folder: {", ".join(business_imgs + [f"theme-{i}-{t['slug']}.jpg" for i, t in enumerate(themes, 1)])}.
{"current-site.png is their current website on a phone. " if lead.get("shot_file") else ""}photo-*.jpg are real photos of the business (the page can use them). theme-*.jpg are the three dealt themes' pictures.

Business:
- Name: {name}
- Category: {lead["primary_type"]}; neighbourhood {lead["neighborhood"]}; address {lead["address"]}
- Phone: {lead["phone"] or "none"}
- Google rating {lead["rating"]} from {lead["review_count"]} reviews; price level {lead["price_level"]}
- Current website: {lead["website"] or "none (only a Google Maps listing)"}
- Hours: {json.dumps(lead["hours"]["schedule"])}
- Actions available: online ordering {order_url or "none"}; reservations {res_url or "none"}; call; directions ({maps_url})

Google reviews (real; may be quoted with the name):
{lead["reviews_summary"]}

Catalog (extracted; prices only where published):
{json.dumps(outline, indent=2)}
Real story: {json.dumps(story) if story else "none"}
Missing facts: {json.dumps(data_gaps)}

Why we chose them (internal): score {qual["opportunity_score"]}/10, {qual["primary_deficiency"]}. {qual["justification"]}

Hallmark deal (seed {dealt["seed"]}, genre {genre}, job {job}):
{dealt_text}
"""
        plan, director_model = await call_claude(
            "direct", hm.direction_system(job, genre), direction_prompt, log, output_format=HallmarkPlan, workdir=work / "inputs"
        )
        chosen = next((t for t in themes if t["slug"] == plan.theme), None)
        if not chosen:
            chosen = themes[0]
            run_notes.append(f"Director named unknown theme '{plan.theme}'; used {chosen['slug']}")
        dealt_n = themes.index(chosen) + 1
        run_notes.append(f"Hallmark v{hm.version()}: {chosen['name']} (deal {dealt_n}/3), {plan.shape}, genre {genre}, job {job}; director {director_model}")
        log_event(job_id, "DIRECTOR", f"{label} {name}: {chosen['name']} theme, {plan.shape}. Signature: {plan.signature[:90]}")

        # ---- scaffold + build (Sonnet writes page.tsx + page.css) ---------
        log_event(job_id, "CODER", f"{label} Building {name} in {chosen['name']}...")
        page_dir.mkdir(parents=True, exist_ok=True)
        scaffold_out = await hm.scaffold(chosen["slug"], f"{dealt_n}/3, seed {dealt['seed']}", page_dir)
        fonts = hm.font_links((page_dir / "tokens.css").read_text(encoding="utf-8"))
        shutil.copy(hm.HALLMARK_DIR / chosen["picture"], page_dir / "_theme.jpg")
        for f in image_files:
            shutil.copy(work / "inputs" / f, page_dir / f"_{f}")
        old_site_src = "none"
        if lead.get("shot_file"):
            public_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy(lead["shot_file"], public_dir / lead["shot_file"].name)
            old_site_src = f"/previews/{slug}/{lead['shot_file'].name}"

        build_prompt = f"""Build ./page.tsx and ./page.css for {name}.
Read ./_theme.jpg (the theme's picture: the bar for finish, never a layout to copy){", and " + ", ".join("./_" + f for f in image_files) + " (the business's photos, matching the photo URLs below in order)" if image_files else ""}.

# The plan
{plan.model_dump_json(indent=2, exclude={"audit_dossier"})}

# The draw for this theme
{draws[chosen["slug"]]}

# Scaffold output (stamp skeleton and imports; fill every field of the stamp)
{scaffold_out}

# FONT LINKS (paste at the top of the returned JSX)
{fonts or "(the theme's faces are system fonts; nothing to load)"}

# Real material (the only facts that exist)
Business: {name}, {lead["primary_type"]}, {lead["address"]}. Phone: {lead["phone"] or "none"}. Google rating {lead["rating"]} from {lead["review_count"]} reviews.
Photos (use these URLs; captions are credits, not copy): {json.dumps(photos[:8], indent=2)}
Reviews: {json.dumps(lead["reviews"], indent=2)}
Catalog: {json.dumps(catalog, indent=2)}
Story: {json.dumps(story)}
Hours: {json.dumps(lead["hours"])}
Actions: order {order_url or "none (no order button)"}; reservations {res_url or "none (no booking button)"}; call {("tel:" + re.sub(r"[^0-9+]", "", lead["phone"])) if lead["phone"] else "none"}; directions {maps_url}; their current site {lead["website"] or "none"}

# Missing facts
These are not known: {json.dumps(data_gaps)}. Leave anything that would need them out of the page entirely.
Never show a visitor placeholder text ("to be added", "coming soon", "TBD", "[insert ...]", a dashed empty box). A shorter page with only real material is better than a complete-looking one with gaps.

# Required preview chrome (quiet, in the theme's material; counts as chrome, not a section)
1. A thin bar above the nav: "Concept preview for {name} by {AGENCY_NAME}" and a text button "Compare with current site" opening a dialog that shows the current site screenshot ({old_site_src}; if none, only the points) beside these points: {json.dumps(plan.audit_dossier.friction_points)}. Escape, the close button and a click outside close it; focus is trapped while open and returns to the button.
2. On phones only, a fixed bottom bar with Call and the primary action; pad the page so it never covers content.
"""
        picks_reply, coder_model = await call_claude("code", hm.build_system(chosen["slug"], genre, job, plan.shape), build_prompt, log, workdir=page_dir)
        for f in page_dir.glob("_*"):
            f.unlink()
        page_file, css_file = page_dir / "page.tsx", page_dir / "page.css"
        if not page_file.exists() or page_file.stat().st_size < 500 or not css_file.exists():
            raise RuntimeError("the build did not write page.tsx and page.css")
        run_notes.append(f"Build: {coder_model}")

        # ---- check + fix (tsc and a dev-server render) ---------------------
        async def check_and_repair(stage: str) -> bool:
            for attempt in range(FIX_ATTEMPTS + 1):
                log_event(job_id, "VERIFY", f"{label} Checking {name} ({stage}, try {attempt + 1})...")
                ok, err = await sb.check_page(slug)
                if ok:
                    return True
                if attempt == FIX_ATTEMPTS:
                    log_event(job_id, "VERIFY", f"Still failing after {FIX_ATTEMPTS} fixes: {err[:120]}")
                    return False
                log_event(job_id, "FIX", f"{label} Fixing a build error in {name}: {err.splitlines()[0][:100] if err else ''}")
                await call_claude("fix", hm.fix_system(), f"The page fails to build or render. Fix it.\n\n{err}", log, workdir=page_dir)
                run_notes.append(f"Build fix ({stage}) applied")
            return False

        if not await check_and_repair("build"):
            raise RuntimeError("page does not build after automatic fixes")

        # ---- placeholders: one targeted fix, the final gate checks again -----
        found = gates.find_placeholders(page_file.read_text(encoding="utf-8"))
        if found:
            log_event(job_id, "FIX", f"{label} Removing {len(found)} placeholder(s) from {name}...")
            await call_claude(
                "fix", hm.fix_system(),
                "The page shows visitors placeholder text for facts we don't have. Remove each one and the element "
                "around it (or the whole section if nothing real is left in it). Do not invent the missing facts.\n\n"
                + "\n".join(f"- ...{x}..." for x in found),
                log, workdir=page_dir,
            )
            if not await check_and_repair("after placeholder fix"):
                raise RuntimeError("page broken after removing placeholders")
            run_notes.append(f"Placeholder fix: {len(found)} removed")

        # ---- sweep: sloplint (script) then one fix batch -------------------
        url_local = f"http://localhost:{sb.DEV_PORT}/{slug}"
        lint_dir = work / "lint"
        lint_dir.mkdir(exist_ok=True)
        log_event(job_id, "SWEEP", f"{label} Running Hallmark's sloplint on {name}...")
        report = await hm.sloplint(page_dir, genre, url_local, lint_dir)
        open_ = hm.open_findings(report)
        s = report.get("summary", {})
        run_notes.append(f"sloplint 1: {s.get('fails', '?')} FAIL, {s.get('reflex', '?')} REFLEX, {s.get('warns', '?')} WARN; render {s.get('render', '?')}")
        if open_:
            log_event(job_id, "FIX", f"{label} Fixing {len(open_)} sloplint findings on {name}...")
            await call_claude("fix", hm.fix_system(), "Hallmark's sloplint found these. Fix every FAIL; fix or waive every REFLEX:\n\n" + hm.format_findings(open_), log, workdir=page_dir)
            if not await check_and_repair("after sloplint"):
                raise RuntimeError("page broken after sloplint fixes")
            report = await hm.sloplint(page_dir, genre, url_local, lint_dir)
            s = report.get("summary", {})
            run_notes.append(f"sloplint 2: {s.get('fails', '?')} FAIL, {s.get('reflex', '?')} REFLEX, {s.get('waived', 0)} waived")

        # ---- finish review (Hallmark's review-finish.md, fresh context) ----
        review_notes: list[str] = []
        review_ran, final_verdict = False, None
        rdir = work / "review"

        async def review_once(shot_paths: list[Path], report_now: dict, note: str) -> tuple[FinishReview, str]:
            shutil.rmtree(rdir, ignore_errors=True)
            rdir.mkdir()
            for p in shot_paths:
                shutil.copy(p, rdir / p.name)
            shutil.copy(page_file, rdir / "page.tsx.txt")
            shutil.copy(hm.HALLMARK_DIR / chosen["file"], rdir / "theme.md")
            shutil.copy(hm.HALLMARK_DIR / chosen["picture"], rdir / "theme.jpg")
            stamp = "\n".join(css_file.read_text(encoding="utf-8").splitlines()[:4])
            result, model_used = await call_claude(
                "review", hm.review_system(),
                f"Screenshots: {', '.join(p.name for p in shot_paths)}. Component source: page.tsx.txt. Theme file: theme.md, its picture: theme.jpg.\n"
                f"The stamp's lines:\n{stamp}\n{note} Remaining linter findings: {hm.format_findings(hm.open_findings(report_now)) or 'none'}\n"
                "Only say 'ship' if you would send this page to the owner today as it is.",
                log, output_format=FinishReview, workdir=rdir,
            )
            return result, model_used

        shots = [Path(p) for p in report.get("screenshots", [])]
        if REVIEW_ENABLED and shots:
            log_event(job_id, "REVIEW", f"{label} Hallmark finish review of {name}...")
            review, review_model = await review_once(shots, report, "There was no hero review in this run.")
            review_ran, final_verdict = True, review.verdict
            if review.verdict == "fix" and not review.findings:
                final_verdict = "ship"
            review_notes = [f"{f.where}: {f.defect} -> {f.action}" for f in review.findings]
            run_notes.append(f"Finish review ({review_model}): {review.verdict}, {len(review.findings)} findings; gap: {review.idea_gap[:160]}")
            if review.verdict in ("fix", "rebuild") and review.findings:
                backup = (page_file.read_text(encoding="utf-8"), css_file.read_text(encoding="utf-8"))
                log_event(job_id, "FIX", f"{label} Applying {len(review.findings)} finish-review findings to {name}...")
                await call_claude(
                    "fix", hm.fix_system(),
                    f"Hallmark's finish review ({review.verdict}). Protect: {review.protect}\n\n"
                    + "\n".join(f"{i}. {f.where}: {f.defect}\n   Do: {f.action}" for i, f in enumerate(review.findings, 1)),
                    log, workdir=page_dir,
                )
                ok = await check_and_repair("after review")
                final = await hm.sloplint(page_dir, genre, url_local, lint_dir) if ok else {"summary": {"fails": 1}}
                if not ok or final.get("summary", {}).get("fails", 0) > report.get("summary", {}).get("fails", 0):
                    page_file.write_text(backup[0], encoding="utf-8")
                    css_file.write_text(backup[1], encoding="utf-8")
                    run_notes.append("Review fixes made things worse; kept the pre-review version")
                else:
                    report = final
                    fs = final.get("summary", {})
                    run_notes.append(f"sloplint final: {fs.get('fails')} FAIL, {fs.get('reflex')} REFLEX, {fs.get('waived', 0)} waived")
                    # Gate: look again with fresh eyes. Only a 'ship' here lets the page go live.
                    shots2 = [Path(p) for p in report.get("screenshots", [])]
                    if shots2:
                        log_event(job_id, "REVIEW", f"{label} Second look at {name} after the fixes...")
                        review2, review2_model = await review_once(
                            shots2, report, f"This is the second review, after fixes for: {review.idea_gap[:300]}"
                        )
                        final_verdict = review2.verdict
                        review_notes += [f"Second review: {f.where}: {f.defect} -> {f.action}" for f in review2.findings]
                        run_notes.append(f"Second review ({review2_model}): {review2.verdict}, {len(review2.findings)} findings")
        if report.get("summary", {}).get("fails", 0):
            run_notes.append("Open Floor FAILs remain")

        await hm.log_build({
            "shape": plan.shape, "theme": chosen["slug"], "axes": f"{chosen['paper']['band']}/{chosen['display']['class']}/{chosen['accent']['band']}",
            "imagery": "photographs", "signature": plan.signature, "sections": [x.name for x in plan.sections],
            "prompt": deal_prompt, "entry": slug,
        })

        # ---- gate: go live, or hold for the owner ---------------------------
        placeholders = gates.find_placeholders(page_file.read_text(encoding="utf-8"))
        hold_reasons = gates.finish_gate(
            review_ran=review_ran, review_verdict=final_verdict,
            lint_fails=int(report.get("summary", {}).get("fails", 0) or 0), placeholders=placeholders,
        )
        files: dict[str, str | bytes | None] = {
            sb.page_repo_path(slug, n): (page_dir / n).read_text(encoding="utf-8")
            for n in ("page.tsx", "page.css", "tokens.css", "base.css")
        }
        if lead.get("shot_file"):
            files[f"public/previews/{slug}/{lead['shot_file'].name}"] = lead["shot_file"].read_bytes()

        if hold_reasons:
            branch = sb.review_branch(slug)
            log_event(job_id, "HELD", f"{label} Holding {name} for your review: {'; '.join(hold_reasons)[:160]}")
            await sb.github_commit(http, files, f"review: concept site for {name} (/{slug}), held by the quality gate", branch=branch)
            run_notes.append(f"Held for review on branch {branch}: " + "; ".join(hold_reasons))
            task = asyncio.create_task(finish_hold(job_id, lead, qual, plan, picks_reply, review_notes, run_notes, hold_reasons))
        else:
            log_event(job_id, "PUBLISH", f"{label} Publishing {name} (/{slug})...")
            await sb.github_commit(http, files, f"feat: concept site for {name} (/{slug}), Hallmark {chosen['name']}")
            url = sb.preview_url(slug)
            task = asyncio.create_task(finish_publish(job_id, lead, qual, plan, picks_reply, url, review_notes, run_notes))
        _pending_publishes.add(task)
        task.add_done_callback(_pending_publishes.discard)
    except Exception:
        cleanup_local()
        raise


async def finish_publish(job_id, lead, qual, plan: HallmarkPlan, picks_reply: str, url, review_notes, run_notes):
    """Wait until Vercel serves the page, then write the CRM record."""
    async with httpx.AsyncClient() as http:
        live = await sb.wait_for_live(http, url)
    usage.record("site", job=job_id, lead=lead["name"], url=url, live=live)
    # Fill the link placeholder (and any similar one the model invented) with the real URL.
    fill = lambda t: re.sub(r"\{\{\s*[A-Za-z_ ]*(?:url|link|URL|LINK)[A-Za-z_ ]*\s*\}\}", url, t)  # noqa: E731
    dossier = plan.audit_dossier
    dossier.email_outreach = fill(dossier.email_outreach)
    dossier.ig_dm = fill(dossier.ig_dm)
    summary = (
        f"Score {qual['opportunity_score']}/10 ({qual['primary_deficiency'].replace('_', ' ').lower()}). {qual['justification']}\n"
        f"Pitch: {qual['target_client_pitch']}\n\nEMAIL:\n{dossier.email_outreach}\n\nIG DM:\n{dossier.ig_dm}"
    )
    try:
        page_id = await crm.create_record(
            name=lead["name"], website=lead["website"], preview_url=url, live=live, summary=summary,
            qualification=qual, audit_points=dossier.friction_points,
            email=dossier.email_outreach, ig_dm=dossier.ig_dm,
            design_summary=(picks_reply.strip() or plan.picks_block)[:6000],
            review_notes=review_notes, run_notes=run_notes,
        )
        log_event(job_id, "LIVE" if live else "DEPLOYING",
                  f"{lead['name']} {'is live' if live else 'pushed; Vercel had not finished after 5 min'} and logged in Notion", url)
        if live:
            status = await outreach.queue_lead(page_id, lead["name"], lead["website"], lead["primary_type"],
                                               lead["address"], dossier.email_problem, url)
            log_event(job_id, "OUTREACH", f"{lead['name']}: outreach {status.lower()}")
    except Exception as e:
        log_event(job_id, "ERROR", f"Notion record for {lead['name']} failed: {str(e)[:100]}", url)


async def finish_hold(job_id, lead, qual, plan: HallmarkPlan, picks_reply: str, review_notes, run_notes, hold_reasons):
    """Record a held page in Notion and tell the owner. Nothing is published or queued."""
    slug = lead["slug"]
    url = sb.branch_preview_url(slug) or sb.compare_url(slug)
    dossier = plan.audit_dossier
    summary = (
        f"HELD for review: {'; '.join(hold_reasons)}\n\n"
        f"Score {qual['opportunity_score']}/10 ({qual['primary_deficiency'].replace('_', ' ').lower()}). {qual['justification']}\n"
        f"Pitch: {qual['target_client_pitch']}"
    )
    try:
        page_id = await crm.create_record(
            name=lead["name"], website=lead["website"], preview_url=url, live=False, summary=summary,
            qualification=qual, audit_points=dossier.friction_points,
            email=dossier.email_outreach, ig_dm=dossier.ig_dm,
            design_summary=(picks_reply.strip() or plan.picks_block)[:6000],
            review_notes=review_notes, run_notes=run_notes, status=gates.HELD_STATUS,
        )
        await crm.update(page_id, {"Outreach Status": {"select": {"name": "Needs you"}}})
        gates.save_held(lead["work"], {
            "page_id": page_id, "name": lead["name"], "slug": slug, "website": lead["website"],
            "primary_type": lead["primary_type"], "address": lead["address"],
            "email_problem": dossier.email_problem, "reasons": hold_reasons,
        })
        await crm.notify(page_id, f"{lead['name']}: the concept page was held back ({'; '.join(hold_reasons)[:300]}). "
                                  f"It is on the branch {sb.review_branch(slug)}. Fix it there or leave it; to publish it as it is, "
                                  f"use Approve on the dashboard.")
        log_event(job_id, "HELD", f"{lead['name']} held for your review and logged in Notion", url)
    except Exception as e:
        log_event(job_id, "ERROR", f"Notion record for held {lead['name']} failed: {str(e)[:100]}", url)


async def approve_held(slug: str) -> str:
    """You looked at a held page and want it live: merge its branch, then prepare the email
    (which still waits as 'Review concept' for your final OK)."""
    slug = sb.safe_slug(slug)
    meta = gates.load_held(sb.WORK_DIR / slug)
    if not meta:
        raise HTTPException(404, f"No held page named {slug}")
    async with httpx.AsyncClient() as http:
        await sb.merge_branch(http, sb.review_branch(slug), f"feat: concept site for {meta['name']} (/{slug}), approved after review")
        url = sb.preview_url(slug)
        live = await sb.wait_for_live(http, url)
    await crm.update(meta["page_id"], {
        "Status": {"select": {"name": "Demo Ready" if live else "Demo Deploying"}},
        "Preview URL": {"url": url},
    })
    status = "Demo Deploying"
    if live:
        status = await outreach.queue_lead(meta["page_id"], meta["name"], meta["website"], meta["primary_type"],
                                           meta["address"], meta["email_problem"], url)
    gates.held_file(sb.WORK_DIR / slug).unlink(missing_ok=True)
    log_event("review", "APPROVED", f"{meta['name']} approved and merged; outreach {status.lower()}", url)
    return status


# =====================================================================
# CAMPAIGN
# =====================================================================
async def run_campaign_pipeline(job_id: str, query: str, max_leads: int):
    max_leads = max(1, min(max_leads, MAX_LEADS_PER_CAMPAIGN))
    JOBS[job_id] = {"query": query, "status": "QUEUED", "step": "QUEUED", "completed": 0, "total": max_leads, "last_message": "Waiting for the previous campaign to finish..."}
    async with CAMPAIGN_LOCK:
        JOBS[job_id]["status"] = "RUNNING"
        try:
            await _run_campaign(job_id, query, max_leads)
        except UsageLimitReached as e:
            JOBS[job_id]["status"] = "PAUSED"
            log_event(job_id, "PAUSED", f"Stopped: Claude usage limit reached. Run the campaign again after your limit resets. ({str(e)[:100]})")
        except Exception as e:
            JOBS[job_id]["status"] = "FAILED"
            log_event(job_id, "ERROR", f"Campaign failed: {str(e)[:160]}")
        if _pending_publishes:
            log_event(job_id, "DEPLOYING", "Waiting for Vercel deploys before writing the last Notion records...")
            await asyncio.gather(*list(_pending_publishes), return_exceptions=True)
        await sb.stop_dev_server()  # don't leave a Node dev server running between campaigns
        if JOBS[job_id]["status"] == "RUNNING":
            JOBS[job_id]["status"] = "DONE"
            log_event(job_id, "DONE", f"Finished '{query}': {JOBS[job_id]['completed']} concept sites built.")


async def _run_campaign(job_id: str, query: str, max_leads: int):
    log_event(job_id, "SEARCH", f"Searching Google Places for '{query}'...")
    usage.context.set({"job": job_id})
    async with httpx.AsyncClient() as http:
        usage.record("google_places_search")
        resp = await http.post(
            "https://places.googleapis.com/v1/places:searchText",
            headers={
                "X-Goog-Api-Key": os.environ["GOOGLE_MAPS_API_KEY"],
                "X-Goog-FieldMask": (
                    "places.displayName,places.formattedAddress,places.nationalPhoneNumber,"
                    "places.websiteUri,places.rating,places.userRatingCount,places.photos,"
                    "places.reviews,places.regularOpeningHours,places.priceLevel,places.primaryTypeDisplayName"
                ),
            },
            json={"textQuery": query, "maxResultCount": min(max_leads * 6, 20)},
        )
        candidates = [p for p in resp.json().get("places", []) if p.get("userRatingCount", 0) >= 10]
        log_event(job_id, "SEARCH", f"Found {len(candidates)} candidates with 10+ reviews.")

        tasks: dict[int, asyncio.Task] = {}

        def prefetch(i: int):
            if i < len(candidates) and i not in tasks:
                tasks[i] = asyncio.create_task(prepare_candidate(http, candidates[i]))

        built = 0
        try:
            for i in range(len(candidates)):
                for j in range(i, i + PREFETCH_AHEAD + 1):
                    prefetch(j)
                tag = f"[{i + 1}/{len(candidates)}]"
                try:
                    lead = await tasks.pop(i)
                except Exception as e:
                    log_event(job_id, "SKIP", f"{tag} Could not gather data: {str(e)[:100]}")
                    continue
                if lead["existing_status"]:
                    log_event(job_id, "SKIP", f"{tag} {lead['name']} is already in Notion ({lead['existing_status']}).")
                    continue
                if lead.get("skipped_before"):
                    log_event(job_id, "SKIP", f"{tag} {lead['name']} was skipped before: {'; '.join(lead['skipped_before'])}")
                    continue
                if "work" not in lead:
                    log_event(job_id, "SKIP", f"{tag} {lead['name']} already has a local preview.")
                    continue

                usage.context.set({"job": job_id, "lead": lead["name"]})
                log_event(job_id, "EVALUATE", f"{tag} Evaluating {lead['name']}...")
                try:
                    qual, _ = await qualify(job_id, lead)
                except UsageLimitReached:
                    raise
                except Exception as e:
                    usage.record("lead_end", outcome="qualification failed")
                    log_event(job_id, "SKIP", f"{tag} Qualification failed for {lead['name']}: {str(e)[:100]}")
                    continue
                if qual["verdict"] != "QUALIFIED" or qual["opportunity_score"] < 6:
                    usage.record("lead_end", outcome=f"skipped ({qual['opportunity_score']}/10)")
                    log_event(job_id, "SKIP", f"{tag} Skipped {lead['name']} ({qual['opportunity_score']}/10): {qual['justification']}")
                    continue

                label = f"[{built + 1}/{max_leads}]"
                log_event(job_id, "QUALIFIED", f"{label} Selected {lead['name']} ({qual['opportunity_score']}/10, {qual['primary_deficiency']})")
                try:
                    await build_lead(job_id, http, lead, qual, label)
                except UsageLimitReached:
                    raise
                except gates.LeadSkipped as e:
                    gates.remember_skip(sb.WORK_DIR, lead["name"], str(e).split("; "))
                    usage.record("lead_end", outcome=f"skipped (thin material: {e})")
                    log_event(job_id, "SKIP", f"{tag} Skipped {lead['name']}: not enough real material ({e})")
                    continue
                except Exception as e:
                    usage.record("lead_end", outcome="failed")
                    log_event(job_id, "ERROR", f"{label} {lead['name']} not published: {str(e)[:140]}")
                    continue
                built += 1
                JOBS[job_id]["completed"] = built
                if built >= max_leads:
                    break
        finally:
            for t in tasks.values():
                t.cancel()


# =====================================================================
# API + DASHBOARD
# =====================================================================
@app.post("/api/campaigns")
async def trigger_campaign(query: str, max_leads: int = 1, bg: BackgroundTasks = None):
    job_id = f"job-{uuid.uuid4().hex[:6]}"
    bg.add_task(run_campaign_pipeline, job_id, query, max_leads)
    return {"job_id": job_id, "status": "queued", "max_leads": min(max_leads, MAX_LEADS_PER_CAMPAIGN), "dashboard": "http://localhost:8420"}


@app.get("/api/stream")
async def stream_telemetry():
    async def event_generator():
        while True:
            yield f"data: {json.dumps({'jobs': JOBS, 'logs': list(EVENT_LOGS)[:40], 'metrics': API_METRICS})}\n\n"
            await asyncio.sleep(1.5)

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@app.get("/api/held")
async def list_held():
    """Pages the quality gate held back, with why."""
    out = []
    for f in sorted(sb.WORK_DIR.glob("*/held.json")):
        meta = gates.load_held(f.parent) or {}
        out.append({"slug": meta.get("slug"), "name": meta.get("name"), "reasons": meta.get("reasons", []),
                    "preview": sb.branch_preview_url(meta.get("slug", "")) or sb.compare_url(meta.get("slug", ""))})
    return out


@app.post("/api/held/{slug}/approve")
async def approve_held_route(slug: str):
    return {"slug": slug, "outreach_status": await approve_held(slug)}


@app.post("/api/outreach/backfill")
async def outreach_backfill():
    """Queue outreach for demos published before outreach existed."""
    return {"queued": await outreach.backfill(lambda s, m: log_event("outreach", s, m))}


@app.get("/api/usage")
async def usage_summary():
    return {
        **usage.summary(),
        "models": {k: v.model for k, v in STEP_MODELS.items()},
        "session": API_METRICS,
        "max_leads": MAX_LEADS_PER_CAMPAIGN,
        "hallmark": hm.version(),
    }


DASHBOARD_DIR = Path(__file__).parent / "dashboard"


@app.get("/", include_in_schema=False)
async def dashboard_ui():
    return FileResponse(DASHBOARD_DIR / "index.html", headers={"Cache-Control": "no-store"})


@app.get("/{name}.{ext}", include_in_schema=False)
async def dashboard_asset(name: str, ext: str):
    # Only the dashboard's own top-level files; never the .hallmark folder.
    f = DASHBOARD_DIR / f"{name}.{ext}"
    if ext not in ("css", "js") or not f.is_file() or f.parent != DASHBOARD_DIR:
        raise HTTPException(status_code=404)
    return FileResponse(f, headers={"Cache-Control": "no-store"})


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("daemon:app", host="127.0.0.1", port=8420, reload=False)
