import hashlib
import json
import os
import re
import sys
import time
from urllib.parse import urljoin

import requests
from playwright.sync_api import sync_playwright

try:
    sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass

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
        "color": color,
        "footer": {"text": f"Source : {deal['source']}"},
    }
    if deal.get("url") and deal["url"].startswith("http"):
        embed["url"] = deal["url"]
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
            r"""() => {
                const links = Array.from(document.querySelectorAll('a[href*="/deal/"]'));
                return links.map(a => {
                    const card = a.closest('article, [class*="card"], [class*="deal"], li, div') || a;
                    const titleEl = a.querySelector('h1, h2, h3, h4') || card.querySelector('h1, h2, h3, h4');
                    const imgEl = a.querySelector('img') || card.querySelector('img');
                    const text = (a.innerText || card.innerText || '').trim().replace(/\s+/g, ' ');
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


def extract_deals_from_json(data, base_url: str) -> list[dict]:
    title_keys = ("title", "titre", "name", "nom", "product_name", "deal_title", "headline")
    url_keys = ("url", "link", "lien", "deal_url", "href", "affiliate_url", "redirect_url", "product_url")
    price_keys = ("price", "prix", "current_price", "deal_price", "new_price", "sale_price", "promo_price")
    old_price_keys = ("old_price", "original_price", "ancien_prix", "regular_price", "retail_price")
    image_keys = ("image", "img", "image_url", "thumbnail", "photo", "picture", "cover", "imageUrl")
    hint_keys = price_keys + old_price_keys + ("discount", "reduction", "promo", "merchant", "store", "boutique", "shop")

    found = []

    def first_val(d: dict, keys: tuple[str, ...]):
        for k in keys:
            if k in d and d[k] not in (None, "", []):
                return d[k]
        return None

    def walk(obj, depth: int = 0) -> None:
        if depth > 5:
            return
        if isinstance(obj, list):
            dict_items = [x for x in obj if isinstance(x, dict)]
            if len(dict_items) >= 2:
                candidates = []
                for item in dict_items:
                    title = first_val(item, title_keys)
                    if not isinstance(title, str) or len(title.strip()) < 4:
                        continue
                    has_hint = any(k in item and item[k] not in (None, "") for k in hint_keys)
                    has_url_or_img = bool(first_val(item, url_keys) or first_val(item, image_keys))
                    if has_hint or has_url_or_img:
                        candidates.append(item)

                if len(candidates) >= 2:
                    for item in candidates:
                        title = str(first_val(item, title_keys)).strip()
                        raw_url = first_val(item, url_keys)
                        raw_img = first_val(item, image_keys)
                        price = first_val(item, price_keys)
                        old_price = first_val(item, old_price_keys)
                        item_id = item.get("id") or item.get("_id") or item.get("slug")

                        full_url = base_url
                        if isinstance(raw_url, str) and raw_url.strip():
                            full_url = urljoin("https://raideals.eu/", raw_url.strip())

                        image = ""
                        if isinstance(raw_img, str) and raw_img.strip():
                            image = urljoin("https://raideals.eu/", raw_img.strip())

                        details_parts = []
                        if price is not None:
                            details_parts.append(f"Prix : {price}" + ("" if "€" in str(price) else " €"))
                        if old_price is not None:
                            details_parts.append(f"Ancien prix : {old_price}" + ("" if "€" in str(old_price) else " €"))
                        desc = item.get("description") or item.get("summary") or item.get("merchant") or item.get("store")
                        if isinstance(desc, str) and desc.strip():
                            details_parts.append(desc.strip()[:220])

                        unique_key = str(item_id) if item_id else (full_url if full_url != base_url else title.lower())
                        found.append(
                            {
                                "id": make_id("raideals", unique_key),
                                "source": "Raideals",
                                "title": title,
                                "details": " • ".join(details_parts),
                                "url": full_url,
                                "image": image,
                            }
                        )
            for elem in obj[:50]:
                if isinstance(elem, (dict, list)):
                    walk(elem, depth + 1)
        elif isinstance(obj, dict):
            for v in obj.values():
                if isinstance(v, (dict, list)):
                    walk(v, depth + 1)

    walk(data)

    deduped = []
    seen_ids = set()
    for d in found:
        if d["id"] not in seen_ids:
            seen_ids.add(d["id"])
            deduped.append(d)
    return deduped


def scrape_raideals(page) -> list[dict]:
    base_url = "https://raideals.eu/#deals"
    deals = []
    seen_keys = set()
    json_deals = []
    json_urls = []

    def handle_response(resp):
        try:
            ctype = (resp.headers.get("content-type") or "").lower()
            if "json" not in ctype:
                return
            url = resp.url
            if any(skip in url.lower() for skip in ("google", "analytics", "gtag", "facebook", "fonts", "sentry")):
                return
            json_urls.append(url)
            data = resp.json()
            extracted = extract_deals_from_json(data, base_url)
            if extracted:
                json_deals.extend(extracted)
        except Exception:
            pass

    page.on("response", handle_response)

    try:
        page.goto(base_url, wait_until="domcontentloaded", timeout=45000)
        try:
            page.wait_for_load_state("networkidle", timeout=12000)
        except Exception:
            pass
        page.wait_for_timeout(3000)

        # Tente de fermer une éventuelle bannière de cookies
        for label in ("Tout accepter", "Accepter", "J'accepte", "Accept all", "Accept"):
            try:
                btn = page.get_by_role("button", name=re.compile(f"^{re.escape(label)}$", re.I))
                if btn.count() > 0 and btn.first.is_visible():
                    btn.first.click(timeout=1500)
                    page.wait_for_timeout(800)
                    break
            except Exception:
                pass

        # Fait défiler la page pour déclencher un éventuel chargement dynamique
        for ratio in (0.35, 0.7, 1.0):
            page.evaluate(f"window.scrollTo(0, document.body.scrollHeight * {ratio});")
            page.wait_for_timeout(900)
        page.wait_for_timeout(1500)

        # 1. Priorité aux deals interceptés depuis les réponses JSON du site
        if len(json_deals) >= 2:
            for d in json_deals:
                if d["id"] not in seen_keys:
                    seen_keys.add(d["id"])
                    deals.append(d)
            print(f"[Raideals] {len(deals)} deals détectés (via API JSON).")
            return deals

        # 2. Sinon, analyse intelligente du DOM (cartes classiques ou Tailwind avec prix en €)
        raw_items = page.evaluate(
            r"""() => {
                const anchor = document.querySelector('#deals');
                let root = document.body;
                if (anchor && (anchor.innerText || '').trim().length > 200) {
                    root = anchor;
                } else if (anchor && anchor.nextElementSibling && (anchor.nextElementSibling.innerText || '').trim().length > 200) {
                    root = anchor.nextElementSibling;
                } else if (document.querySelector('main') && (document.querySelector('main').innerText || '').trim().length > 200) {
                    root = document.querySelector('main');
                }

                const cleanText = el => (el.innerText || '').trim().replace(/\s+/g, ' ');
                let nodes = [];

                // Stratégie A : balises ou classes usuelles
                const selectors = [
                    'article',
                    '[class*="deal"]',
                    '[class*="card"]',
                    '[class*="offer"]',
                    '[class*="product"]',
                    '[class*="item"]'
                ];
                for (const sel of selectors) {
                    const found = Array.from(root.querySelectorAll(sel)).filter(el => {
                        const txt = cleanText(el);
                        return txt.length >= 15 && txt.length <= 900 && !el.closest('header, nav, footer');
                    });
                    // Retire les conteneurs parents qui englobent d'autres cartes trouvées
                    const leafCards = found.filter(el => !found.some(other => other !== el && el.contains(other)));
                    if (leafCards.length >= 2) {
                        nodes = leafCards;
                        break;
                    }
                }

                // Stratégie B : repérage par prix (€) + cartes répétitives (efficace sur Tailwind CSS)
                if (nodes.length < 2) {
                    const priceRegex = /(\d[\d\s.,]*\s*€|€\s*\d)/;
                    const priceEls = Array.from(root.querySelectorAll('*')).filter(el => {
                        if (el.children.length > 2) return false;
                        const txt = cleanText(el);
                        return txt.length > 0 && txt.length <= 40 && priceRegex.test(txt) && !el.closest('header, nav, footer');
                    });

                    const cardSet = new Set();
                    for (const pEl of priceEls) {
                        let cur = pEl.parentElement;
                        for (let step = 0; step < 6 && cur && cur !== root && cur !== document.body; step++) {
                            const txt = cleanText(cur);
                            if (txt.length >= 25 && txt.length <= 900 && cur.parentElement) {
                                const sameTagSiblings = Array.from(cur.parentElement.children).filter(
                                    s => s.tagName === cur.tagName && cleanText(s).length >= 20
                                );
                                if (sameTagSiblings.length >= 2) {
                                    cardSet.add(cur);
                                    break;
                                }
                            }
                            cur = cur.parentElement;
                        }
                    }
                    const candidates = Array.from(cardSet);
                    const leafCards = candidates.filter(el => !candidates.some(other => other !== el && el.contains(other)));
                    if (leafCards.length >= 2) {
                        nodes = leafCards;
                    }
                }

                // Stratégie C : liens de deals en dernier recours
                if (nodes.length < 2) {
                    nodes = Array.from(root.querySelectorAll('a[href]')).filter(a => {
                        const txt = cleanText(a);
                        const href = a.getAttribute('href') || '';
                        return txt.length >= 15 && txt.length <= 400 && !href.startsWith('#') && !a.closest('header, nav, footer');
                    });
                }

                return nodes.map(node => {
                    const linkEl = node.tagName === 'A' ? node : node.querySelector('a[href]:not([href^="#"])');
                    const titleEl = node.querySelector('h1, h2, h3, h4, h5, strong, [class*="title"], [class*="name"]');
                    const imgEl = node.querySelector('img');
                    const text = cleanText(node);
                    const lines = (node.innerText || '').split('\n').map(l => l.trim()).filter(l => l.length >= 4);
                    const fallbackTitle = lines.find(l => !/^[\d\s.,€%-]+$/.test(l)) || text.slice(0, 140);
                    return {
                        href: linkEl ? (linkEl.getAttribute('href') || '') : '',
                        title: titleEl && cleanText(titleEl).length >= 4 ? cleanText(titleEl) : fallbackTitle,
                        details: text.slice(0, 320),
                        image: imgEl ? (imgEl.getAttribute('src') || imgEl.getAttribute('data-src') || '') : ''
                    };
                });
            }"""
        )

        for item in raw_items:
            title = (item.get("title") or "").strip()
            if len(title) < 4:
                continue
            href = (item.get("href") or "").strip()
            if href and not href.startswith("#") and not href.startswith("javascript:"):
                full_url = urljoin("https://raideals.eu/", href)
            else:
                full_url = base_url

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

        # Diagnostic automatique uniquement si 0 deal détecté
        if len(deals) == 0:
            diag = page.evaluate(
                r"""() => {
                    const anchor = document.querySelector('#deals');
                    const bodyText = (document.body ? document.body.innerText : '').trim().replace(/\s+/g, ' ');
                    const euroMatches = bodyText.match(/€/g) || [];
                    return {
                        title: document.title,
                        url: location.href,
                        hasDealsAnchor: Boolean(anchor),
                        anchorTag: anchor ? anchor.tagName : null,
                        anchorTextLen: anchor ? (anchor.innerText || '').trim().length : 0,
                        euroCount: euroMatches.length,
                        iframes: document.querySelectorAll('iframe').length,
                        bodySample: bodyText.slice(0, 350)
                    };
                }"""
            )
            print(f"[DIAG Raideals] {json.dumps(diag, ensure_ascii=False)}")
            if json_urls:
                print(f"[DIAG Raideals JSON URLs] {json_urls[:8]}")

    except Exception as e:
        print(f"[ERREUR Raideals] {e}")
    finally:
        try:
            page.remove_listener("response", handle_response)
        except Exception:
            pass

    print(f"[Raideals] {len(deals)} deals détectés.")
    return deals


def main() -> None:
    seen_list, is_first_run = load_seen()
    seen_set = set(seen_list)

    has_ratsland_seen = any(s.startswith("ratsland:") for s in seen_list)
    has_raideals_seen = any(s.startswith("raideals:") for s in seen_list)

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"],
        )
        context = browser.new_context(
            user_agent=USER_AGENT,
            locale="fr-FR",
            viewport={"width": 1366, "height": 900},
        )
        context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
        page = context.new_page()

        ratsland_deals = scrape_ratsland(page)
        raideals_deals = scrape_raideals(page)

        browser.close()

    if is_first_run:
        for d in ratsland_deals + raideals_deals:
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

    state_changed = False
    deals_by_source = {
        "Ratsland": (ratsland_deals, has_ratsland_seen),
        "Raideals": (raideals_deals, has_raideals_seen),
    }

    total_sent = 0
    for source, (source_deals, already_initialized) in deals_by_source.items():
        if not source_deals:
            continue

        # Si une source (ex. Raideals) commence tout juste à être détectée, on mémorise sans spammer
        if not already_initialized:
            added = 0
            for d in source_deals:
                if d["id"] not in seen_set:
                    seen_list.append(d["id"])
                    seen_set.add(d["id"])
                    added += 1
            if added > 0:
                state_changed = True
                send_discord_message(
                    {
                        "content": (
                            f"✅ **{source} activé !** **{added}** deals mémorisés.\n"
                            f"Les prochains nouveaux deals de {source} apparaîtront ici automatiquement."
                        )
                    }
                )
            continue

        new_deals = []
        for deal in source_deals:
            if deal["id"] not in seen_set:
                seen_list.append(deal["id"])
                seen_set.add(deal["id"])
                new_deals.append(deal)
                state_changed = True

        for deal in reversed(new_deals[:MAX_ALERTS_PER_SITE]):
            send_deal_alert(deal)
            total_sent += 1

    if state_changed:
        save_seen(seen_list)

    print(f"Terminé : {total_sent} nouvelle(s) alerte(s) envoyée(s).")


if __name__ == "__main__":
    main()
