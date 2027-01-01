import hashlib
import json
import os
import time
from urllib.parse import urljoin

import requests
from playwright.sync_api import sync_playwright

WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
SEEN_FILE = "seen_deals.json"
MAX_SEEN_HISTORY = 1000
MAX_ALERTS_PER_SITE = 10

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


def make_id(site_key: str, unique_str: str) -> str:
    return f"{site_key}:{hashlib.sha256(unique_str.encode('utf-8')).hexdigest()[:16]}"


def load_seen() -> tuple[list[str], bool]:
    if not os.path.exists(SEEN_FILE):
        return [], True
    try:
        with open(SEEN_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else [], False
    except Exception:
        return [], True


def save_seen(seen_list: list[str]) -> None:
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(seen_list[-MAX_SEEN_HISTORY:], f, ensure_ascii=False, indent=2)


def send_discord_message(payload: dict) -> None:
    if not WEBHOOK_URL:
        raise RuntimeError("Variable DISCORD_WEBHOOK_URL manquante.")
    resp = requests.post(WEBHOOK_URL, json=payload, timeout=15)
    if resp.status_code == 429:
        retry_after = float(resp.json().get("retry_after", 2))
        time.sleep(retry_after + 0.5)
        resp = requests.post(WEBHOOK_URL, json=payload, timeout=15)
    resp.raise_for_status()


def send_deal_alert(deal: dict) -> None:
    color = 0xFF6B00 if deal["source"] == "Ratsland" else 0x2563EB
    embed = {
        "title": deal["title"][:250],
        "url": deal["url"],
        "color": color,
        "footer": {"text": f"Source : {deal['source']}"},
    }
    if deal.get("details"):
        embed["description"] = deal["details"][:400]
    if deal.get("image") and deal["image"].startswith("http"):
        embed["thumbnail"] = {"url": deal["image"]}

    send_discord_message({"embeds": [embed]})
    time.sleep(1.2)


def scrape_ratsland(page) -> list[dict]:
    base_url = "https://ratsland.fr"
    deals = []
    seen_urls = set()

    try:
        page.goto(base_url, wait_until="networkidle", timeout=45000)
        page.wait_for_timeout(2500)

        raw_items = page.evaluate(
            """() => {
                const links = Array.from(document.querySelectorAll('a[href*="/deal/"]'));
                return links.map(a => {
                    const card = a.closest('article, [class*="card"], [class*="deal"], li, div') || a;
                    const titleEl = a.querySelector('h1, h2, h3, h4') || card.querySelector('h1, h2, h3, h4');
                    const imgEl = a.querySelector('img') || card.querySelector('img');
                    const text = (a.innerText || card.innerText || '').trim().replace(/\\s+/g, ' ');
                    return {
                        href: a.getAttribute('href') || '',
                        title: titleEl ? titleEl.innerText.trim() : text.slice(0, 140),
                        details: text.slice(0, 300),
                        image: imgEl ? (imgEl.getAttribute('src') || imgEl.getAttribute('data-src') || '') : ''
                    };
                });
            }"""
        )

        for item in raw_items:
            href = item.get("href", "").strip()
            if not href:
                continue
            full_url = urljoin(base_url, href).split("?")[0]
            if full_url in seen_urls:
                continue
            seen_urls.add(full_url)

            title = item.get("title") or "Nouveau deal Ratsland"
            image = urljoin(base_url, item["image"]) if item.get("image") else ""
            deals.append(
                {
                    "id": make_id("ratsland", full_url),
                    "source": "Ratsland",
                    "title": title,
                    "details": item.get("details", ""),
                    "url": full_url,
                    "image": image,
                }
            )
    except Exception as e:
        print(f"[ERREUR Ratsland] {e}")

    print(f"[Ratsland] {len(deals)} deals détectés.")
    return deals


def scrape_raideals(page) -> list[dict]:
    base_url = "https://raideals.eu/#deals"
    deals = []
    seen_keys = set()

    try:
        page.goto(base_url, wait_until="networkidle", timeout=45000)
        page.wait_for_timeout(3500)

        raw_items = page.evaluate(
            """() => {
                const root = document.querySelector('#deals') || document.querySelector('main') || document.body;
                const selectors = [
                    'article',
                    '[class*="deal"]',
                    '[class*="card"]',
                    '[class*="product"]',
                    '[class*="offer"]',
                    'a[href]'
                ];

                let nodes = [];
                for (const sel of selectors) {
                    const found = Array.from(root.querySelectorAll(sel)).filter(el => {
                        const txt = (el.innerText || '').trim();
                        return txt.length >= 12 && txt.length <= 800;
                    });
                    if (found.length >= 2) {
                        nodes = found;
                        break;
                    }
                }

                return nodes.map(node => {
                    const linkEl = node.tagName === 'A' ? node : node.querySelector('a[href]');
                    const titleEl = node.querySelector('h1, h2, h3, h4, strong');
                    const imgEl = node.querySelector('img');
                    const text = (node.innerText || '').trim().replace(/\\s+/g, ' ');
                    return {
                        href: linkEl ? (linkEl.getAttribute('href') || '') : '',
                        title: titleEl ? titleEl.innerText.trim() : text.slice(0, 140),
                        details: text.slice(0, 300),
                        image: imgEl ? (imgEl.getAttribute('src') || imgEl.getAttribute('data-src') || '') : ''
                    };
                });
            }"""
        )

        for item in raw_items:
            title = (item.get("title") or "").strip()
            if len(title) < 5:
                continue
            href = (item.get("href") or "").strip()
            full_url = urljoin("https://raideals.eu/", href) if href and not href.startswith("#") else base_url
            unique_key = full_url if full_url != base_url else title.lower()
            if unique_key in seen_keys:
                continue
            seen_keys.add(unique_key)

            image = urljoin("https://raideals.eu/", item["image"]) if item.get("image") else ""
            deals.append(
                {
                    "id": make_id("raideals", unique_key),
                    "source": "Raideals",
                    "title": title,
                    "details": item.get("details", ""),
                    "url": full_url,
                    "image": image,
                }
            )
    except Exception as e:
        print(f"[ERREUR Raideals] {e}")

    print(f"[Raideals] {len(deals)} deals détectés.")
    return deals


def main() -> None:
    seen_list, is_first_run = load_seen()
    seen_set = set(seen_list)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(user_agent=USER_AGENT, locale="fr-FR")
        page = context.new_page()

        ratsland_deals = scrape_ratsland(page)
        raideals_deals = scrape_raideals(page)

        browser.close()

    all_deals = ratsland_deals + raideals_deals

    if is_first_run:
        for d in all_deals:
            if d["id"] not in seen_set:
                seen_list.append(d["id"])
                seen_set.add(d["id"])
        save_seen(seen_list)
        send_discord_message(
            {
                "content": (
                    f"✅ **Veille Deals activée !**\n"
                    f"• Ratsland : **{len(ratsland_deals)}** deals mémorisés\n"
                    f"• Raideals : **{len(raideals_deals)}** deals mémorisés\n"
                    f"Les prochains nouveaux deals apparaîtront ici automatiquement."
                )
            }
        )
        return

    new_by_source = {"Ratsland": [], "Raideals": []}
    for deal in all_deals:
        if deal["id"] not in seen_set:
            seen_list.append(deal["id"])
            seen_set.add(deal["id"])
            new_by_source[deal["source"]].append(deal)

    total_sent = 0
    for source, new_deals in new_by_source.items():
        # Envoie les plus récents en dernier pour un ordre de lecture naturel
        for deal in reversed(new_deals[:MAX_ALERTS_PER_SITE]):
            send_deal_alert(deal)
            total_sent += 1

    if total_sent > 0 or len(seen_list) != len(set(seen_list)):
        save_seen(seen_list)

    print(f"Terminé : {total_sent} nouvelle(s) alerte(s) envoyée(s).")


if __name__ == "__main__":
    main()
