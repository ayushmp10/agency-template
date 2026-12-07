"""Notion CRM: duplicate check before work starts, and the lead record after."""

import os

from notion_client import AsyncClient

notion = AsyncClient(auth=os.environ["NOTION_API_KEY"])
_data_source_id: str | None = None


async def _source() -> str:
    global _data_source_id
    if not _data_source_id:
        db = await notion.databases.retrieve(database_id=os.environ["NOTION_DATABASE_ID"])
        _data_source_id = db["data_sources"][0]["id"]
    return _data_source_id


async def find_existing(business_name: str) -> str | None:
    """Return the Status of an existing record for this business, or None."""
    res = await notion.data_sources.query(
        data_source_id=await _source(),
        filter={"property": "Business Name", "title": {"equals": business_name}},
        page_size=1,
    )
    for page in res.get("results", []):
        status = (page["properties"].get("Status") or {}).get("select") or {}
        return status.get("name", "Exists")
    return None


def _text(content: str) -> list[dict]:
    # Notion caps one text object at 2000 characters.
    return [{"type": "text", "text": {"content": content[i:i + 1900]}} for i in range(0, len(content), 1900)][:50] or [
        {"type": "text", "text": {"content": ""}}
    ]


def _heading(t: str) -> dict:
    return {"object": "block", "type": "heading_2", "heading_2": {"rich_text": _text(t)}}


def _para(t: str) -> dict:
    return {"object": "block", "type": "paragraph", "paragraph": {"rich_text": _text(t)}}


def _bullets(items: list[str]) -> list[dict]:
    return [{"object": "block", "type": "bulleted_list_item", "bulleted_list_item": {"rich_text": _text(i)}} for i in items]


async def create_record(
    *, name: str, website: str | None, preview_url: str, live: bool, summary: str,
    qualification: dict, audit_points: list[str], email: str, ig_dm: str,
    design_summary: str, review_notes: list[str], run_notes: list[str], status: str | None = None,
) -> str:
    children = [
        {
            "object": "block", "type": "callout",
            "callout": {
                "icon": {"emoji": "🎯"},
                "rich_text": _text(
                    f"Why chosen ({qualification['opportunity_score']}/10, "
                    f"{qualification['primary_deficiency'].replace('_', ' ').lower()}): {qualification['justification']}\n\n"
                    f"Pitch: {qualification['target_client_pitch']}"
                ),
            },
        },
        _heading("Email draft"), _para(email),
        _heading("Instagram DM"), _para(ig_dm),
        _heading("Problems with their current presence"), *_bullets(audit_points),
        _heading("Design direction"), _para(design_summary),
    ]
    if review_notes:
        children += [_heading("Automated design review"), *_bullets(review_notes)]
    children += [_heading("Run log"), *_bullets(run_notes)]

    page = await notion.pages.create(
        parent={"data_source_id": await _source()},
        properties={
            "Business Name": {"title": [{"text": {"content": name}}]},
            "Status": {"select": {"name": status or ("Demo Ready" if live else "Demo Deploying")}},
            "Current Site": {"url": website},
            "Preview URL": {"url": preview_url},
            "Audit & Outreach": {"rich_text": _text(summary[:1900])},
        },
        children=children,
    )
    return page["id"]


# ---- outreach helpers -------------------------------------------------------
def prop_text(page: dict, name: str) -> str:
    p = page["properties"].get(name) or {}
    t = p.get("type")
    if t in ("rich_text", "title"):
        return "".join(x["plain_text"] for x in p[t])
    if t == "select":
        return (p["select"] or {}).get("name", "")
    if t in ("url", "email"):
        return p[t] or ""
    return ""


def rich(value: str) -> dict:
    return {"rich_text": _text(value)}


async def update(page_id: str, properties: dict) -> None:
    await notion.pages.update(page_id=page_id, properties=properties)


async def query(filter: dict, page_size: int = 50) -> list[dict]:
    res = await notion.data_sources.query(data_source_id=await _source(), filter=filter, page_size=page_size)
    return res.get("results", [])


_owner_id: str | None = None


async def notify(page_id: str, message: str) -> None:
    """A comment that @mentions you on the lead's page: the Notion app pushes it to your phone."""
    global _owner_id
    if _owner_id is None:
        users = await notion.users.list()
        people = [u for u in users["results"] if u["type"] == "person"]
        _owner_id = people[0]["id"] if people else ""
    parts = ([{"type": "mention", "mention": {"user": {"id": _owner_id}}}, {"type": "text", "text": {"content": " "}}] if _owner_id else [])
    parts.append({"type": "text", "text": {"content": message[:1900]}})
    try:
        await notion.comments.create(parent={"page_id": page_id}, rich_text=parts)
    except Exception as e:  # a missing comment permission must never block outreach
        print(f"Notion notification failed ({str(e)[:120]}): {message[:120]}", flush=True)
