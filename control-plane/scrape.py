"""Finding and gathering facts about a business: website scrape, phone
screenshot of the current site, Google Places photos. No model calls here."""

import asyncio
import os
import re
import unicodedata
import urllib.parse

import httpx
from bs4 import BeautifulSoup

import usage


def slugify(name: str) -> str:
    normalized = unicodedata.normalize('NFKD', name).encode('ascii', 'ignore').decode('utf-8')
    return re.sub(r"[^a-z0-9]+", "-", normalized.lower()).strip("-")[:28]


def clean_scraped_img_url(curr_url: str, src: str) -> str:
    if not src:
        return ""
    full = urllib.parse.urljoin(curr_url, src.strip())
    if "/_next/image?url=" in full:
        try:
            raw_path = full.split("/_next/image?url=")[1].split("&")[0]
            unquoted = urllib.parse.unquote(raw_path)
            full = urllib.parse.urljoin(curr_url, unquoted)
        except Exception:
            pass
    return full


def is_valid_content_img(url: str) -> bool:
    if not url.startswith(("http://", "https://")):
        return False
    low = url.lower()
    if any(skip in low for skip in [".svg", "pixel", "favicon", "badge", "logo", "icon-", "avatar", "loader", "analytics"]):
        return False
    return True


async def scrape_comprehensive_website(http: httpx.AsyncClient, website_url: str) -> dict:
    """Recursively crawls target website (homepage + menu/services/about/catering subpages),
    extracting complete menu catalogs, dish/product photography, founder story, and ordering links."""
    if not website_url or website_url.strip() in ("", "NONE", "None"):
        return {"has_scraped_site": False, "pages": [], "all_discovered_images": [], "ordering_links": {}}

    if not website_url.startswith(("http://", "https://")):
        website_url = f"https://{website_url}"

    parsed_base = urllib.parse.urlparse(website_url)
    domain = parsed_base.netloc

    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
    }

    pages = {}
    discovered_images = []
    ordering_links = {}

    try:
        r = await http.get(website_url, headers=headers, follow_redirects=True, timeout=10.0)
        if r.status_code != 200:
            return {"has_scraped_site": False, "pages": [], "all_discovered_images": [], "ordering_links": {}}
    except Exception as e:
        return {"has_scraped_site": False, "error": str(e), "pages": [], "all_discovered_images": [], "ordering_links": {}}

    final_url = str(r.url)
    parsed_final = urllib.parse.urlparse(final_url)
    domain = parsed_final.netloc

    soup = BeautifulSoup(r.text, "html.parser")
    hp_title = soup.title.string.strip() if soup.title and soup.title.string else "Homepage"

    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        low_href = href.lower()
        if any(d in low_href for d in ["ubereats.com", "doordash.com", "grubhub.com", "toasttab.com", "chownow.com", "clover.com", "order.online"]):
            ordering_links["order_online"] = href
        elif any(rv in low_href for rv in ["opentable.com", "resy.com", "sevenrooms.com"]):
            ordering_links["reservations"] = href

    hp_imgs = []
    for img in soup.find_all("img"):
        src = img.get("src") or img.get("data-src") or ""
        clean = clean_scraped_img_url(final_url, src)
        if is_valid_content_img(clean):
            alt = img.get("alt", "").strip()[:60]
            item = {"url": clean, "alt": alt, "page": "Homepage"}
            hp_imgs.append(item)
            if item not in discovered_images:
                discovered_images.append(item)

    for tag in soup(["script", "style", "nav", "footer", "noscript"]): tag.decompose()
    pages[final_url] = {
        "url": final_url,
        "title": hp_title,
        "page_type": "homepage",
        "text": " ".join(soup.get_text().split())[:3500],
        "images": hp_imgs[:8],
    }

    keywords = ["menu", "food", "drink", "beverage", "product", "collection", "service", "offer", "price", "pricing", "about", "story", "history", "cater", "special", "item"]
    candidate_links = []

    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        full_href = urllib.parse.urljoin(final_url, href)
        p = urllib.parse.urlparse(full_href)
        if p.netloc == domain and p.path and p.path not in ("/", parsed_final.path):
            clean_link = f"{p.scheme}://{p.netloc}{p.path}"
            if any(kw in p.path.lower() for kw in keywords):
                if clean_link not in candidate_links and clean_link != final_url:
                    candidate_links.append(clean_link)

    async def fetch_page(url: str):
        try:
            sub_r = await http.get(url, headers=headers, follow_redirects=True, timeout=8.0)
            if sub_r.status_code == 200:
                sub_soup = BeautifulSoup(sub_r.text, "html.parser")
                sub_title = sub_soup.title.string.strip() if sub_soup.title and sub_soup.title.string else url

                for a in sub_soup.find_all("a", href=True):
                    href = a["href"].strip().lower()
                    if "order_online" not in ordering_links and any(d in href for d in ["ubereats.com", "doordash.com", "grubhub.com", "toasttab.com", "chownow.com"]):
                        ordering_links["order_online"] = a["href"].strip()
                    elif "reservations" not in ordering_links and any(rv in href for rv in ["opentable.com", "resy.com", "sevenrooms.com"]):
                        ordering_links["reservations"] = a["href"].strip()

                sub_imgs = []
                for img in sub_soup.find_all("img"):
                    src = img.get("src") or img.get("data-src") or ""
                    clean = clean_scraped_img_url(url, src)
                    if is_valid_content_img(clean):
                        alt = img.get("alt", "").strip()[:60]
                        item = {"url": clean, "alt": alt, "page": sub_title[:40]}
                        sub_imgs.append(item)
                        if item not in discovered_images:
                            discovered_images.append(item)

                sub_links = []
                for a in sub_soup.find_all("a", href=True):
                    href = a["href"].strip()
                    fhref = urllib.parse.urljoin(url, href)
                    p = urllib.parse.urlparse(fhref)
                    if p.netloc == domain and p.path and p.path not in ("/", parsed_final.path):
                        clean_l = f"{p.scheme}://{p.netloc}{p.path}"
                        if any(kw in p.path.lower() for kw in ["menu/", "food/", "category/", "product/", "item/"]):
                            sub_links.append(clean_l)

                for tag in sub_soup(["script", "style", "nav", "footer", "noscript"]): tag.decompose()
                page_type = "menu" if any(k in url.lower() for k in ["menu", "food", "product", "item"]) else "about" if any(k in url.lower() for k in ["about", "story"]) else "services"
                return url, {
                    "url": url,
                    "title": sub_title,
                    "page_type": page_type,
                    "text": " ".join(sub_soup.get_text().split())[:4500],
                    "images": sub_imgs[:10],
                }, sub_links
        except Exception:
            pass
        return url, None, []

    tier1_results = await asyncio.gather(*[fetch_page(u) for u in candidate_links[:6]])
    tier2_links = []
    for u, data, sub_links in tier1_results:
        if data:
            pages[u] = data
            for sl in sub_links:
                if sl not in pages and sl not in candidate_links and sl not in tier2_links:
                    tier2_links.append(sl)

    if tier2_links:
        tier2_results = await asyncio.gather(*[fetch_page(u) for u in tier2_links[:5]])
        for u, data, _ in tier2_results:
            if data:
                pages[u] = data

    return {
        "has_scraped_site": True,
        "site_title": hp_title,
        "total_pages_scraped": len(pages),
        "pages": list(pages.values()),
        "all_discovered_images": discovered_images[:25],
        "ordering_links": ordering_links,
    }


def sniff_image_mime(data: bytes, default: str = "image/jpeg") -> str:
    """Claude rejects images whose declared type does not match their bytes."""
    if data.startswith(b"\x89PNG"):
        return "image/png"
    if data.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return default


CHROME = os.environ.get("CHROME_BIN", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
IPHONE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1"
)


async def capture_phone_screenshot(url: str, out_path) -> bool:
    """Screenshot a business's current site as a phone sees it, with local Chrome.

    Headless Chrome on macOS can't lay out narrower than ~500px, so this uses a
    500px window with an iPhone user agent: still below every common tablet
    breakpoint, so sites serve their phone layout. Free and has no daily cap.
    """
    if not url:
        return False
    proc = await asyncio.create_subprocess_exec(
        CHROME, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--no-first-run",
        f"--user-agent={IPHONE_UA}", "--window-size=500,1100", "--virtual-time-budget=10000",
        f"--screenshot={out_path}", url,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        await asyncio.wait_for(proc.wait(), timeout=60)
    except asyncio.TimeoutError:
        proc.kill()
        return False
    try:
        return os.path.getsize(out_path) > 5000
    except OSError:
        return False


async def fetch_places_photos(
    http: httpx.AsyncClient, photos_raw: list, max_photos: int = 4
) -> tuple[list[dict], list[tuple[bytes, str]]]:
    """Real Google Places photos: public CDN URLs for the page, plus the image
    bytes so the Creative Director can look at them."""
    api_key = os.environ.get("GOOGLE_MAPS_API_KEY", "")
    photo_items: list[dict] = []
    photo_bytes: list[tuple[bytes, str]] = []

    async def one(ph: dict):
        name = ph.get("name")
        if not name:
            return None
        url = f"https://places.googleapis.com/v1/{name}/media?maxHeightPx=1200&maxWidthPx=1600&key={api_key}"
        usage.record("google_places_photo")
        try:
            r = await http.get(url, follow_redirects=True, timeout=12.0)
        except Exception as e:
            print(f"Error fetching Places photo {name}: {e}")
            return None
        if r.status_code != 200 or len(r.content) < 1000:
            return None
        clean_url = str(r.url).split("?key=")[0]
        author = "Photo from Google Maps"
        attributions = ph.get("authorAttributions", [])
        if attributions and attributions[0].get("displayName"):
            author = f"Photo by {attributions[0]['displayName']} (Google Maps)"
        return {"url": clean_url, "caption": author}, (r.content, sniff_image_mime(r.content))

    for res in await asyncio.gather(*[one(ph) for ph in photos_raw[:max_photos]]):
        if res:
            photo_items.append(res[0])
            photo_bytes.append(res[1])
    return photo_items, photo_bytes


async def download_images(http: httpx.AsyncClient, urls: list[str], limit: int) -> list[tuple[bytes, str]]:
    out = []
    for url in urls:
        if len(out) >= limit:
            break
        try:
            r = await http.get(url, follow_redirects=True, timeout=10.0)
            if r.status_code == 200 and 1000 < len(r.content) < 4_500_000:
                mime = sniff_image_mime(r.content, default="")
                if mime:
                    out.append((r.content, mime))
        except Exception:
            pass
    return out
