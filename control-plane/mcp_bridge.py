import httpx
from fastmcp import FastMCP

mcp = FastMCP("AgencyCommandCenter")
DAEMON_URL = "http://127.0.0.1:8420"


@mcp.tool()
async def launch_agency_campaign(search_query: str, max_leads: int = 5) -> str:
    """Triggers a zero-compute background run for local businesses and streams progress on http://localhost:8420."""
    async with httpx.AsyncClient() as http:
        r = await http.post(
            f"{DAEMON_URL}/api/campaigns",
            params={"query": search_query, "max_leads": max_leads},
        )
        data = r.json()
        return f"Campaign {data['job_id']} queued for '{search_query}'. Watch live at http://localhost:8420 or check Notion."


if __name__ == "__main__":
    mcp.run()
