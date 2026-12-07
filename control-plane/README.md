# Apex Digital control plane

The engine behind the concept sites in this repo. It finds local businesses with a weak web presence, builds each one a concept website, publishes it to this repo (Vercel deploys it), logs the lead in a Notion CRM, and runs cold-email outreach.

The Next.js app at the repo root is only the host for the generated pages (`src/app/(previews)/<slug>/`). Everything that produces them lives here.

## Constraints that shape the design

- **Runs on a Claude Pro subscription, not the API.** Every model call is a headless `claude -p` run of the pinned CLI in `tools/`, authenticated with `CLAUDE_CODE_OAUTH_TOKEN`. There is no API key or API billing. Usage is shared with the owner's other Claude work, so the pipeline uses Haiku for cheap steps, Sonnet for the rest, runs one campaign at a time, and stops cleanly at the usage limit.
- **No paid services.** Google Places, GitHub, Vercel, Notion, Gmail and Apps Script are on free tiers. A paid add-on needs the owner's approval first.
- **Runs on the owner's laptop** as a LaunchAgent (`~/Library/LaunchAgents/com.argon.agency.plist`, low priority, background process type). It must stay light: no always-on agents, and the Next.js dev server is started only during a campaign and stopped after it.
- **Brand:** Apex Digital. ("Argon" in the LaunchAgent label is a leftover name.)
- **Design skill:** Hallmark (`~/.claude/skills/hallmark`, MIT), driven by `hallmark.py`.

## Pipeline, per lead

| Step | Where | Model |
|---|---|---|
| Search Google Places, prepare candidates (scrape site, phone screenshot of current site) | `daemon.py`, `scrape.py` | none |
| Qualify: is the current presence weak enough to pitch? (score 6/10 or more) | `daemon.py` | Haiku |
| Extract the catalog (menu/services) without inventing anything | `daemon.py` | Haiku, Sonnet retry if empty |
| **Material gate:** enough real photos, hours and menu items? If not, skip and remember | `gates.py` | none |
| Hallmark: deal 3 themes, draw a page shape for each | `hallmark.py` (scripts) | none |
| Direction: pick the theme, plan the page, write outreach copy | `hallmark.py` prompts | Sonnet |
| Scaffold tokens, build `page.tsx` + `page.css` | `daemon.py` | Sonnet |
| Check: `tsc` + render on a local `next dev`, fix up to 2 times | `site_builder.py` | Sonnet (fixes) |
| Sweep: Hallmark `sloplint` (static + render tiers), one fix batch | `hallmark.py` | Sonnet (fixes) |
| Placeholder sweep: remove any "to be added" style text, one fix batch | `gates.py`, `daemon.py` | Sonnet (fix) |
| Finish review: Hallmark `review-finish.md` on the screenshots, one fix batch, then a second review | `daemon.py` | Sonnet |
| **Finish gate:** live only with a `ship` verdict, no open sloplint FAILs, no placeholders; otherwise held on `review/<slug>` | `gates.py` | none |
| Publish: one GitHub commit to `main` via the API, wait for Vercel, write the Notion record | `site_builder.py`, `crm.py` | none |
| Prepare outreach: find a contact email, write the first email and nudge; status `Review concept` | `outreach.py` | none |

Step models live in `STEP_MODELS` in `llm.py` and can be overridden per step with `AGENCY_MODEL_<STEP>` env vars.

## Outreach

The laptop prepares; Google sends. Notion is the hand-off between them.

- `outreach.py` (laptop): finds the contact email on the business's own site, fills `outreach_templates.md`, sets the lead's `Outreach Status` to `Queued`. When a lead is `Replied`, Haiku sorts the reply and Sonnet drafts an answer (`Draft ready`). Never states prices or dates; leaves `[placeholders]`.
- `apps_script/Code.gs` (Google Apps Script, runs every 15 minutes in the owner's Google account): schedules first emails (Tue-Thu, 2:30-4pm for food businesses, 9:30-11am otherwise, max 5/day), sends from Gmail, nudges once after 5 business days, detects replies, bounces, out-of-office and opt-outs, turns drafts into Gmail drafts in the thread, and @mentions the owner in Notion for phone push notifications. Test mode sends everything to the owner (15-minute nudges); `goLive()` switches to real sending. Setup steps: `apps_script/SETUP.md`.
- **No email goes out without your OK.** A new lead's email waits as `Review concept`; you set `Queued` in Notion when the page and email look right. Every reply the system drafts also waits for you to press send in Gmail. `goLive()` puts test leads back to `Review concept`, not `Queued`.
- Every email carries the CAN-SPAM footer (mailing address + opt-out), and "no thanks" replies are suppressed for good.

## Quality and approval gates

`gates.py` holds three gates, each tunable with env vars:

1. **Material** (before any design work): at least `AGENCY_MIN_PHOTOS` real photos (default 3), opening hours (`AGENCY_REQUIRE_HOURS`, default on) and `AGENCY_MIN_MENU_ITEMS` menu items (default 3). A thin lead is skipped and listed in `.work/skipped.json`, so later campaigns don't spend Claude usage on it again; delete its entry to reconsider it. The build prompt also tells the designer to leave out anything it has no facts for rather than show a placeholder.
2. **Finish** (after the build): the page goes live only if a fresh finish review says `ship`, no sloplint FAILs are open and no visitor-facing placeholder text is left. Otherwise it is committed to a `review/<slug>` branch (a Vercel preview, not production), logged in Notion as `Held for review` with Outreach Status `Needs you`, and you get an @mention with the reasons. The dashboard's "Held for your review" list has an Approve button that merges the branch and prepares the email.
3. **Approval** (before any email): see Outreach above. Set `AGENCY_APPROVAL_STATUS=Queued` only if you ever want the old automatic sending back.

## Dashboard

`dashboard/` is served by the daemon at http://localhost:8420: start a campaign, follow the latest run, approve pages the gate held back, see Claude usage by step and model (from `.work/usage.jsonl`, recorded by `usage.py`), Google Places call counts, and the activity log. Built with Hallmark (Dusk theme, app-screen scope).

## Files

| File | What it does |
|---|---|
| `daemon.py` | FastAPI app: campaign loop, build steps, gates, publish, API (`/api/campaigns`, `/api/stream`, `/api/usage`, `/api/held`, `/api/held/<slug>/approve`, `/api/outreach/backfill`), dashboard |
| `llm.py` | Runs Claude Code headless per step, parses structured output, records usage, stops on the plan limit |
| `hallmark.py` | Hallmark scripts (deal, draw, scaffold, sloplint, log), font loading, the prompts built from Hallmark's references |
| `site_builder.py` | Dev server, page checks, GitHub commits through the Git Data API, preview URLs |
| `scrape.py` | Website scrape, phone screenshot of the current site (local Chrome), Places photos |
| `crm.py` | Notion records, updates, queries, @mention notifications |
| `gates.py` | The material, finish and approval gates and their thresholds |
| `outreach.py` | Contact discovery, email composition, reply triage and drafting |
| `schemas.py` | Pydantic schemas for every structured model output |
| `usage.py` | Usage ledger and the dashboard's breakdown |
| `apps_script/` | The Google Apps Script and its manifest |
| `outreach_templates.md` | Email wording, editable |

## Local-only (git-ignored)

`.env` (keys and the owner's mailing address), `.venv/` (Python), `tools/node_modules/` (pinned Claude Code CLI and puppeteer-core; reinstall with `npm ci` in `tools/`), `.work/` (run data, usage ledger, suppression list), `.hallmark/` (Hallmark's rotation log).

`.env` keys: `NOTION_API_KEY`, `NOTION_DATABASE_ID`, `GOOGLE_MAPS_API_KEY`, `GITHUB_TOKEN`, `GITHUB_REPO`, `VERCEL_PROJECT_NAME`, `VERCEL_SCOPE`, `CLAUDE_CODE_OAUTH_TOKEN`, `OUTREACH_FIRST_NAME`, `OUTREACH_MAILING_ADDRESS`. `GEMINI_API_KEY` is unused.

## Open items

- Contact discovery misses sites that render in the browser, Cloudflare-hidden emails and contact-form-only sites; proposed fixes (headless render fallback, decoding, saving social/form/phone links) are not built.
- Outreach Phase 2 (per-lead demo view tracking on Vercel) and Phase 3 (dashboard outreach panel) are not built.
- The candidate pool is 6 per requested site (max 20); with strict qualification a campaign can end with no sites.
- `next dev` runs inside this repo folder during campaigns; `control-plane/` is excluded from `tsconfig.json` so type checks and Vercel builds ignore it.
