"""Новостной агент: собирает ленты, отбирает нужное, пишет сводки на русском
и строит одну страницу docs/index.html."""

import datetime as dt
import html
import json
import re
from pathlib import Path

import feedparser
import requests

# ============ НАСТРОЙКИ (можно менять) ============

CHEAP_MODEL = "claude-haiku-5-5"   # быстрый отбор заголовков
SMART_MODEL = "claude-sonnet-5-5"  # глубокий разбор отобранного

FEEDS = {
    "BBC": [
        "https://feeds.bbci.co.uk/news/world/rss.xml",
        "https://feeds.bbci.co.uk/news/politics/rss.xml",
        "https://feeds.bbci.co.uk/news/technology/rss.xml",
        "https://feeds.bbci.co.uk/news/science_and_environment/rss.xml",
        "https://feeds.bbci.co.uk/news/entertainment_and_arts/rss.xml",
    ],
    "NYT": [
        "https://rss.nytimes.com/services/xml/rss/nyt/World.xml",
        "https://rss.nytimes.com/services/xml/rss/nyt/Politics.xml",
        "https://rss.nytimes.com/services/xml/rss/nyt/US.xml",
        "https://rss.nytimes.com/services/xml/rss/nyt/MiddleEast.xml",
        "https://rss.nytimes.com/services/xml/rss/nyt/Science.xml",
        "https://rss.nytimes.com/services/xml/rss/nyt/Technology.xml",
        "https://rss.nytimes.com/services/xml/rss/nyt/Arts.xml",
        "https://rss.nytimes.com/services/xml/rss/nyt/Movies.xml",
    ],
    "Washington Post": [
        "https://feeds.washingtonpost.com/rss/world",
        "https://feeds.washingtonpost.com/rss/politics",
        "https://feeds.washingtonpost.com/rss/national",
        "https://feeds.washingtonpost.com/rss/business/technology",
        "https://feeds.washingtonpost.com/rss/entertainment",
    ],
}

TOPICS = [
    "Война Украина–Россия",
    "Ближний Восток",
    "США",
    "Политика",
    "ИИ",
    "Наука",
    "Кино",
    "Культура",
]

INTERESTS = """
Меня интересуют: политика (мировая), культура, война России и Украины,
Ближний Восток, США (внутренняя и внешняя политика), наука, искусственный
интеллект, кино.
Не нужны: спорт; новости о природе и животных (погода, экология ради
экологии, дикая природа); светские сплетни; гороскопы; рецепты; советы по
шопингу.
Важнее: серьёзные события, анализ, расследования, новые научные результаты,
значимые релизы и решения. Менее важно: мелкие заметки, повторы одного сюжета.
"""

MAX_HEADLINES = 150     # сколько новых заголовков смотреть за запуск
MIN_SCORE = 7           # порог важности (1-10) для глубокого разбора
MAX_DEEP = 12           # сколько материалов разбирать глубоко за запуск
MAX_AGENT_TURNS = 30    # предохранитель: максимум шагов агента
KEEP_DAYS = 7           # сколько дней хранить новости на странице

# ============ ПУТИ ============

DATA = Path("data")
DOCS = Path("docs")
SEEN_FILE = DATA / "seen.json"
ITEMS_FILE = DATA / "items.json"
PAGE_FILE = DOCS / "index.html"

UA = "Mozilla/5.0 (compatible; PersonalNewsAgent/1.0)"


# ============ ВСПОМОГАТЕЛЬНОЕ ============

def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def clean_text(s):
    s = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", s or "", flags=re.S | re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def text_of(response):
    return "".join(b.text for b in response.content if b.type == "text")


def parse_json_list(text):
    start, end = text.find("["), text.rfind("]")
    if start == -1 or end == -1:
        return []
    try:
        return json.loads(text[start:end + 1])
    except Exception:
        return []


# ============ ШАГ 1: СБОР ============

def fetch_candidates(seen):
    found = {}
    for source, urls in FEEDS.items():
        for feed_url in urls:
            try:
                feed = feedparser.parse(feed_url, agent=UA)
            except Exception as e:
                print(f"[лента не открылась] {feed_url}: {e}")
                continue
            if not feed.entries:
                print(f"[лента пустая или недоступна] {feed_url}")
                continue
            for entry in feed.entries[:25]:
                link = entry.get("link")
                title = clean_text(entry.get("title", ""))
                if not link or not title or link in seen or link in found:
                    continue
                found[link] = {
                    "source": source,
                    "title": title,
                    "snippet": clean_text(entry.get("summary", ""))[:400],
                    "url": link,
                }
    return list(found.values())[:MAX_HEADLINES]


# ============ ШАГ 2: ОТБОР (дешёвая модель) ============

def triage(client, cands):
    """Возвращает {индекс: (оценка, тема)}."""
    results = {}
    batch_size = 50
    topics_line = ", ".join(TOPICS)
    for start in range(0, len(cands), batch_size):
        batch = cands[start:start + batch_size]
        lines = []
        for i, c in enumerate(batch):
            lines.append(f'{i}. [{c["source"]}] {c["title"]} — {c["snippet"][:200]}')
        prompt = (
            f"Профиль интересов читателя:\n{INTERESTS}\n\n"
            f"Допустимые темы: {topics_line}.\n\n"
            "Для каждой новости поставь оценку важности для этого читателя от 0 до 10 "
            "(0 = не подходит или в списке «не нужны») и выбери одну тему из допустимых.\n"
            'Ответь ТОЛЬКО JSON-списком вида [{"id": 0, "score": 8, "topic": "ИИ"}], '
            "без пояснений.\n\nНовости:\n" + "\n".join(lines)
        )
        try:
            resp = client.messages.create(
                model=CHEAP_MODEL,
                max_tokens=4000,
                messages=[{"role": "user", "content": prompt}],
            )
        except Exception as e:
            print(f"[отбор: ошибка API] {e}")
            continue
        for row in parse_json_list(text_of(resp)):
            try:
                idx = start + int(row["id"])
                if 0 <= idx < len(cands):
                    results[idx] = (int(row["score"]), str(row.get("topic", "")))
            except Exception:
                continue
    return results


# ============ ШАГ 3: АГЕНТ (сильная модель) ============

AGENT_SYSTEM = f"""Ты редактор персональной новостной ленты. Профиль читателя:
{INTERESTS}

Правила:
- Для каждой новости из списка реши, стоит ли её включить. Включай только то, что
  действительно важно и интересно этому читателю. Одну историю из разных
  источников сохраняй один раз.
- Если по заголовку и аннотации непонятно, о чём речь, открой статью (open_url).
  Многие статьи за платной стеной: тогда работай по аннотации и не выдумывай деталей.
- Для свежих и спорных тем можно поискать подтверждение или контекст (web_search).
- Резюме пиши по-русски, 2-4 предложения, СВОИМИ словами, без копирования
  формулировок источника. Если уместно, добавь строку «Что дальше / почему важно».
- Прямую цитату давай только если слова важны сами по себе. Цитата на английском,
  не длиннее 20 слов, и обязательно с переводом на русский.
- Тема строго одна из списка: {", ".join(TOPICS)}.
- Каждую выбранную новость сохрани вызовом save_item. Когда закончишь, напиши «Готово»."""

TOOLS = [
    {"type": "web_search_20250305", "name": "web_search", "max_uses": 5},
    {
        "name": "open_url",
        "description": "Открыть страницу статьи и получить её текст (до ~6000 знаков).",
        "input_schema": {
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        },
    },
    {
        "name": "save_item",
        "description": "Сохранить новость на страницу читателя.",
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Ссылка из списка новостей"},
                "topic": {"type": "string"},
                "title_ru": {"type": "string", "description": "Заголовок по-русски"},
                "summary_ru": {"type": "string", "description": "Резюме по-русски"},
                "importance": {"type": "integer", "description": "1-10"},
                "quote_en": {"type": "string", "description": "Необязательная цитата, до 20 слов"},
                "quote_ru": {"type": "string", "description": "Перевод цитаты"},
            },
            "required": ["url", "topic", "title_ru", "summary_ru", "importance"],
        },
    },
]


def open_url(url):
    try:
        r = requests.get(url, headers={"User-Agent": UA}, timeout=15)
        r.raise_for_status()
        text = clean_text(r.text)
        if len(text) < 300:
            return "Текст недоступен (возможно, платная стена). Работай по аннотации."
        return text[:6000]
    except Exception as e:
        return f"Не удалось открыть страницу: {e}. Работай по заголовку и аннотации."


def run_agent(client, deep):
    by_url = {c["url"]: c for c in deep}
    saved = []
    now = dt.datetime.now(dt.timezone.utc).isoformat()

    def save_item(args):
        url = args.get("url", "")
        if url not in by_url:
            return "Ошибка: такой ссылки нет в списке."
        topic = args.get("topic", "")
        if topic not in TOPICS:
            return f"Ошибка: тема должна быть одной из: {', '.join(TOPICS)}."
        saved.append({
            "url": url,
            "source": by_url[url]["source"],
            "topic": topic,
            "title_ru": args.get("title_ru", ""),
            "summary_ru": args.get("summary_ru", ""),
            "importance": int(args.get("importance", 5)),
            "quote_en": args.get("quote_en", ""),
            "quote_ru": args.get("quote_ru", ""),
            "date": now,
        })
        return "Сохранено."

    listing = "\n\n".join(
        f'url: {c["url"]}\nисточник: {c["source"]}\nзаголовок: {c["title"]}\nаннотация: {c["snippet"]}'
        for c in deep
    )
    messages = [{"role": "user", "content": "Новости для разбора:\n\n" + listing}]

    for turn in range(MAX_AGENT_TURNS):
        resp = client.messages.create(
            model=SMART_MODEL,
            max_tokens=4000,
            system=AGENT_SYSTEM,
            tools=TOOLS,
            messages=messages,
        )
        messages.append({"role": "assistant", "content": resp.content})
        if resp.stop_reason == "pause_turn":
            continue
        if resp.stop_reason != "tool_use":
            break
        results = []
        for block in resp.content:
            if block.type != "tool_use":
                continue
            if block.name == "open_url":
                out = open_url(block.input.get("url", ""))
            elif block.name == "save_item":
                out = save_item(block.input)
            else:
                out = "Неизвестный инструмент."
            results.append({"type": "tool_result", "tool_use_id": block.id, "content": out})
        if not results:
            break
        messages.append({"role": "user", "content": results})
    else:
        print("[агент остановлен по лимиту шагов]")
    return saved


# ============ ШАГ 4: СТРАНИЦА ============

PAGE_TEMPLATE = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Моя лента новостей</title>
<style>
:root {{
  --bg: #fbfaf7; --text: #1d1d1b; --muted: #6b6a64; --line: #d9d6cc;
  --accent: #1f4e6b; --quote: #efece4;
}}
@media (prefers-color-scheme: dark) {{
  :root {{ --bg: #16191c; --text: #e8e6e0; --muted: #9a9890; --line: #2f3338;
          --accent: #7fb2d3; --quote: #1f2428; }}
}}
* {{ box-sizing: border-box; }}
body {{ margin: 0; background: var(--bg); color: var(--text);
  font: 18px/1.6 Georgia, "Times New Roman", serif; }}
main {{ max-width: 680px; margin: 0 auto; padding: 24px 18px 64px; }}
h1 {{ font-size: 1.9rem; margin: 0 0 4px; }}
.updated {{ color: var(--muted); font-size: .9rem; margin: 0 0 20px; }}
nav {{ display: flex; flex-wrap: wrap; gap: 6px 14px; margin-bottom: 8px;
  padding-bottom: 16px; border-bottom: 1px solid var(--line); font: .95rem system-ui, sans-serif; }}
nav a {{ color: var(--accent); text-decoration: none; }}
h2 {{ font-size: 1.35rem; margin: 40px 0 6px; padding-top: 8px;
  border-top: 2px solid var(--text); }}
article {{ padding: 16px 0; border-bottom: 1px solid var(--line); }}
article h3 {{ font-size: 1.1rem; line-height: 1.35; margin: 0 0 6px; }}
article h3 a {{ color: inherit; text-decoration: none; }}
article h3 a:hover {{ text-decoration: underline; }}
article p {{ margin: 6px 0; }}
.meta {{ color: var(--muted); font: .85rem system-ui, sans-serif; }}
blockquote {{ margin: 10px 0; padding: 8px 14px; background: var(--quote);
  border-left: 3px solid var(--accent); font-size: .95rem; }}
blockquote .ru {{ display: block; color: var(--muted); margin-top: 4px; }}
.empty {{ color: var(--muted); }}
a:focus-visible {{ outline: 2px solid var(--accent); outline-offset: 2px; }}
</style>
</head>
<body>
<main>
<h1>Моя лента новостей</h1>
<p class="updated">Обновлено {updated}</p>
<nav>{nav}</nav>
{sections}
</main>
</body>
</html>
"""


def e(s):
    return html.escape(str(s or ""), quote=True)


def build_page(items):
    sections, nav = [], []
    for n, topic in enumerate(TOPICS):
        group = [i for i in items if i.get("topic") == topic]
        if not group:
            continue
        group.sort(key=lambda i: (i["date"][:10], i.get("importance", 0)), reverse=True)
        nav.append(f'<a href="#t{n}">{e(topic)}</a>')
        parts = [f'<h2 id="t{n}">{e(topic)}</h2>']
        for it in group:
            day = dt.datetime.fromisoformat(it["date"]).strftime("%d.%m")
            quote = ""
            if it.get("quote_en"):
                quote = (f'<blockquote lang="en">{e(it["quote_en"])}'
                         f'<span class="ru" lang="ru">{e(it.get("quote_ru", ""))}</span></blockquote>')
            parts.append(
                f'<article><h3><a href="{e(it["url"])}" target="_blank" rel="noopener">'
                f'{e(it["title_ru"])}</a></h3>'
                f'<p>{e(it["summary_ru"])}</p>{quote}'
                f'<div class="meta">{e(it["source"])}, {day}</div></article>'
            )
        sections.append("\n".join(parts))
    if not sections:
        sections = ['<p class="empty">Пока нет новостей. Первый запуск ещё не завершился.</p>']
    updated = dt.datetime.now(dt.timezone.utc).strftime("%d.%m.%Y %H:%M UTC")
    DOCS.mkdir(parents=True, exist_ok=True)
    PAGE_FILE.write_text(
        PAGE_TEMPLATE.format(updated=updated, nav="".join(nav), sections="\n".join(sections)),
        encoding="utf-8",
    )


# ============ ГЛАВНЫЙ ЗАПУСК ============

def main():
    import anthropic

    client = anthropic.Anthropic()  # ключ берётся из переменной ANTHROPIC_API_KEY
    today = dt.date.today()
    seen = load_json(SEEN_FILE, {})
    items = load_json(ITEMS_FILE, [])

    cands = fetch_candidates(seen)
    print(f"Новых заголовков: {len(cands)}")

    if cands:
        scores = triage(client, cands)
        ranked = sorted(
            (i for i, (s, _) in scores.items() if s >= MIN_SCORE),
            key=lambda i: scores[i][0],
            reverse=True,
        )
        deep_idx = ranked[:MAX_DEEP]
        deep = [cands[i] for i in deep_idx]
        print(f"Отобрано для разбора: {len(deep)}")

        if deep:
            try:
                new_items = run_agent(client, deep)
                items.extend(new_items)
                print(f"Сохранено новостей: {len(new_items)}")
            except Exception as ex:
                print(f"[агент: ошибка] {ex}")
                ranked = []  # не помечаем разбираемое как прочитанное, попробуем снова
                deep_idx = [i for i in scores if scores[i][0] >= MIN_SCORE]

        # помечаем прочитанным всё, что оценено, кроме высокооценённого сверх лимита
        overflow = set(ranked[MAX_DEEP:]) | (set(deep_idx) if not ranked else set())
        for i in scores:
            if i not in overflow:
                seen[cands[i]["url"]] = today.isoformat()

    # чистим старое
    cutoff = (today - dt.timedelta(days=KEEP_DAYS)).isoformat()
    items = [i for i in items if i["date"][:10] >= cutoff]
    seen = {u: d for u, d in seen.items() if d >= (today - dt.timedelta(days=30)).isoformat()}

    save_json(SEEN_FILE, seen)
    save_json(ITEMS_FILE, items)
    build_page(items)
    print("Страница обновлена.")


if __name__ == "__main__":
    main()
