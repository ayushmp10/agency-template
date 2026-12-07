"""Checking, screenshotting and publishing generated pages.

Per lead this replaces the old full `next build` (which got slower with every
preview) with two fast checks:
  1. `tsc --noEmit` - the type errors that would fail Vercel's build,
  2. a request to a long-running `next dev` server, which compiles only the
     one route and reports compile errors as an HTTP 500.
Vercel still runs the full production build after each push.
"""

import asyncio
import base64
import os
import signal
import re
import time
from pathlib import Path

import httpx

# control-plane/ lives inside the Next.js site repo, so the site is its parent folder.
TEMPLATE_DIR = Path(os.environ.get("AGENCY_TEMPLATE_DIR", Path(__file__).resolve().parent.parent))
PREVIEWS_DIR = TEMPLATE_DIR / "src" / "app" / "(previews)"
NODE_BIN_DIR = os.environ.get("NODE_BIN_DIR", "/Users/ayushparambath/.nvm/versions/node/v24.13.0/bin")
DEV_PORT = int(os.environ.get("AGENCY_DEV_PORT", "3101"))
WORK_DIR = Path(__file__).parent / ".work"
DEV_LOG = WORK_DIR / "next-dev.log"



def _env() -> dict:
    return {**os.environ, "PATH": f"{NODE_BIN_DIR}:{os.environ.get('PATH', '')}", "NEXT_TELEMETRY_DISABLED": "1"}


# ------------------------------------------------------------ dev server
_dev_proc: asyncio.subprocess.Process | None = None


async def ensure_dev_server() -> None:
    global _dev_proc
    if _dev_proc and _dev_proc.returncode is None:
        return
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    log = open(DEV_LOG, "ab")
    _dev_proc = await asyncio.create_subprocess_exec(
        str(TEMPLATE_DIR / "node_modules" / ".bin" / "next"), "dev", "--port", str(DEV_PORT),
        cwd=str(TEMPLATE_DIR), env=_env(), stdout=log, stderr=log,
        start_new_session=True,  # its own process group, so stopping it stops its workers too
    )
    async with httpx.AsyncClient() as http:
        for _ in range(60):
            try:
                await http.get(f"http://localhost:{DEV_PORT}/", timeout=5.0)
                return
            except httpx.HTTPError:
                await asyncio.sleep(1)
    raise RuntimeError(f"next dev did not start on port {DEV_PORT}; see {DEV_LOG}")


async def stop_dev_server() -> None:
    global _dev_proc
    if _dev_proc and _dev_proc.returncode is None:
        try:
            os.killpg(_dev_proc.pid, signal.SIGTERM)
            await asyncio.wait_for(_dev_proc.wait(), timeout=10)
        except (ProcessLookupError, asyncio.TimeoutError):
            try:
                os.killpg(_dev_proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    _dev_proc = None


def _tail(path: Path, chars: int = 2500) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[-chars:]
    except FileNotFoundError:
        return ""


# ---------------------------------------------------------------- checks
async def check_page(slug: str) -> tuple[bool, str]:
    """Type-check and render one preview. Returns (ok, error_text_for_the_fixer)."""
    proc = await asyncio.create_subprocess_exec(
        str(TEMPLATE_DIR / "node_modules" / ".bin" / "tsc"), "--noEmit", "--pretty", "false", "-p", ".",
        cwd=str(TEMPLATE_DIR), env=_env(), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    out, _ = await proc.communicate()
    if proc.returncode != 0:
        lines = out.decode("utf-8", "replace").splitlines()
        mine = [l for l in lines if f"/{slug}/" in l]
        if mine:
            return False, "TypeScript errors:\n" + "\n".join(mine[:40])
        # Errors only in other files: not this page's fault; don't block it.

    await ensure_dev_server()
    mark = DEV_LOG.stat().st_size if DEV_LOG.exists() else 0
    async with httpx.AsyncClient() as http:
        try:
            r = await http.get(f"http://localhost:{DEV_PORT}/{slug}", timeout=180.0)
        except httpx.HTTPError as e:
            return False, f"Dev server request failed: {e}"
    if r.status_code == 200:
        return True, ""
    log = DEV_LOG.read_text(encoding="utf-8", errors="replace")[mark:] if DEV_LOG.exists() else ""
    return False, f"Page returned HTTP {r.status_code}. Next.js output:\n{log[-3000:] or _tail(DEV_LOG)}"


# ---------------------------------------------------------------- GitHub
def _gh_headers() -> dict:
    return {"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}", "Accept": "application/vnd.github+json"}


async def github_commit(http: httpx.AsyncClient, files: dict[str, str | bytes | None], message: str,
                        branch: str = "main") -> str:
    """Commit several files to a branch in ONE commit (one Vercel build).

    files maps repo path -> new content, or None to delete the path.
    A branch other than main is created from main's head if it doesn't exist yet;
    Vercel then builds it as a preview deployment, not production.
    """
    repo, h = os.environ["GITHUB_REPO"], _gh_headers()
    api = f"https://api.github.com/repos/{repo}/git"
    r = await http.get(f"{api}/ref/heads/{branch}", headers=h)
    if r.status_code == 404 and branch != "main":
        main_sha = (await http.get(f"{api}/ref/heads/main", headers=h)).json()["object"]["sha"]
        made = await http.post(f"{api}/refs", headers=h, json={"ref": f"refs/heads/{branch}", "sha": main_sha})
        made.raise_for_status()
        r = await http.get(f"{api}/ref/heads/{branch}", headers=h)
    r.raise_for_status()
    head_sha = r.json()["object"]["sha"]
    base_tree = (await http.get(f"{api}/commits/{head_sha}", headers=h)).json()["tree"]["sha"]

    tree = []
    for path, content in files.items():
        if content is None:
            tree.append({"path": path, "mode": "100644", "type": "blob", "sha": None})
            continue
        raw = content.encode("utf-8") if isinstance(content, str) else content
        blob = await http.post(f"{api}/blobs", headers=h, json={"content": base64.b64encode(raw).decode(), "encoding": "base64"})
        blob.raise_for_status()
        tree.append({"path": path, "mode": "100644", "type": "blob", "sha": blob.json()["sha"]})

    new_tree = await http.post(f"{api}/trees", headers=h, json={"base_tree": base_tree, "tree": tree})
    new_tree.raise_for_status()
    commit = await http.post(f"{api}/commits", headers=h, json={"message": message, "tree": new_tree.json()["sha"], "parents": [head_sha]})
    commit.raise_for_status()
    upd = await http.patch(f"{api}/refs/heads/{branch}", headers=h, json={"sha": commit.json()["sha"]})
    upd.raise_for_status()
    return commit.json()["sha"]


async def merge_branch(http: httpx.AsyncClient, branch: str, message: str) -> str:
    """Merge a review branch into main (one Vercel production build), then delete the branch."""
    repo, h = os.environ["GITHUB_REPO"], _gh_headers()
    r = await http.post(f"https://api.github.com/repos/{repo}/merges", headers=h,
                        json={"base": "main", "head": branch, "commit_message": message})
    if r.status_code == 204:
        sha = ""  # already merged
    else:
        r.raise_for_status()
        sha = r.json()["sha"]
    await http.delete(f"https://api.github.com/repos/{repo}/git/refs/heads/{branch}", headers=h)
    return sha


def review_branch(slug: str) -> str:
    return f"review/{slug}"


def branch_preview_url(slug: str) -> str:
    """Vercel's stable URL for a branch's latest preview build. Vercel shortens labels over
    63 characters with a hash we can't compute; then this returns "" and the GitHub
    compare link (which shows Vercel's preview link in its checks) is the way in."""
    project = os.environ.get("VERCEL_PROJECT_NAME", "agency-template")
    scope = os.environ.get("VERCEL_SCOPE", "").strip()
    branch = re.sub(r"[^a-z0-9-]", "-", review_branch(slug).lower())
    label = f"{project}-git-{branch}" + (f"-{scope}" if scope else "")
    return f"https://{label}.vercel.app/{slug}" if len(label) <= 63 else ""


def compare_url(slug: str) -> str:
    return f"https://github.com/{os.environ.get('GITHUB_REPO', '')}/compare/main...{review_branch(slug)}"


def preview_url(slug: str) -> str:
    custom = os.environ.get("CUSTOM_DOMAIN", "").strip().rstrip("/")
    if custom:
        return f"{custom if custom.startswith('http') else 'https://' + custom}/{slug}"
    project = os.environ.get("VERCEL_PROJECT_NAME", "agency-template")
    scope = os.environ.get("VERCEL_SCOPE", "").strip()
    return f"https://{project}-{scope}.vercel.app/{slug}" if scope else f"https://{project}.vercel.app/{slug}"


async def wait_for_live(http: httpx.AsyncClient, url: str, timeout_s: int = 300) -> bool:
    """Poll the public URL until Vercel has deployed it, so the CRM never gets a dead link."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            r = await http.get(url, timeout=15.0, follow_redirects=True)
            if r.status_code == 200:
                return True
        except httpx.HTTPError:
            pass
        await asyncio.sleep(15)
    return False


def page_repo_path(slug: str, name: str = "page.tsx") -> str:
    return f"src/app/(previews)/{slug}/{name}"


def safe_slug(slug: str) -> str:
    return re.sub(r"[^a-z0-9-]", "", slug)
