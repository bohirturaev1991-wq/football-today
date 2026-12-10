#!/usr/bin/env python3
"""
Автоматический сборщик футбольных статей, блогов, обзоров и новостей
для PWA «Футбол Сегодня» (без РПЛ, с полными текстами и постоянным архивом).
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

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
ARTICLES_PATH = os.path.join(DATA_DIR, "articles.json")
NEWS_PATH = os.path.join(DATA_DIR, "news.json")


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
    ("ЛЧ", ["лига чемпионов", "лиги чемпионов", "лиге чемпионов", "лч ", "уефа"]),
    ("АПЛ", ["апл", "премьер-лиг", "арсенал", "ливерпуль", "манчестер", "челси", "тоттенхэм", "ньюкасл", "астон вилл"]),
    ("Ла Лига", ["ла лиг", "реал мадрид", "барселон", "атлетико", "бильбао", "вильярреал", "севиль"]),
    ("Серия А", ["серия а", "серии а", "«интер", "«милан", "ювентус", "наполи", "аталанта", "«рома", "лацио"]),
    ("Бундеслига", ["бундеслиг", "бавария", "байер", "боруссия", "лейпциг", "штутгарт"]),
    ("Лига 1", ["лига 1", "лиги 1", "псж", "монако", "марсель", "лион", "лилль"]),
    ("ЛЕ", ["лига европы", "лиги европы", "лиге европы"]),
    ("ЛК", ["лига конференций", "лиги конференций", "лиге конференций"]),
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


def has_cyrillic(text):
    return bool(re.search(r"[а-яА-ЯёЁ]", text or ""))


def clean_ws(text):
    return re.sub(r"\s+", " ", text or "").strip()


def detect_league(text):
    # ключ должен начинаться с начала слова; «интер», «милан», «рома» — только в кавычках,
    # иначе «интервью», «Миланович», «роман» превращались в Серию А
    low = (text or "").lower().replace("ё", "е")
    for short, kws in LEAGUE_KEYWORDS:
        for k in kws:
            if re.search(r"(?<![а-яa-z])" + re.escape(k), low):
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
        if found and len(clean_ws(found.get_text(" ", strip=True))) > 200:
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
        if len(txt) < 25 or not has_cyrillic(txt):
            continue
        if noise_re.search(txt):
            continue
        if txt in seen:
            continue
        if len(txt) < 70 and re.match(r"(Таблица|Статистика|Календарь|Расписание|Фото:|Видео:)", txt):
            continue
        seen.add(txt)
        tag = node.name.lower()
        if tag in ("h2", "h3"):
            blocks.append({"t": "h", "v": txt})
        elif tag == "blockquote":
            blocks.append({"t": "q", "v": txt})
        else:
            blocks.append({"t": "p", "v": txt})

    return page_h1, cover, blocks[:90]


def fetch_bing_index_items(query, url_regex, prefix, source_id, source_name, default_kind, existing_urls, limit=20):
    """Универсальный сборщик карточек через поисковый RSS-индекс для сайтов с WAF-блокировкой."""
    seen_links = set()
    results = []
    rss_xml = fetch_text(
        f"https://www.bing.com/news/search?q={requests.utils.quote(query)}&format=rss",
        timeout=15,
    )
    if not rss_xml:
        return results

    rsoup = BeautifulSoup(rss_xml, "xml")
    for it in rsoup.find_all("item")[:40]:
        raw_link = clean_ws(it.link.text if it.link else "")
        qs = parse_qs(urlparse(raw_link).query)
        real_url = qs.get("url", [raw_link])[0]
        if not re.search(url_regex, real_url):
            continue
        real_url = real_url.split("#")[0].split("?")[0]
        if real_url in seen_links or real_url in existing_urls:
            continue

        raw_title = clean_ws(it.title.text if it.title else "")
        title = re.sub(r"\s*[-–—|]\s*(Soccer\.ru|Спорт-Экспресс).*$", "", raw_title, flags=re.IGNORECASE).strip()
        desc = clean_ws(BeautifulSoup(it.description.text if it.description else "", "lxml").get_text(" ", strip=True))

        if len(title) < 16 or not has_cyrillic(title):
            continue
        if RPL_EXCLUDE_RE.search(title + " " + desc) or SPAM_OR_SHORT_NEWS_RE.search(title):
            continue

        seen_links.add(real_url)
        ts, iso = parse_rss_date(it.pubDate.text if it.pubDate else "")
        topic, topic_label = detect_topic(title, desc, default_kind)

        blocks = []
        if desc and len(desc) > 25:
            blocks.append({"t": "p", "v": desc})
        blocks.append({
            "t": "q",
            "v": f"Полный текст материала доступен на странице оригинала {source_name} (кнопка «Открыть оригинал» ниже).",
        })

        results.append({
            "id": make_id(prefix, real_url),
            "sourceId": source_id,
            "source": source_name,
            "title": title,
            "desc": desc[:240],
            "image": "",
            "link": real_url,
            "pubDate": iso,
            "ts": ts,
            "league": detect_league(title + " " + desc),
            "topic": topic,
            "topicLabel": topic_label,
            "blocks": blocks,
        })
        if len(results) >= limit:
            break

    return results


# ================= ЗАЩИТА ОТ РОБОТОВ И ДАТЫ =================
BLOCK_MARKERS = ("Проверка безопасности", "DDoS-Guard", "Вход через SberID", "captcha", "Just a moment")
BLOCKED_HOSTS = set()


def fetch_article_page(url):
    """Страница статьи. Если сайт отвечает заглушкой защиты от роботов — больше не ходим на него в этом запуске
    (защиту не обходим, материал остаётся анонсом со ссылкой на оригинал)."""
    host = urlparse(url).netloc
    if host in BLOCKED_HOSTS:
        return None
    html = fetch_text(url, timeout=16)
    if html is None or (len(html) < 20000 and any(m.lower() in html.lower() for m in BLOCK_MARKERS)):
        BLOCKED_HOSTS.add(host)
        print(f"[INFO] {host}: полный текст недоступен (защита сайта) — сохраняем анонсы")
        return None
    return html


def extract_pub_time(html):
    """Дата публикации со страницы статьи (ms, iso) или None."""
    if not html:
        return None
    m = (re.search(r'data-test="published-date"[^>]*datetime="([^"]+)"', html)
         or re.search(r'datetime="([^"]+)"[^>]*data-test="published-date"', html)
         or re.search(r'article:published_time"\s+content="([^"]+)"', html)
         or re.search(r'"datePublished"\s*:\s*"([^"]+)"', html))
    if not m:
        return None
    try:
        dt = datetime.fromisoformat(m.group(1).strip().replace("Z", "+00:00").replace(" ", "T"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000), dt.isoformat()
    except Exception:
        return None


def teaser_blocks(desc, source_name):
    blocks = []
    if desc and len(desc) > 25:
        blocks.append({"t": "p", "v": desc})
    blocks.append({"t": "q", "v": f"Полный текст — на сайте {source_name} (кнопка «Оригинал» ниже)."})
    return blocks


def rss_items(url):
    xml = fetch_text(url, timeout=15)
    if not xml:
        return []
    return BeautifulSoup(xml, "xml").find_all("item")


def rss_fields(it):
    title = clean_ws(it.title.text if it.title else "")
    link = clean_ws(it.link.text if it.link else "").split("#")[0]
    desc = clean_ws(BeautifulSoup(it.description.text if it.description else "", "lxml").get_text(" ", strip=True))
    ts, iso = parse_rss_date(it.pubDate.text if it.pubDate else "")
    enc = it.find("enclosure")
    img = enc["url"] if enc is not None and enc.get("url") and "image" in (enc.get("type") or "image") else ""
    return title, link, desc, ts, iso, img


def make_article(prefix, source_id, source_name, title, desc, link, ts, iso, image, blocks, default_kind):
    topic, topic_label = detect_topic(title, desc, default_kind)
    return {
        "id": make_id(prefix, link),
        "sourceId": source_id,
        "source": source_name,
        "title": title,
        "desc": (desc or next((b["v"] for b in blocks if b["t"] == "p"), ""))[:240],
        "image": image,
        "link": link,
        "pubDate": iso,
        "ts": ts,
        "league": detect_league(title + " " + desc),
        "topic": topic,
        "topicLabel": topic_label,
        "blocks": blocks,
    }


def rss_articles(feed_url, link_re, prefix, source_id, source_name, default_kind, known, limit):
    """Статьи из RSS: пробуем полный текст, при защите сайта — анонс со ссылкой."""
    res = []
    for it in rss_items(feed_url):
        title, link, desc, ts, iso, img = rss_fields(it)
        if not re.search(link_re, link) or link in known:
            continue
        if len(title) < 12 or not has_cyrillic(title):
            continue
        if RPL_EXCLUDE_RE.search(title + " " + desc) or SPAM_OR_SHORT_NEWS_RE.search(title):
            continue
        cover, blocks = "", []
        html = fetch_article_page(link)
        if html:
            _, cover, blocks = parse_article_html(html)
            time.sleep(0.3)
        if len(blocks) < 2:
            blocks = teaser_blocks(desc, source_name)
        known.add(link)
        res.append(make_article(prefix, source_id, source_name, title, desc, link, ts, iso, cover or img, blocks, default_kind))
        if len(res) >= limit:
            break
    return res


# ================= 1. SOCCER.RU =================
def scrape_soccer_blogs(known):
    print("[INFO] soccer.ru ...")
    res = rss_articles("https://www.soccer.ru/rss.xml", r"soccer\.ru/(blogs/record|articles)/\d+",
                       "soccer", "soccer_blogs", "Soccer.ru Блоги", "blog", known, 40)
    for q, rx, kind in [("site:soccer.ru/blogs/record", r"soccer\.ru/blogs/record/\d+", "blog"),
                        ("site:soccer.ru/articles", r"soccer\.ru/articles/\d+", "review")]:
        extra = fetch_bing_index_items(q, rx, "soccer", "soccer_blogs", "Soccer.ru Блоги", kind, known, limit=20)
        known.update(x["link"] for x in extra)
        res.extend(extra)
    print(f"[INFO] soccer.ru: {len(res)}")
    return res


# ================= 2. SPORT-EXPRESS =================
SE_LONG_RE = re.compile(r"/(reviews|articles|interviews|columns|opinions|blogs)/|sport-express\.ru/football/.+-\d+/?$")


def scrape_se_articles(known):
    print("[INFO] sport-express.ru ...")
    res = []
    for feed in ["https://www.sport-express.ru/services/materials/news/football/se/"]:
        for it in rss_items(feed):
            title, link, desc, ts, iso, img = rss_fields(it)
            if "/news/" in link or not SE_LONG_RE.search(link) or link in known:
                continue
            if len(title) < 12 or RPL_EXCLUDE_RE.search(title + " " + desc) or SPAM_OR_SHORT_NEWS_RE.search(title):
                continue
            known.add(link)
            res.append(make_article("se", "se_reviews", "Спорт-Экспресс", title, desc, link, ts, iso, img,
                                    teaser_blocks(desc, "Спорт-Экспресс"), "review"))
    extra = fetch_bing_index_items("site:sport-express.ru/football/reviews", r"sport-express\.ru/football/.+/reviews/",
                                   "se", "se_reviews", "Спорт-Экспресс", "review", known, limit=20)
    known.update(x["link"] for x in extra)
    res.extend(extra)
    print(f"[INFO] sport-express.ru: {len(res)}")
    return res


# ================= 3. ЧЕМПИОНАТ =================
def scrape_championat_articles(known):
    print("[INFO] championat.com ...")
    res = rss_articles("https://www.championat.com/rss/article/football/", r"championat\.com/football/article-",
                       "champ", "champ_art", "Чемпионат", "review", known, 40)
    print(f"[INFO] championat.com: {len(res)}")
    return res


# ================= 4. SPORTS.RU ТРИБУНА (полные тексты) =================
def scrape_sports_blogs(known, limit=60):
    print("[INFO] sports.ru blogs ...")
    pages = [
        "https://www.sports.ru/football/blogs/",
        "https://www.sports.ru/football/blogs/?page=2",
        "https://www.sports.ru/football/blogs/?page=3",
        "https://www.sports.ru/ucl/blogs/",
        "https://www.sports.ru/epl/blogs/",
        "https://www.sports.ru/la-liga/blogs/",
        "https://www.sports.ru/seria-a/blogs/",
        "https://www.sports.ru/bundesliga/blogs/",
        "https://www.sports.ru/ligue-1/blogs/",
    ]
    res = []
    for page_url in pages:
        html = fetch_text(page_url, timeout=15)
        if not html:
            continue
        soup = BeautifulSoup(html, "lxml")
        for a in soup.find_all("a", href=True):
            href = a["href"].split("#")[0].split("?")[0]
            if not re.search(r"/football/blogs/\d+\.html$", href):
                continue
            full_url = urljoin("https://www.sports.ru", href)
            if full_url in known:
                continue
            title = extract_title_from_anchor(a)
            if len(title) < 20 or not has_cyrillic(title):
                continue
            if RPL_EXCLUDE_RE.search(title) or SPAM_OR_SHORT_NEWS_RE.search(title):
                continue
            known.add(full_url)
            art_html = fetch_text(full_url, timeout=16)
            _, cover, blocks = parse_article_html(art_html)
            if len(blocks) < 2:
                continue
            desc = next((b["v"] for b in blocks if b["t"] == "p"), "")[:240]
            if RPL_EXCLUDE_RE.search(desc):
                continue
            pub = extract_pub_time(art_html)
            ts, iso = pub if pub else (int(time.time() * 1000), datetime.now(timezone.utc).isoformat())
            res.append(make_article("sports", "sports_blogs", "Sports.ru Трибуна", title, desc, full_url, ts, iso,
                                    cover, blocks, "blog"))
            time.sleep(0.3)
            if len(res) >= limit:
                break
        if len(res) >= limit:
            break
    print(f"[INFO] sports.ru blogs: {len(res)}")
    return res


# ================= 5. НОВОСТИ =================
SPORTS_NEWS_MAX = 160    # сколько новостей Sports.ru держать в ленте
SPORTS_NEWS_FETCH = 70   # сколько новых страниц качать за один запуск


def scrape_news(prev):
    """prev: id -> новость из прошлого news.json (текст и дата не скачиваются повторно)."""
    print("[INFO] news ...")
    feeds = [
        ("champ", "Чемпионат", "https://www.championat.com/rss/news/football/"),
        ("se", "Спорт-Экспресс", "https://www.sport-express.ru/services/materials/news/football/se/"),
        ("soccer", "Soccer.ru", "https://www.soccer.ru/rss.xml"),
    ]
    items, seen = [], set()
    now_ms = int(time.time() * 1000)

    def add(sid, sname, title, link, desc, ts, iso):
        if not title or not has_cyrillic(title) or RPL_EXCLUDE_RE.search(title + " " + desc):
            return
        key = re.sub(r"[^а-яa-z0-9]", "", title.lower())[:40]
        if not key or key in seen:
            return
        seen.add(key)
        items.append({"id": make_id(sid, link or title), "sourceId": sid, "source": sname, "title": title,
                      "desc": desc[:260], "link": link, "pubDate": iso, "ts": ts,
                      "league": detect_league(title + " " + desc)})

    for sid, sname, url in feeds:
        for it in rss_items(url)[:80]:
            title, link, desc, ts, iso, _ = rss_fields(it)
            if sid == "soccer" and "/news/" not in link:
                continue
            add(sid, sname, title, link, desc, ts, iso)

    # Sports.ru: полный текст новости (сайт открыт). Тексты прошлых сборов берём из news.json.
    pages = ["football", "ucl", "epl", "la-liga", "seria-a", "bundesliga", "ligue-1"]
    cand, cand_seen = [], set()
    for sec in pages:
        html = fetch_text(f"https://www.sports.ru/{sec}/news/", timeout=15)
        if not html:
            continue
        for a in BeautifulSoup(html, "lxml").find_all("a", href=True):
            href = a["href"].split("#")[0].split("?")[0]
            if not re.search(r"/football/\d+-[^/]+\.html$", href):
                continue
            full_url = urljoin("https://www.sports.ru", href)
            title = clean_ws(a.get_text(" ", strip=True))
            if full_url in cand_seen or len(title) < 24 or not has_cyrillic(title):
                continue
            if RPL_EXCLUDE_RE.search(title) or SPAM_OR_SHORT_NEWS_RE.search(title):
                continue
            cand_seen.add(full_url)
            cand.append((full_url, title))

    fetched = 0
    for full_url, title in cand[:SPORTS_NEWS_MAX]:
        nid = make_id("sports", full_url)
        old = prev.get(nid)
        if old and old.get("blocks"):
            blocks, ts, iso, img = old["blocks"], old["ts"], old["pubDate"], old.get("image", "")
        else:
            if fetched >= SPORTS_NEWS_FETCH:
                continue
            html = fetch_text(full_url, timeout=15)
            fetched += 1
            time.sleep(0.2)
            _, img, blocks = parse_article_html(html)
            if not blocks:
                continue
            pub = extract_pub_time(html)
            ts, iso = pub if pub else (now_ms, datetime.now(timezone.utc).isoformat())
        desc = next((b["v"] for b in blocks if b["t"] == "p"), "")
        if RPL_EXCLUDE_RE.search(desc[:300]):
            continue
        before = len(items)
        add("sports", "Sports.ru", title, full_url, desc, ts, iso)
        if len(items) > before:
            items[-1]["blocks"] = blocks
            items[-1]["image"] = img
            items[-1]["full"] = True
    print(f"[INFO] sports.ru news pages fetched: {fetched}")

    items.sort(key=lambda x: x["ts"], reverse=True)
    print(f"[INFO] news: {len(items)}")
    return items[:260]


# ================= АРХИВ =================
# data/articles.json          — последние INDEX_LIMIT статей (без текста, лёгкий файл для ленты)
# data/archive/index.json     — список месяцев архива
# data/archive/ГГГГ-ММ.json   — все статьи месяца (без текста), ничего не удаляется
# data/text/ГГГГ-ММ/<id>.json — полный текст статьи
ARCHIVE_DIR = os.path.join(DATA_DIR, "archive")
TEXT_DIR = os.path.join(DATA_DIR, "text")
INDEX_LIMIT = 400


def month_of(ts):
    return datetime.fromtimestamp((ts or 0) / 1000, timezone.utc).strftime("%Y-%m")


def read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def write_json(path, data, pretty=False):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        if pretty:
            json.dump(data, f, ensure_ascii=False, indent=1)
        else:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def title_key(t):
    return re.sub(r"[^а-яa-z0-9]", "", (t or "").lower())[:44]


def load_archive():
    """Все статьи из архива по месяцам: month -> {id: meta}."""
    months = {}
    if os.path.isdir(ARCHIVE_DIR):
        for fn in os.listdir(ARCHIVE_DIR):
            if re.fullmatch(r"\d{4}-\d{2}\.json", fn):
                data = read_json(os.path.join(ARCHIVE_DIR, fn), {})
                months[fn[:7]] = {a["id"]: a for a in data.get("items", []) if a.get("id")}
    return months


def store_article(months, a):
    """Кладёт статью в архив: текст — в отдельный файл, в архив — карточку."""
    m = month_of(a.get("ts"))
    blocks = a.pop("blocks", None) or []
    full = any(b.get("t") == "p" for b in blocks) and not (len(blocks) <= 2 and blocks[-1].get("t") == "q")
    if blocks:
        write_json(os.path.join(TEXT_DIR, m, f"{a['id']}.json"), {"id": a["id"], "blocks": blocks})
    a["month"] = m
    a["hasText"] = bool(blocks)
    a["full"] = bool(full)
    months.setdefault(m, {})[a["id"]] = a


def main():
    os.makedirs(DATA_DIR, exist_ok=True)
    months = load_archive()

    # Разовая миграция: старый articles.json со встроенными текстами переносим в архив.
    old = read_json(ARTICLES_PATH, {})
    if old.get("items") and any("blocks" in a for a in old["items"]):
        known_ids = {i for mo in months.values() for i in mo}
        moved = 0
        for a in old["items"]:
            if a.get("id") and a["id"] not in known_ids and not RPL_EXCLUDE_RE.search(a.get("title", "")):
                store_article(months, dict(a))
                moved += 1
        print(f"[INFO] migrated {moved} articles into archive")

    all_items = [a for mo in months.values() for a in mo.values()]
    known = {a.get("link") for a in all_items if a.get("link")}
    known_titles = {title_key(a.get("title")) for a in all_items}

    new_articles = []
    for fn in (scrape_sports_blogs, scrape_championat_articles, scrape_soccer_blogs, scrape_se_articles):
        try:
            new_articles.extend(fn(known))
        except Exception as e:
            print(f"[WARN] {fn.__name__} failed: {e}")

    added = 0
    for a in new_articles:
        k = title_key(a.get("title"))
        if not k or k in known_titles:
            continue
        known_titles.add(k)
        store_article(months, a)
        added += 1

    for mo in months.values():
        for it in mo.values():
            it["league"] = detect_league((it.get("title") or "") + " " + (it.get("desc") or ""))

    now_iso = datetime.now(timezone.utc).isoformat()
    month_list = []
    for m in sorted(months, reverse=True):
        items = sorted(months[m].values(), key=lambda x: x.get("ts", 0), reverse=True)
        write_json(os.path.join(ARCHIVE_DIR, f"{m}.json"), {"month": m, "count": len(items), "items": items})
        month_list.append({"month": m, "count": len(items)})
    write_json(os.path.join(ARCHIVE_DIR, "index.json"), {"updated_at": now_iso, "months": month_list}, pretty=True)

    everything = sorted((a for mo in months.values() for a in mo.values()), key=lambda x: x.get("ts", 0), reverse=True)
    write_json(ARTICLES_PATH, {
        "updated_at": now_iso,
        "count": min(len(everything), INDEX_LIMIT),
        "total": len(everything),
        "months": month_list,
        "items": everything[:INDEX_LIMIT],
    })

    prev = read_json(NEWS_PATH, {})
    news_items = scrape_news({n["id"]: n for n in prev.get("items", []) if n.get("id")})
    if news_items or not os.path.exists(NEWS_PATH):
        write_json(NEWS_PATH, {"updated_at": now_iso, "count": len(news_items), "items": news_items})

    print(f"[DONE] +{added} new articles, archive total {len(everything)}, news {len(news_items)}.")


if __name__ == "__main__":
    main()
