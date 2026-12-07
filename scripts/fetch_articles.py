#!/usr/bin/env python3
"""
Автоматический сборщик футбольных статей, блогов, обзоров и новостей
для PWA «Футбол Сегодня» (без РПЛ, с полными текстами и 14-дневным архивом).
Использует Playwright (Chromium) для прохождения JS-проверок безопасности (soccer.ru, СЭ).
"""

import json
import os
import re
import time
import hashlib
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlparse, parse_qs

import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
ARTICLES_PATH = os.path.join(DATA_DIR, "articles.json")
NEWS_PATH = os.path.join(DATA_DIR, "news.json")
FOURTEEN_DAYS_MS = 14 * 24 * 60 * 60 * 1000

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
}

RPL_EXCLUDE_RE = re.compile(
    r"\b(рпл|фнл|рфс|медиалиг|кубок россии|кубка россии|российской премьер|"
    r"сборная россии|сборной россии|спартак|зенит|цска|локомотив|краснодар|"
    r"динамо москв|ростов|рубин|ахмат|крылья советов|факел|химки|оренбург|"
    r"пари нн|акрон|балтик|торпедо|урал|сочи|махачкал|карпин|дзюба|соболев|"
    r"семак|станкович|николич|галактионов|мусаев|черчесов|слуцкий|мостовой|"
    r"аршавин|тихонов|широков|глушенков|батраков|тюкавин|сперцян|кордоба|"
    r"угальде|барко|вендел|клаудиньо|касьерра|акинфеев|российск[а-я]+ футбол|"
    r"чемпионат[а-я]* россии)\b",
    re.IGNORECASE,
)

SPAM_OR_SHORT_NEWS_RE = re.compile(
    r"(прогноз на матч|ставка на матч|ставки на|коэффициент|букмекер|"
    r"где смотреть|во сколько начало|прямая трансляция|онлайн-трансляция|"
    r"стартовый состав|стартовые составы|стал известен состав|видеообзор|"
    r"смотреть онлайн|расписание матчей дня|результаты матчей дня|"
    r"официально:|источник:|инсайдер:)",
    re.IGNORECASE,
)

LEAGUE_KEYWORDS = [
    ("ЛЧ", ["лига чемпионов", "лч", "уефа"]),
    ("АПЛ", ["апл", "премьер-лиг", "арсенал", "ливерпуль", "манчестер", "челси", "тоттенхэм", "ньюкасл", "астон вилл"]),
    ("Ла Лига", ["ла лиг", "реал мадрид", "барселон", "атлетико", "бильбао", "вильярреал", "севиль"]),
    ("Серия А", ["серия а", "интер", "милан", "ювентус", "наполи", "аталанта", "рома", "лацио"]),
    ("Бундеслига", ["бундеслиг", "бавария", "байер", "боруссия", "лейпциг", "штутгарт"]),
    ("Лига 1", ["лига 1", "псж", "монако", "марсель", "лион", "лилль"]),
    ("ЛЕ", ["лига европы"]),
    ("ЛК", ["лига конференций"]),
]

SESSION = requests.Session()
SESSION.headers.update(HEADERS)


def fetch_text(url, timeout=18, referer=None):
    try:
        hdrs = {"Referer": referer} if referer else {}
        r = SESSION.get(url, headers=hdrs, timeout=timeout)
        if r.status_code == 200:
            if not r.encoding or r.encoding.lower() == "iso-8859-1":
                r.encoding = r.apparent_encoding or "utf-8"
            return r.text
        print(f"[WARN] HTTP {r.status_code} for {url}")
    except Exception as e:
        print(f"[WARN] Failed to fetch {url}: {e}")
    return None


def fetch_browser_html(page, url, wait_sec=5):
    """Загружает страницу через Chromium и ждёт прохождения JS-проверки безопасности."""
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=25000)
        for _ in range(wait_sec * 2):
            title = (page.title() or "").lower()
            if "проверка" not in title and "security" not in title and "just a moment" not in title and len(page.content()) > 15000:
                break
            page.wait_for_timeout(500)
        return page.content()
    except Exception as e:
        print(f"[WARN] Browser failed for {url}: {e}")
        return None


def has_cyrillic(text):
    return bool(re.search(r"[а-яА-ЯёЁ]", text or ""))


def clean_ws(text):
    return re.sub(r"\s+", " ", text or "").strip()


def detect_league(text):
    low = (text or "").lower()
    for short, kws in LEAGUE_KEYWORDS:
        if any(k in low for k in kws):
            return short
    return "Европа"


def detect_topic(title, desc, default_kind="blog"):
    low = f"{title} {desc}".lower()
    if re.search(r"интервью|рассказал|признался|разговор с|беседа", low) or re.search(r"«[^»]{14,}»", title):
        return "interview", "Интервью"
    if re.search(r"обзор|разбор|детали победы|статистик|отрыв|удален|обыграл|ничья|разгром|итоги тура|спасся|вырвал", low):
        return "review", "Обзор"
    if default_kind == "review":
        return "review", "Статья"
    return "blog", "Блог"


def make_id(prefix, url):
    h = hashlib.md5(url.encode("utf-8")).hexdigest()[:12]
    return f"{prefix}-{h}"


def parse_rss_date(date_str):
    if not date_str:
        return int(time.time() * 1000), datetime.now(timezone.utc).isoformat()
    try:
        dt = parsedate_to_datetime(date_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000), dt.isoformat()
    except Exception:
        return int(time.time() * 1000), datetime.now(timezone.utc).isoformat()


def extract_title_from_anchor(a_tag):
    title = clean_ws(a_tag.get_text(" ", strip=True) or a_tag.get("title", ""))
    if len(title) >= 16 and has_cyrillic(title):
        return title
    parent = a_tag.parent
    for _ in range(3):
        if parent is None:
            break
        for h in parent.find_all(["h1", "h2", "h3", "h4"]):
            ht = clean_ws(h.get_text(" ", strip=True))
            if len(ht) >= 16 and has_cyrillic(ht):
                return ht
        parent = parent.parent
    return title


def parse_article_html(html):
    """Разбирает уже скачанный HTML статьи на заголовок, обложку и чистые блоки текста."""
    if not html:
        return "", "", []

    soup = BeautifulSoup(html, "lxml")

    page_h1 = ""
    h1_tag = soup.find("h1")
    if h1_tag:
        page_h1 = clean_ws(h1_tag.get_text(" ", strip=True))

    cover = ""
    og = soup.find("meta", property="og:image")
    if og and og.get("content"):
        cover = og["content"].strip()

    for sel in [
        "script", "style", "noscript", "iframe", "nav", "header", "footer", "aside", "form", "button",
        ".comments", "#comments", ".banner", ".ad", "[class*='promo']", "[class*='subscribe']",
        "[class*='banner']", "[class*='related']", "[class*='social']", "[class*='share']",
        "[class*='widget']", "[class*='bet']", "[class*='comment']"
    ]:
        for node in soup.select(sel):
            node.decompose()

    root = None
    for sel in [
        ".article-content",
        ".material-item__content",
        ".js-mediator-article",
        ".se-material-page__body",
        ".post-content",
        ".article__body",
        ".field-name-body",
        ".field-item",
        ".blog-record-body",
        ".material-body",
        ".content-body",
        "article",
    ]:
        found = soup.select_one(sel)
        if found and len(clean_ws(found.get_text(" ", strip=True))) > 220:
            root = found
            break
    if root is None:
        root = soup.body or soup

    blocks = []
    seen = set()
    noise_re = re.compile(
        r"подписывайтесь|телеграм|telegram|реклама|cookie|использование материалов|"
        r"все права защищены|источник:|букмекер|фрибет|коэффициент|18\+|читайте также|"
        r"комментари|войти|регистрация|проверка безопасности",
        re.IGNORECASE,
    )

    for node in root.find_all(["p", "h2", "h3", "blockquote"]):
        txt = clean_ws(node.get_text(" ", strip=True))
        if len(txt) < 28 or not has_cyrillic(txt):
            continue
        if noise_re.search(txt):
            continue
        if txt in seen:
            continue
        seen.add(txt)
        tag = node.name.lower()
        if tag in ("h2", "h3"):
            blocks.append({"t": "h", "v": txt})
        elif tag == "blockquote":
            blocks.append({"t": "q", "v": txt})
        else:
            blocks.append({"t": "p", "v": txt})

    if len(blocks) < 3 and root is not None:
        raw_lines = [clean_ws(line) for line in root.get_text("\n").split("\n")]
        for txt in raw_lines:
            if len(txt) < 40 or not has_cyrillic(txt):
                continue
            if noise_re.search(txt) or txt in seen:
                continue
            seen.add(txt)
            blocks.append({"t": "p", "v": txt})

    return page_h1, cover, blocks[:90]


# ================= 1. SOCCER.RU BLOGS & ARTICLES (VIA CHROMIUM) =================
def scrape_soccer_blogs(existing_urls, page):
    print("[INFO] Scraping soccer.ru blogs via Chromium ...")
    candidate_links = []
    seen_links = set()

    for page_url in [
        "https://www.soccer.ru/blogs/records",
        "https://www.soccer.ru/blogs",
        "https://www.soccer.ru/articles",
    ]:
        html = fetch_browser_html(page, page_url, wait_sec=6)
        if not html:
            continue
        soup = BeautifulSoup(html, "lxml")
        page_title = clean_ws(soup.title.get_text()) if soup.title else "no-title"
        print(f"[INFO] {page_url} -> len={len(html)}, title='{page_title[:60]}'")

        for a in soup.find_all("a", href=True):
            href = a["href"]
            if not re.search(r"/(blogs/record|articles)/\d+", href):
                continue
            full_url = urljoin("https://www.soccer.ru", href.split("#")[0].split("?")[0])
            if full_url in seen_links:
                continue
            title = extract_title_from_anchor(a)
            if RPL_EXCLUDE_RE.search(title) or SPAM_OR_SHORT_NEWS_RE.search(title):
                continue
            seen_links.add(full_url)
            candidate_links.append((full_url, title))

    # Резервный индекс ссылок, если на странице списка меньше 3 постов
    if len(candidate_links) < 3:
        rss_xml = fetch_text(
            "https://www.bing.com/news/search?q=site%3Asoccer.ru%2Fblogs%2Frecord&format=rss",
            timeout=15,
        )
        if rss_xml:
            rsoup = BeautifulSoup(rss_xml, "xml")
            for it in rsoup.find_all("item")[:20]:
                raw_link = clean_ws(it.link.text if it.link else "")
                qs = parse_qs(urlparse(raw_link).query)
                real_url = qs.get("url", [raw_link])[0]
                if "soccer.ru/blogs/record/" not in real_url:
                    continue
                real_url = real_url.split("#")[0].split("?")[0]
                if real_url in seen_links:
                    continue
                title = clean_ws(it.title.text if it.title else "")
                if RPL_EXCLUDE_RE.search(title):
                    continue
                seen_links.add(real_url)
                candidate_links.append((real_url, title))

    print(f"[INFO] soccer.ru candidate links found: {len(candidate_links)}")
    results = []

    for full_url, title in candidate_links:
        if full_url in existing_urls:
            continue
        art_html = fetch_browser_html(page, full_url, wait_sec=4)
        page_h1, cover, blocks = parse_article_html(art_html)
        final_title = page_h1 if len(page_h1) >= 16 and has_cyrillic(page_h1) else title
        if len(final_title) < 16 or not has_cyrillic(final_title):
            continue
        if RPL_EXCLUDE_RE.search(final_title) or len(blocks) < 2:
            continue
        desc = next((b["v"] for b in blocks if b["t"] == "p"), "")[:240]
        if RPL_EXCLUDE_RE.search(desc):
            continue

        topic, topic_label = detect_topic(final_title, desc, "blog")
        results.append({
            "id": make_id("soccer", full_url),
            "sourceId": "soccer_blogs",
            "source": "Soccer.ru Блоги",
            "title": final_title,
            "desc": desc,
            "image": cover,
            "link": full_url,
            "pubDate": datetime.now(timezone.utc).isoformat(),
            "ts": int(time.time() * 1000),
            "league": detect_league(final_title + " " + desc),
            "topic": topic,
            "topicLabel": topic_label,
            "blocks": blocks,
        })
        if len(results) >= 12:
            break

    print(f"[INFO] soccer.ru blogs collected: {len(results)}")
    return results


# ================= 2. CHAMPIONAT ARTICLES =================
def scrape_championat_articles(existing_urls):
    print("[INFO] Scraping championat.com articles ...")
    xml = fetch_text("https://www.championat.com/rss/article/football/")
    if not xml:
        return []
    soup = BeautifulSoup(xml, "xml")
    results = []

    for it in soup.find_all("item")[:35]:
        link = clean_ws(it.link.text if it.link else "")
        if "/football/article-" not in link:
            continue
        title = clean_ws(it.title.text if it.title else "")
        desc = clean_ws(BeautifulSoup(it.description.text if it.description else "", "lxml").get_text(" ", strip=True))
        if not title or RPL_EXCLUDE_RE.search(title + " " + desc) or SPAM_OR_SHORT_NEWS_RE.search(title + " " + desc):
            continue
        if link in existing_urls:
            continue

        ts, iso = parse_rss_date(it.pubDate.text if it.pubDate else "")
        enc = it.find("enclosure")
        rss_img = enc["url"] if enc and enc.get("url") else ""

        html = fetch_text(link, timeout=16)
        _, cover, blocks = parse_article_html(html)
        if len(blocks) < 3:
            continue
        topic, topic_label = detect_topic(title, desc, "review")
        results.append({
            "id": make_id("champ", link),
            "sourceId": "champ_art",
            "source": "Чемпионат",
            "title": title,
            "desc": desc[:240] or (blocks[0]["v"][:240] if blocks else ""),
            "image": cover or rss_img,
            "link": link,
            "pubDate": iso,
            "ts": ts,
            "league": detect_league(title + " " + desc),
            "topic": topic,
            "topicLabel": topic_label,
            "blocks": blocks,
        })
        if len(results) >= 15:
            break
        time.sleep(0.35)

    print(f"[INFO] championat.com articles collected: {len(results)}")
    return results


# ================= 3. SPORTS.RU TRIBUNA BLOGS =================
def scrape_sports_blogs(existing_urls):
    print("[INFO] Scraping sports.ru football blogs ...")
    html = fetch_text("https://www.sports.ru/football/blogs/")
    if not html:
        return []
    soup = BeautifulSoup(html, "lxml")
    results = []
    seen_links = set()

    for a in soup.find_all("a", href=True):
        href = a["href"]
        if "/blogs/" not in href or not href.endswith(".html"):
            continue
        full_url = urljoin("https://www.sports.ru", href.split("#")[0].split("?")[0])
        if full_url in seen_links:
            continue
        title = extract_title_from_anchor(a)
        if len(title) < 22 or not has_cyrillic(title):
            continue
        if RPL_EXCLUDE_RE.search(title) or SPAM_OR_SHORT_NEWS_RE.search(title):
            continue
        seen_links.add(full_url)
        if full_url in existing_urls:
            continue

        art_html = fetch_text(full_url, timeout=16)
        _, cover, blocks = parse_article_html(art_html)
        if len(blocks) < 3:
            continue
        desc = next((b["v"] for b in blocks if b["t"] == "p"), "")[:240]
        if RPL_EXCLUDE_RE.search(desc):
            continue

        topic, topic_label = detect_topic(title, desc, "blog")
        results.append({
            "id": make_id("sports", full_url),
            "sourceId": "sports_blogs",
            "source": "Sports.ru Трибуна",
            "title": title,
            "desc": desc,
            "image": cover,
            "link": full_url,
            "pubDate": datetime.now(timezone.utc).isoformat(),
            "ts": int(time.time() * 1000),
            "league": detect_league(title + " " + desc),
            "topic": topic,
            "topicLabel": topic_label,
            "blocks": blocks,
        })
        if len(results) >= 12:
            break
        time.sleep(0.4)

    print(f"[INFO] sports.ru blogs collected: {len(results)}")
    return results


# ================= 4. SPORT-EXPRESS REVIEWS (VIA CHROMIUM) =================
def scrape_se_articles(existing_urls, page):
    print("[INFO] Scraping sport-express.ru reviews via Chromium ...")
    seen_links = set()
    candidates = []

    for page_url in [
        "https://www.sport-express.ru/football/reviews/",
        "https://www.sport-express.ru/football/champions-league/reviews/",
    ]:
        html = fetch_browser_html(page, page_url, wait_sec=4)
        if not html:
            continue
        soup = BeautifulSoup(html, "lxml")
        for a in soup.find_all("a", href=True):
            href = a["href"]
            if "/reviews/" not in href or not re.search(r"-\d+/?$", href):
                continue
            full_url = urljoin("https://www.sport-express.ru", href.split("#")[0].split("?")[0])
            if full_url in seen_links:
                continue
            title = extract_title_from_anchor(a)
            if len(title) < 20 or not has_cyrillic(title):
                continue
            if RPL_EXCLUDE_RE.search(title) or SPAM_OR_SHORT_NEWS_RE.search(title):
                continue
            seen_links.add(full_url)
            candidates.append((full_url, title))

    results = []
    for full_url, title in candidates:
        if full_url in existing_urls:
            continue
        art_html = fetch_browser_html(page, full_url, wait_sec=3)
        page_h1, cover, blocks = parse_article_html(art_html)
        final_title = page_h1 if len(page_h1) >= 18 and has_cyrillic(page_h1) else title
        if len(blocks) < 3 or RPL_EXCLUDE_RE.search(final_title):
            continue
        desc = next((b["v"] for b in blocks if b["t"] == "p"), "")[:240]
        if RPL_EXCLUDE_RE.search(desc):
            continue

        topic, topic_label = detect_topic(final_title, desc, "review")
        results.append({
            "id": make_id("se", full_url),
            "sourceId": "se_reviews",
            "source": "Спорт-Экспресс",
            "title": final_title,
            "desc": desc,
            "image": cover,
            "link": full_url,
            "pubDate": datetime.now(timezone.utc).isoformat(),
            "ts": int(time.time() * 1000),
            "league": detect_league(final_title + " " + desc),
            "topic": topic,
            "topicLabel": topic_label,
            "blocks": blocks,
        })
        if len(results) >= 10:
            break

    print(f"[INFO] sport-express.ru articles collected: {len(results)}")
    return results


# ================= 5. FRESH EUROPEAN NEWS =================
def scrape_news():
    print("[INFO] Fetching fresh European news ...")
    feeds = [
        ("champ", "Чемпионат", "https://www.championat.com/rss/news/football/"),
        ("se", "Спорт-Экспресс", "https://www.sport-express.ru/services/materials/news/football/se/"),
    ]
    items = []
    seen = set()

    for sid, sname, url in feeds:
        xml = fetch_text(url, timeout=15)
        if not xml:
            continue
        soup = BeautifulSoup(xml, "xml")
        for it in soup.find_all("item")[:45]:
            title = clean_ws(it.title.text if it.title else "")
            link = clean_ws(it.link.text if it.link else "")
            desc = clean_ws(BeautifulSoup(it.description.text if it.description else "", "lxml").get_text(" ", strip=True))
            if not title or not has_cyrillic(title):
                continue
            if RPL_EXCLUDE_RE.search(title + " " + desc):
                continue
            key = re.sub(r"[^а-яa-z0-9]", "", title.lower())[:40]
            if not key or key in seen:
                continue
            seen.add(key)
            ts, iso = parse_rss_date(it.pubDate.text if it.pubDate else "")
            items.append({
                "id": make_id(sid, link or title),
                "sourceId": sid,
                "source": sname,
                "title": title,
                "desc": desc[:260],
                "link": link,
                "pubDate": iso,
                "ts": ts,
                "league": detect_league(title + " " + desc),
            })

    sports_html = fetch_text("https://www.sports.ru/football/news/", timeout=15)
    if sports_html:
        ssoup = BeautifulSoup(sports_html, "lxml")
        now_ms = int(time.time() * 1000)
        for a in ssoup.find_all("a", href=True):
            href = a["href"]
            if "/football/" not in href or not href.endswith(".html") or "/blogs/" in href:
                continue
            title = clean_ws(a.get_text(" ", strip=True))
            if len(title) < 24 or not has_cyrillic(title) or RPL_EXCLUDE_RE.search(title):
                continue
            key = re.sub(r"[^а-яa-z0-9]", "", title.lower())[:40]
            if not key or key in seen:
                continue
            seen.add(key)
            full_url = urljoin("https://www.sports.ru", href.split("#")[0].split("?")[0])
            items.append({
                "id": make_id("sports", full_url),
                "sourceId": "sports",
                "source": "Sports.ru",
                "title": title,
                "desc": "",
                "link": full_url,
                "pubDate": datetime.now(timezone.utc).isoformat(),
                "ts": now_ms,
                "league": detect_league(title),
            })
            if len(items) >= 95:
                break

    items.sort(key=lambda x: x["ts"], reverse=True)
    print(f"[INFO] Fresh European news collected: {len(items)}")
    return items[:90]


def main():
    os.makedirs(DATA_DIR, exist_ok=True)
    now_ms = int(time.time() * 1000)
    cutoff = now_ms - FOURTEEN_DAYS_MS

    existing_articles = []
    if os.path.exists(ARTICLES_PATH):
        try:
            with open(ARTICLES_PATH, "r", encoding="utf-8") as f:
                raw = json.load(f)
                existing_articles = [
                    a for a in raw.get("items", [])
                    if (a.get("ts", 0) >= cutoff) and not RPL_EXCLUDE_RE.search(a.get("title", ""))
                ]
        except Exception:
            existing_articles = []

    existing_urls = {a.get("link") for a in existing_articles if a.get("link")}
    new_articles = []

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
        )
        context = browser.new_context(
            user_agent=HEADERS["User-Agent"],
            locale="ru-RU",
            viewport={"width": 1366, "height": 768},
        )
        context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
        page = context.new_page()

        new_articles.extend(scrape_soccer_blogs(existing_urls, page))
        new_articles.extend(scrape_se_articles(existing_urls, page))

        browser.close()

    new_articles.extend(scrape_championat_articles(existing_urls))
    new_articles.extend(scrape_sports_blogs(existing_urls))

    by_key = {}
    for a in new_articles + existing_articles:
        if a.get("ts", 0) < cutoff:
            continue
        key = re.sub(r"[^а-яa-z0-9]", "", (a.get("title") or "").lower())[:44]
        if key and key not in by_key:
            by_key[key] = a

    merged_articles = sorted(by_key.values(), key=lambda x: x.get("ts", 0), reverse=True)[:250]

    with open(ARTICLES_PATH, "w", encoding="utf-8") as f:
        json.dump(
            {
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "count": len(merged_articles),
                "items": merged_articles,
            },
            f,
            ensure_ascii=False,
            indent=2,
        )

    news_items = scrape_news()
    if news_items or not os.path.exists(NEWS_PATH):
        with open(NEWS_PATH, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                    "count": len(news_items),
                    "items": news_items,
                },
                f,
                ensure_ascii=False,
                indent=2,
            )

    print(f"[DONE] Saved {len(merged_articles)} articles and {len(news_items)} news items.")


if __name__ == "__main__":
    main()
