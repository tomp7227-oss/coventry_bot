"""Бот канала про Ковентри Сити. Этап 5: история и ежедневная статистика.
Запускается по расписанию в GitHub Actions. Состояние хранится в state.json."""
import html as html_lib
import json, os, random, re, sys, time
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import feedparser
import requests

TG_TOKEN = os.environ["TELEGRAM_TOKEN"]
CHANNEL = os.environ["CHANNEL_ID"]            # например @coventry_ru
FD_KEY = os.environ["FOOTBALL_API_KEY"]       # football-data.org
GEMINI_KEY = os.environ["GEMINI_API_KEY"]
# модели пробуются по очереди: если первая недоступна (404/403), берётся следующая
GEMINI_MODELS = [m for m in (os.environ.get("GEMINI_MODEL"), "gemini-3.5-flash-lite",
                             "gemini-3.8-flash", "gemini-3.1-flash-lite") if m]
_GOOD_MODEL = []                # запоминаем рабочую модель на время запуска

TEAM_NAME = "Coventry"
COMPETITION = "PL"
# (название источника, ссылка, нужен ли фильтр по слову "coventry")
FEEDS = [
    ("Coventry Live", "https://www.coventrytelegraph.net/sport/football/coventry-city-fc/?service=rss", False),
    ("BBC Sport", "https://feeds.bbci.co.uk/sport/football/teams/coventry-city/rss.xml", False),
    ("BBC Sport", "https://feeds.bbci.co.uk/sport/football/rss.xml", True),
    ("Sky Sports", "https://www.skysports.com/rss/11095", True),
    ("Sky Sports", "https://www.skysports.com/rss/11661", True),
]
NEWS_SLOTS = [10, 20]         # во сколько (часы по Киеву) выходит новость
SLOT_WINDOW_HOURS = 3         # если запуск опоздал, новость ещё выйдет в течение этого окна
MAX_AGE_HOURS = 36            # новости старше не публикуются
UA = "Mozilla/5.0 (compatible; CoventryChannelBot/1.0)"
# заголовки, похожие на слова тренера или игрока (окончательно решает Gemini)
QUOTE_RE = re.compile(r"\b(says?|admits?|reacts?|reaction|insists?|speaks?|post-match|press conference|"
                      r"hails?|praises?|delighted|disappointed|frustrated|explains?|responds?|reveals?|told)\b", re.I)
STATE_FILE = "state.json"
STATS_HOUR = 16               # во сколько (час по Киеву) выходит статистика
HISTORY_HOUR = 13             # во сколько (час по Киеву) выходит исторический пост
FACTS_FILE = "facts.json"     # база проверенных исторических фактов
NAMES = {}                    # кэш русских фамилий игроков
_CACHE = {}                   # кэш ответов football-data в пределах одного запуска
FD = "https://api.football-data.org/v4"


# ---------- Часовые пояса ----------
def tz(*names):
    for n in names:
        try:
            return ZoneInfo(n)
        except Exception:
            pass
    return timezone.utc


LONDON = tz("Europe/London")
KYIV = tz("Europe/Kyiv", "Europe/Kiev")
MOSCOW = tz("Europe/Moscow")

# ---------- Клубы: русское название и цвет ----------
CLUBS = {
    "arsenal": ("Арсенал", "🔴"),
    "aston villa": ("Астон Вилла", "🟣"),
    "bournemouth": ("Борнмут", "🔴"),
    "brentford": ("Брентфорд", "🔴"),
    "brighton and hove albion": ("Брайтон", "🔵"),
    "burnley": ("Бёрнли", "🟣"),
    "chelsea": ("Челси", "🔵"),
    "coventry city": ("Ковентри Сити", "🔵"),
    "crystal palace": ("Кристал Пэлас", "🔵"),
    "everton": ("Эвертон", "🔵"),
    "fulham": ("Фулхэм", "⚪"),
    "hull city": ("Халл Сити", "🟠"),
    "ipswich town": ("Ипсвич", "🔵"),
    "leeds united": ("Лидс Юнайтед", "⚪"),
    "leicester city": ("Лестер", "🔵"),
    "liverpool": ("Ливерпуль", "🔴"),
    "manchester city": ("Манчестер Сити", "🔵"),
    "manchester united": ("Манчестер Юнайтед", "🔴"),
    "middlesbrough": ("Мидлсбро", "🔴"),
    "millwall": ("Миллуолл", "🔵"),
    "newcastle united": ("Ньюкасл", "⚫"),
    "norwich city": ("Норвич", "🟡"),
    "nottingham forest": ("Ноттингем Форест", "🔴"),
    "southampton": ("Саутгемптон", "🔴"),
    "sunderland": ("Сандерленд", "🔴"),
    "tottenham hotspur": ("Тоттенхэм", "⚪"),
    "west ham united": ("Вест Хэм", "🟣"),
    "wolverhampton wanderers": ("Вулверхэмптон", "🟠"),
}
COMPETITIONS = {
    "premier league": "Премьер-лига",
    "championship": "Чемпионшип",
    "fa cup": "Кубок Англии",
    "efl cup": "Кубок лиги",
}


def norm(name):
    n = name.lower().replace("&", "and")
    n = re.sub(r"\b(afc|fc)\b", "", n)
    return re.sub(r"\s+", " ", n).strip()


def club(name):
    """Возвращает (русское название, цветной кружок)."""
    if norm(name) in CLUBS:
        return CLUBS[norm(name)]
    print("Нет в словаре клубов:", name)
    return re.sub(r"\b(AFC|FC)\b", "", name).strip(), "⚪"


def comp_ru(name):
    return COMPETITIONS.get(name.lower(), name)


def plural(n, forms):
    n = abs(n)
    if n % 10 == 1 and n % 100 != 11:
        return forms[0]
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return forms[1]
    return forms[2]


def ru_name(full):
    """Фамилия игрока по-русски (через Gemini, с кэшем). Если не вышло, латиница."""
    full = full.strip()
    if full in NAMES:
        return NAMES[full]
    fallback = full.split(" ")[-1]
    try:
        out = gemini(
            "Как фамилия этого футболиста пишется по-русски в российской спортивной прессе? "
            f"Имя: {full}. Ответь только фамилией по-русски, без пояснений."
        ).strip().split("\n")[0].strip(" .\"'«»")
        if re.fullmatch(r"[А-Яа-яЁё\- ]{2,30}", out):
            NAMES[full] = out
            return out
    except Exception as ex:
        print("name error", ex)
    return fallback


def esc(t):
    return t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def parse_dt(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


# ---------- Состояние, Telegram, API ----------
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            s = json.load(f)
    except FileNotFoundError:
        s = {}
    defaults = {"news": [], "results": [], "previews": [], "team_id": None, "init": False,
                "queue": [], "slots_done": [], "titles": [],
                "stats_done": [], "stats_last": None, "rubric_last": {}, "names": {}, "fact_kind": None, "quote_last": None, "lineups": [],
                "history_used": {}, "history_done": [], "rubric_key": {}}
    for k, v in defaults.items():
        s.setdefault(k, v)
    return s


def save_state(s):
    s["news"] = s["news"][-600:]
    s["results"] = s["results"][-100:]
    s["previews"] = s["previews"][-100:]
    s["slots_done"] = s["slots_done"][-20:]
    s["titles"] = s["titles"][-150:]
    s["stats_done"] = s["stats_done"][-20:]
    s["lineups"] = s["lineups"][-50:]
    s["history_done"] = s["history_done"][-20:]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=1)


def tg_send(text):
    r = requests.post(
        f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
        json={"chat_id": CHANNEL, "text": text, "parse_mode": "HTML",
              "disable_web_page_preview": False},
        timeout=30,
    )
    if not r.ok:
        print("Telegram error:", r.text, file=sys.stderr)
    return r.ok


def fd_get(path):
    if path in _CACHE:
        return _CACHE[path]
    r = requests.get(FD + path, headers={"X-Auth-Token": FD_KEY}, timeout=30)
    if r.status_code == 429:          # лимит запросов: ждём и пробуем ещё раз
        time.sleep(30)
        r = requests.get(FD + path, headers={"X-Auth-Token": FD_KEY}, timeout=30)
    r.raise_for_status()
    _CACHE[path] = r.json()
    return _CACHE[path]


def gemini(prompt, as_json=False):
    body = {"contents": [{"parts": [{"text": prompt}]}]}
    if as_json:
        body["generationConfig"] = {"responseMimeType": "application/json"}
    models = _GOOD_MODEL + [m for m in GEMINI_MODELS if m not in _GOOD_MODEL]
    last = None
    for model in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        r = requests.post(url, params={"key": GEMINI_KEY}, json=body, timeout=60)
        if r.status_code in (403, 404):          # модель отключена или недоступна: пробуем следующую
            print(f"Gemini: модель {model} недоступна ({r.status_code}), пробую другую")
            last = r
            continue
        r.raise_for_status()
        if model not in _GOOD_MODEL:
            _GOOD_MODEL[:] = [model]
            print("Gemini: работает модель", model)
        text = r.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
        if as_json:
            text = re.sub(r"^```(?:json)?|```$", "", text).strip()
            return json.loads(text)
        return text
    last.raise_for_status()
    raise RuntimeError("Ни одна модель Gemini не доступна")


# ---------- Новости: очередь и публикация по расписанию ----------
def entry_time(e):
    t = e.get("published_parsed") or e.get("updated_parsed")
    if t:
        return datetime(*t[:6], tzinfo=timezone.utc)
    return datetime.now(timezone.utc)


def title_words(title):
    return set(re.findall(r"\w{4,}", title.lower()))


def similar(a, b):
    wa, wb = title_words(a), title_words(b)
    return bool(wa and wb) and len(wa & wb) / len(wa | wb) >= 0.6


def collect_news(state):
    """Забирает свежие статьи из лент и кладёт подходящие в очередь."""
    seen = set(state["news"])
    now = datetime.now(timezone.utc)
    for source, url, need_filter in FEEDS:
        try:
            feed = feedparser.parse(url, agent=UA)
        except Exception as ex:
            print("feed error", url, ex)
            continue
        print(f"Лента {source}: {len(feed.entries)} записей ({url})")
        for e in feed.entries:
            key = e.get("id") or e.get("link")
            if not key or key in seen:
                continue
            seen.add(key)
            state["news"].append(key)
            title = e.get("title", "").strip()
            summary = html_lib.unescape(re.sub(r"<[^>]+>", "", e.get("summary", ""))).strip()
            if need_filter and "coventry" not in (title + " " + summary).lower():
                continue
            ts = entry_time(e)
            if now - ts > timedelta(hours=MAX_AGE_HOURS):
                continue
            if any(similar(title, t) for t in state["titles"]):
                continue
            state["titles"].append(title)
            state["queue"].append({"title": title, "summary": summary[:600],
                                   "link": e.get("link", ""), "source": source,
                                   "ts": ts.isoformat(), "quote": bool(QUOTE_RE.search(title))})


def fetch_article(url):
    """Пытается достать текст статьи. Если сайт не пускает, возвращает пустую строку."""
    try:
        r = requests.get(url, headers={"User-Agent": UA}, timeout=20)
        if not r.ok:
            return ""
        page = re.sub(r"(?is)<(script|style|noscript).*?</\1>", " ", r.text)
        paras = re.findall(r"(?is)<p[^>]*>(.*?)</p>", page)
        text = " ".join(html_lib.unescape(re.sub(r"<[^>]+>", "", p)).strip() for p in paras)
        return re.sub(r"\s+", " ", text)[:3000]
    except Exception as ex:
        print("article fetch error", ex)
        return ""


def post_one_news(state):
    """Возвращает 'posted', 'none' (подходящего нет) или 'error' (повторить позже)."""
    queue = state["queue"]
    if not queue:
        return "none"
    today = datetime.now(KYIV).date().isoformat()
    quote_ok = state.get("quote_last") != today        # слова тренера: не больше одного поста в день
    cands = sorted(queue, key=lambda q: q["ts"], reverse=True)
    if quote_ok:
        cands.sort(key=lambda q: not q.get("quote"))   # такие новости идут первыми
    cands = cands[:8]
    listing = "\n".join(
        f"{i}. [{c['source']}]{' (возможно, слова тренера/игрока)' if c.get('quote') else ''} "
        f"{c['title']} - {c['summary'][:200]}" for i, c in enumerate(cands))
    quote_hint = ("Если среди новостей есть слова тренера или игроков Ковентри Сити (пресс-конференция, "
                  "реакция на матч), выбери именно такую новость. " if quote_ok else "")
    try:
        choice = gemini(
            "Вот список свежих футбольных новостей.\n" + listing + "\n\n"
            "Выбери ОДНУ самую интересную для болельщиков футбольного клуба Ковентри Сити "
            "(мужская первая команда, Премьер-лига). Новости про другие клубы, регби, хоккей и другие "
            "команды с названием Ковентри не подходят. Если подходящих нет, pick = -1. " + quote_hint +
            "В drop перечисли номера других новостей, которые рассказывают о том же событии. "
            'Ответь только JSON: {"pick": число, "drop": [числа]}',
            as_json=True)
        pick = int(choice["pick"])
        drop = [int(x) for x in choice.get("drop", [])]
    except Exception as ex:
        print("gemini choose error", ex)
        return "error"

    def remove(items):
        gone = {id(x) for x in items}
        state["queue"] = [q for q in state["queue"] if id(q) not in gone]

    if pick < 0 or pick >= len(cands):
        remove(cands)
        return "none"
    item = cands[pick]
    quote_mode = bool(item.get("quote")) and quote_ok
    article = fetch_article(item["link"]) or item["summary"]
    quote_rules = (
        "- Это слова тренера или игрока. В заголовке назови, кто говорит: 'Лэмпард о ...' или "
        "'Лэмпард после матча: ...'. В тексте передай главную мысль и о чём шла речь "
        "(матч, игрок, ситуация). Не пиши, что это было до или после матча, если из текста не ясно.\n"
        if quote_mode else "")
    try:
        out = gemini(
            "Ты ведёшь русскоязычный Telegram-канал о футбольном клубе Ковентри Сити. "
            "Напиши пост по новости ниже.\n"
            "Правила:\n"
            "- Пиши как увлечённый болельщик-редактор: живо, просто, без канцелярита и штампов "
            "(не используй 'стоит отметить', 'важно подчеркнуть', 'в свою очередь').\n"
            "- 2-3 коротких предложения. Заголовок до 8 слов.\n"
            "- Используй только факты из текста. Ничего не выдумывай и не добавляй от себя.\n"
            "- Слова тренера или игрока передавай своими словами ('Лэмпард сказал, что...'), "
            "без кавычек. Не копируй фразы из оригинала.\n"
            + quote_rules +
            "- Имена пиши по-русски. Без эмодзи и без markdown.\n"
            'Ответь только JSON: {"headline": "...", "body": "..."}\n\n'
            f"Заголовок оригинала: {item['title']}\nТекст: {article}",
            as_json=True)
        headline, body = out["headline"].strip(), out["body"].strip()
    except Exception as ex:
        print("gemini write error", ex)
        return "error"
    icon = "🎙" if quote_mode else "📰"
    msg = (f"{icon} <b>{esc(headline)}</b>\n\n{esc(body)}\n\n"
           f"🔗 <a href=\"{item['link']}\">{esc(item['source'])}</a>")
    if not tg_send(msg):
        return "error"
    if quote_mode:
        state["quote_last"] = today
    remove([item] + [cands[i] for i in drop if 0 <= i < len(cands)])
    return "posted"


def do_news(state):
    collect_news(state)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=MAX_AGE_HOURS)
    state["queue"] = [q for q in state["queue"] if parse_dt(q["ts"]) > cutoff][-30:]
    now_k = datetime.now(KYIV)
    for hour in NEWS_SLOTS:
        slot = now_k.replace(hour=hour, minute=0, second=0, microsecond=0)
        key = f"{slot:%Y-%m-%d}-{hour}"
        if key in state["slots_done"] or not (slot <= now_k < slot + timedelta(hours=SLOT_WINDOW_HOURS)):
            continue
        result = post_one_news(state)
        print(f"Слот {key}: {result}")
        if result != "error":
            state["slots_done"].append(key)
        break


# ---------- Матчи: оформление постов ----------
def get_team_id(state):
    if state["team_id"]:
        return state["team_id"]
    for t in fd_get(f"/competitions/{COMPETITION}/teams")["teams"]:
        if TEAM_NAME.lower() in t["name"].lower():
            state["team_id"] = t["id"]
            return t["id"]
    raise RuntimeError("Команда не найдена в турнире")


def standings_text(team_id):
    try:
        table = fd_get(f"/competitions/{COMPETITION}/standings")["standings"][0]["table"]
        for r in table:
            if r["team"]["id"] == team_id:
                p = r["playedGames"]
                return (
                    f"📊 Сейчас команда на {r['position']}-м месте: "
                    f"{r['points']} {plural(r['points'], ('очко', 'очка', 'очков'))} "
                    f"после {p} {'матча' if p % 10 == 1 and p % 100 != 11 else 'матчей'} "
                    f"({r['won']} {plural(r['won'], ('победа', 'победы', 'побед'))}, "
                    f"{r['draw']} {plural(r['draw'], ('ничья', 'ничьи', 'ничьих'))}, "
                    f"{r['lost']} {plural(r['lost'], ('поражение', 'поражения', 'поражений'))}), "
                    f"разница мячей {r['goalDifference']:+d}."
                )
    except Exception as ex:
        print("standings error", ex)
    return ""


def times_text(when):
    k, m, l = when.astimezone(KYIV), when.astimezone(MOSCOW), when.astimezone(LONDON)
    return (f"🕐 {k:%d.%m}, {k:%H:%M} по Киеву · {m:%H:%M} по Москве "
            f"· {l:%H:%M} по Лондону")


def preview_head(when, now):
    hours = (when - now).total_seconds() / 3600
    if hours <= 3:
        return random.choice(["⚽ Матч уже совсем скоро", "⚽ Скоро в бой"])
    if when.astimezone(KYIV).date() == now.astimezone(KYIV).date():
        return random.choice(["⚽ Сегодня играем", "⚽ Матч сегодня"])
    return random.choice(["⚽ Уже завтра", "⚽ Завтра на поле"])


def preview_post(m, team_id, when, now):
    rh, ch = club(m["homeTeam"]["name"])
    ra, ca = club(m["awayTeam"]["name"])
    return (f"<b>{preview_head(when, now)}</b>\n\n"
            f"{ch} {esc(rh)} — {esc(ra)} {ca}\n"
            f"🏆 {esc(comp_ru(m['competition']['name']))}\n"
            f"{times_text(when)}\n\n{form_line(team_id)}{standings_text(team_id)}").strip()


def scorers_text(match_id, team_id):
    """Авторы голов. Если API не отдаёт их на бесплатном тарифе, строка пропускается."""
    try:
        goals = fd_get(f"/matches/{match_id}").get("goals") or []
    except Exception as ex:
        print("goals error", ex)
        return ""
    ours, theirs = [], []
    for g in goals:
        full = ((g.get("scorer") or {}).get("name") or "").strip()
        if not full:
            continue
        name = ru_name(full)
        if g.get("type") == "OWN":
            name += " (а/г)"
        item = f"{esc(name)} {g.get('minute', '')}'"
        (ours if (g.get("team") or {}).get("id") == team_id else theirs).append(item)
    lines = []
    if ours:
        lines.append("⚽ Ковентри: " + ", ".join(ours))
    if theirs:
        lines.append("⚽ Соперник: " + ", ".join(theirs))
    return "\n".join(lines)


def result_post(m, team_id):
    rh, ch = club(m["homeTeam"]["name"])
    ra, ca = club(m["awayTeam"]["name"])
    sh, sa = m["score"]["fullTime"]["home"], m["score"]["fullTime"]["away"]
    is_home = m["homeTeam"]["id"] == team_id
    ours, theirs = (sh, sa) if is_home else (sa, sh)
    if ours > theirs:
        head = random.choice(["🔥 Победа!", "💙 Победа «Ковентри»!"])
    elif ours == theirs:
        head = random.choice(["🤝 Ничья", "🤝 Очко в копилку"])
    else:
        head = random.choice(["😔 Поражение", "❌ Проигрыш"])
    parts = [
        f"<b>{head}</b>",
        f"{ch} <b>{esc(rh)} {sh}:{sa} {esc(ra)}</b> {ca}\n🏆 {esc(comp_ru(m['competition']['name']))}",
    ]
    sc = scorers_text(m["id"], team_id)
    if sc:
        parts.append(sc)
    st = standings_text(team_id)
    if st:
        parts.append(st)
    return "\n\n".join(parts)


def do_matches(state):
    team_id = get_team_id(state)
    now = datetime.now(timezone.utc)

    # Результаты
    for m in fd_get(f"/teams/{team_id}/matches?status=FINISHED")["matches"]:
        if m["id"] in state["results"]:
            continue
        # Старые матчи и первый запуск: просто запоминаем, не публикуем
        if now - parse_dt(m["utcDate"]) > timedelta(days=3) or not state["init"]:
            state["results"].append(m["id"])
            continue
        if tg_send(result_post(m, team_id)):
            state["results"].append(m["id"])

    # Анонсы за 24 часа до матча
    for m in fd_get(f"/teams/{team_id}/matches?status=SCHEDULED,TIMED")["matches"]:
        if m["id"] in state["previews"]:
            continue
        when = parse_dt(m["utcDate"])
        if timedelta(0) < when - now <= timedelta(hours=24):
            if tg_send(preview_post(m, team_id, when, now)):
                state["previews"].append(m["id"])


# ---------- Стартовые составы ----------
def ru_names(fulls):
    """Русские фамилии списком, одним запросом к Gemini (с кэшем)."""
    todo = [f for f in fulls if f not in NAMES]
    if todo:
        try:
            out = gemini(
                "Напиши фамилии футболистов по-русски, как принято в российской спортивной прессе. "
                "Список: " + "; ".join(todo) + '. Ответь только JSON-объектом вида '
                '{"имя из списка": "фамилия по-русски"}', as_json=True)
            for k, v in out.items():
                if k in todo and re.fullmatch(r"[А-Яа-яЁё\- ]{2,30}", str(v)):
                    NAMES[k] = str(v)
        except Exception as ex:
            print("names error", ex)
    return {f: NAMES.get(f, f.split(" ")[-1]) for f in fulls}


def position_group(pos):
    p = (pos or "").lower()
    if "keeper" in p:
        return 0
    if "midfield" in p:
        return 2
    if "back" in p or "defen" in p:
        return 1
    if any(w in p for w in ("winger", "forward", "striker", "offence", "attack")):
        return 3
    return None


def lineup_post(m, team_id):
    """Пост со стартовым составом или None, если API его не отдаёт."""
    side = m["homeTeam"] if m["homeTeam"]["id"] == team_id else m["awayTeam"]
    start = side.get("lineup") or []
    if len(start) < 11:
        return None
    bench = side.get("bench") or []
    ru = ru_names([p["name"] for p in start + bench])
    rh, ch = club(m["homeTeam"]["name"])
    ra, ca = club(m["awayTeam"]["name"])
    lines = [f"<b>📋 Стартовый состав «Ковентри»</b>",
             f"{ch} {esc(rh)} — {esc(ra)} {ca}\n🏆 {esc(comp_ru(m['competition']['name']))}"]
    if side.get("formation"):
        lines.append(f"Схема: {esc(str(side['formation']))}")
    groups = {0: [], 1: [], 2: [], 3: []}
    unknown = 0
    for p in start:
        g = position_group(p.get("position"))
        if g is None:
            unknown += 1
        else:
            groups[g].append(esc(ru[p["name"]]))
    if unknown > 2:                                   # позиции не пришли: простой список
        lines.append("Состав: " + ", ".join(esc(ru[p["name"]]) for p in start))
    else:
        titles = {0: "🧤 Вратарь", 1: "🛡 Защита", 2: "⚙️ Полузащита", 3: "⚡ Нападение"}
        lines.append("\n".join(f"{titles[g]}: {', '.join(v)}" for g, v in groups.items() if v))
    if bench:
        lines.append("🔁 Запасные: " + ", ".join(esc(ru[p["name"]]) for p in bench))
    return "\n\n".join(lines)


def do_lineups(state):
    team_id = get_team_id(state)
    now = datetime.now(timezone.utc)
    for m in fd_get(f"/teams/{team_id}/matches?status=SCHEDULED,TIMED")["matches"]:
        when = parse_dt(m["utcDate"])
        if m["id"] in state["lineups"] or not (timedelta(0) < when - now <= timedelta(minutes=100)):
            continue
        full = fd_get(f"/matches/{m['id']}")
        text = lineup_post(full, team_id)
        if not text:
            print(f"Состав матча {m['id']}: пока пусто (или бесплатный тариф его не отдаёт)")
            continue
        if tg_send(text):
            state["lineups"].append(m["id"])
            print("Состав опубликован:", m["id"])


# ---------- Статистические рубрики (на следующий день после матча) ----------
EMO = {"W": "✅", "D": "🤝", "L": "❌"}


def season_start():
    n = datetime.now(timezone.utc)
    return datetime(n.year if n.month >= 7 else n.year - 1, 7, 1, tzinfo=timezone.utc)


def season_finished(team_id):
    ms = fd_get(f"/teams/{team_id}/matches?status=FINISHED")["matches"]
    ms = [m for m in ms if parse_dt(m["utcDate"]) >= season_start()
          and m["score"]["fullTime"]["home"] is not None]
    return sorted(ms, key=lambda m: m["utcDate"])


def gf_ga(m, team_id):
    h, a = m["score"]["fullTime"]["home"], m["score"]["fullTime"]["away"]
    return (h, a) if m["homeTeam"]["id"] == team_id else (a, h)


def outcome(m, team_id):
    gf, ga = gf_ga(m, team_id)
    return "W" if gf > ga else "D" if gf == ga else "L"


def form_line(team_id):
    try:
        ms = season_finished(team_id)[-5:]
    except Exception:
        return ""
    if len(ms) < 3:
        return ""
    return "📈 Последние матчи: " + "".join(EMO[outcome(m, team_id)] for m in ms) + "\n"


def n_matches(n):
    return f"{n} {plural(n, ('матч', 'матча', 'матчей'))}"


def rubric_scorers(team_id, state):
    data = fd_get(f"/competitions/{COMPETITION}/scorers?limit=100")["scorers"]
    mine = [s for s in data if s["team"]["id"] == team_id]
    for s in mine:
        s["_c"] = (s.get("goals") or 0) + (s.get("assists") or 0)
    mine = sorted((s for s in mine if s["_c"] > 0),
                  key=lambda s: (s["_c"], s.get("goals") or 0), reverse=True)[:3]
    if len(mine) < 2:
        return None
    nums = ["1️⃣", "2️⃣", "3️⃣"]
    lines = []
    for i, s in enumerate(mine):
        g, a = s.get("goals") or 0, s.get("assists") or 0
        parts = []
        if g:
            parts.append(f"{g} {plural(g, ('гол', 'гола', 'голов'))}")
        if a:
            parts.append(f"{a} {plural(a, ('голевая передача', 'голевые передачи', 'голевых передач'))}")
        lines.append(f"{nums[i]} — {esc(ru_name(s['player']['name']))} ({', '.join(parts)})")
    head = random.choice(["🔢 Голевые действия сезона", "🎯 Кто делает результат"])
    return f"<b>{head}</b>\n\nТоп-3 по голам и передачам вместе:\n\n" + "\n".join(lines)


def rubric_form(team_id, state):
    allm = season_finished(team_id)
    ms = allm[-5:]
    if len(ms) < 3:
        return None
    lines, w, d, l, gf, ga = [], 0, 0, 0, 0, 0
    for m in ms:
        o = outcome(m, team_id)
        w, d, l = w + (o == "W"), d + (o == "D"), l + (o == "L")
        a, b = gf_ga(m, team_id)
        gf, ga = gf + a, ga + b
        rh, _ = club(m["homeTeam"]["name"])
        ra, _ = club(m["awayTeam"]["name"])
        sh, sa = m["score"]["fullTime"]["home"], m["score"]["fullTime"]["away"]
        lines.append(f"{EMO[o]} {esc(rh)} {sh}:{sa} {esc(ra)}")
    text = (f"<b>📈 Форма «Ковентри»</b>\n\nПоследние {len(ms)} матчей:\n\n" + "\n".join(lines) +
            f"\n\nИтого: {w} {plural(w, ('победа', 'победы', 'побед'))}, "
            f"{d} {plural(d, ('ничья', 'ничьи', 'ничьих'))}, "
            f"{l} {plural(l, ('поражение', 'поражения', 'поражений'))}. Мячи {gf}:{ga}.")
    # серии
    unbeaten = winless = 0
    for m in reversed(allm):
        if outcome(m, team_id) != "L":
            unbeaten += 1
        else:
            break
    for m in reversed(allm):
        if outcome(m, team_id) != "W":
            winless += 1
        else:
            break
    if unbeaten >= 3:
        text += f"\n\n🔥 Серия без поражений: {n_matches(unbeaten)}."
    elif winless >= 3:
        text += f"\n\n⚠️ Серия без побед: {n_matches(winless)}."
    return text


def rubric_homeaway(team_id, state):
    tables = {t["type"]: t["table"] for t in fd_get(f"/competitions/{COMPETITION}/standings")["standings"]}

    def row(kind):
        return next(r for r in tables[kind] if r["team"]["id"] == team_id)

    home, away = row("HOME"), row("AWAY")
    if not home["playedGames"] or not away["playedGames"]:
        return None

    def line(icon, label, r):
        return (f"{icon} {label}: {n_matches(r['playedGames'])}, {r['won']} {plural(r['won'], ('победа', 'победы', 'побед'))}, "
                f"{r['draw']} {plural(r['draw'], ('ничья', 'ничьи', 'ничьих'))}, "
                f"{r['lost']} {plural(r['lost'], ('поражение', 'поражения', 'поражений'))}, "
                f"мячи {r['goalsFor']}:{r['goalsAgainst']}, "
                f"{r['points']} {plural(r['points'], ('очко', 'очка', 'очков'))}")

    diff = home["points"] / home["playedGames"] - away["points"] / away["playedGames"]
    if diff > 0.5:
        verdict = "Дома «Ковентри» заметно сильнее, чем в гостях."
    elif diff < -0.5:
        verdict = "В гостях «Ковентри» набирает больше, чем дома."
    else:
        verdict = "Дома и в гостях результаты примерно одинаковые."
    return ("<b>🏟 Дома и в гостях</b>\n\n" + line("🏠", "Дома", home) + "\n\n" +
            line("✈️", "В гостях", away) + "\n\n" + verdict)


def rubric_fact(team_id, state):
    ms = season_finished(team_id)
    n = len(ms)
    if n < 3:
        return None
    gf = sum(gf_ga(m, team_id)[0] for m in ms)
    ga = sum(gf_ga(m, team_id)[1] for m in ms)
    facts = [
        ("cs", f"🧱 «На ноль» «Ковентри» сыграл {sum(1 for m in ms if gf_ga(m, team_id)[1] == 0)} "
               f"из {n} матчей в этом сезоне."),
        ("avg", f"⚽ В среднем команда забивает {gf / n:.1f} и пропускает {ga / n:.1f} гола за матч."),
    ]
    second = total = 0
    for m in ms:
        ht = (m["score"].get("halfTime") or {})
        if ht.get("home") is None:
            continue
        mine_ft = gf_ga(m, team_id)[0]
        mine_ht = ht["home"] if m["homeTeam"]["id"] == team_id else ht["away"]
        second += mine_ft - mine_ht
        total += mine_ft
    if total >= 5:
        facts.append(("half", f"⏱ {second} из {total} своих голов «Ковентри» забил во втором тайме."))
    wins = [m for m in ms if outcome(m, team_id) == "W"]
    if wins:
        best = max(wins, key=lambda m: gf_ga(m, team_id)[0] - gf_ga(m, team_id)[1])
        a, b = gf_ga(best, team_id)
        rh, _ = club(best["homeTeam"]["name"])
        ra, _ = club(best["awayTeam"]["name"])
        sh, sa = best["score"]["fullTime"]["home"], best["score"]["fullTime"]["away"]
        facts.append(("win", f"💪 Самая крупная победа сезона: {esc(rh)} {sh}:{sa} {esc(ra)}."))
    pool = [f for f in facts if f[0] != state.get("fact_kind")] or facts
    kind, text = random.choice(pool)
    state["fact_kind"] = kind
    return f"<b>💡 Цифра дня</b>\n\n{text}"


def next_matches(team_id):
    ups = fd_get(f"/teams/{team_id}/matches?status=SCHEDULED,TIMED")["matches"]
    return sorted(ups, key=lambda m: m["utcDate"])


def has_match_today(team_id, now_k):
    today = now_k.date()
    for m in next_matches(team_id) + season_finished(team_id):
        if parse_dt(m["utcDate"]).astimezone(KYIV).date() == today:
            return True
    return False


def rubric_calendar(team_id, state):
    ups = next_matches(team_id)[:4]
    if not ups:
        return None
    lines = []
    for m in ups:
        k = parse_dt(m["utcDate"]).astimezone(KYIV)
        home = m["homeTeam"]["id"] == team_id
        r, c = club((m["awayTeam"] if home else m["homeTeam"])["name"])
        t = f", {k:%H:%M}" if m.get("status") == "TIMED" else ""
        lines.append(f"{'🏠' if home else '✈️'} {k:%d.%m}{t} — {c} {esc(r)}")
    return "<b>📅 Ближайшие матчи «Ковентри»</b>\n(время по Киеву)\n\n" + "\n".join(lines)


def rubric_table(team_id, state):
    tables = {t["type"]: t["table"] for t in fd_get(f"/competitions/{COMPETITION}/standings")["standings"]}
    table = tables["TOTAL"]
    idx = next(i for i, r in enumerate(table) if r["team"]["id"] == team_id)
    lines = []
    for r in table[max(0, idx - 2):min(len(table), idx + 3)]:
        name, _ = club(r["team"]["name"])
        row = f"{r['position']}. {esc(name)} — {r['points']}"
        lines.append(f"<b>{row}</b>" if r["team"]["id"] == team_id else row)
    text = "<b>📊 Таблица Премьер-лиги</b>\n\nВокруг «Ковентри»:\n\n" + "\n".join(lines)
    z = len(table) - 3                      # индекс первого места в зоне вылета
    if len(table) >= 18:
        mine = table[idx]["points"]
        if idx < z:
            gap = mine - table[z]["points"]
            text += f"\n\nОтрыв от зоны вылета: {gap} {plural(gap, ('очко', 'очка', 'очков'))}."
        else:
            gap = table[z - 1]["points"] - mine
            text += f"\n\nДо безопасной зоны: {gap} {plural(gap, ('очко', 'очка', 'очков'))}."
    return text


def form_emojis(team_id):
    try:
        ms = season_finished(team_id)[-5:]
        return "".join(EMO[outcome(m, team_id)] for m in ms) if len(ms) >= 3 else ""
    except Exception as ex:
        print("form error", ex)
        return ""


def rubric_opponent(team_id, state):
    ups = next_matches(team_id)
    if not ups:
        return None
    m = ups[0]
    when = parse_dt(m["utcDate"])
    if when - datetime.now(timezone.utc) > timedelta(days=4):
        return None
    home = m["homeTeam"]["id"] == team_id
    opp = m["awayTeam"] if home else m["homeTeam"]
    rows = {r["team"]["id"]: r for r in
            next(t for t in fd_get(f"/competitions/{COMPETITION}/standings")["standings"]
                 if t["type"] == "TOTAL")["table"]}
    rh, ch = club(m["homeTeam"]["name"])
    ra, ca = club(m["awayTeam"]["name"])

    def line(name, tid):
        r = rows.get(tid)
        if not r:
            return ""
        s = f"{name}: {r['position']}-е место, {r['points']} {plural(r['points'], ('очко', 'очка', 'очков'))}"
        f = form_emojis(tid)
        return s + (f", форма {f}" if f else "")

    state["rubric_key"]["opponent"] = m["id"]
    parts = ["<b>🔎 Следующий соперник</b>",
             f"{ch} {esc(rh)} — {esc(ra)} {ca}\n🏆 {esc(comp_ru(m['competition']['name']))}\n{times_text(when)}",
             "\n".join(x for x in (line("Ковентри", team_id), line(club(opp["name"])[0], opp["id"])) if x)]
    return "\n\n".join(p for p in parts if p)


RUBRICS = {"scorers": rubric_scorers, "form": rubric_form, "homeaway": rubric_homeaway,
           "fact": rubric_fact, "calendar": rubric_calendar, "table": rubric_table,
           "opponent": rubric_opponent}


# ---------- История клуба: один пост в день без матча ----------
def load_facts():
    try:
        with open(FACTS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception as ex:
        print("facts.json не загрузился:", ex)
        return []


def write_history(fact):
    details = "\n".join(f"- {d}" for d in fact["details"])
    return gemini(
        "Ты ведёшь русскоязычный Telegram-канал о футбольном клубе Ковентри Сити и пишешь как преданный "
        "болельщик, который отлично знает историю клуба.\n"
        "Напиши исторический пост по фактам ниже.\n"
        "Правила:\n"
        "- Используй ТОЛЬКО факты из списка. Ничего не добавляй от себя: ни дат, ни счётов, ни имён, "
        "ни цитат, ни подробностей, которых в списке нет.\n"
        "- Объём 100-150 слов, 3-4 коротких абзаца: контекст, ход событий, чем запомнилось, что это значило "
        "для клуба (если в фактах есть на что опереться). Если фактов мало, пиши короче, не растягивай.\n"
        "- Живо и просто, без канцелярита и штампов. Не злоупотребляй громкими словами вроде 'легендарный'.\n"
        "- Заголовок до 10 слов, без эмодзи.\n"
        "- Названия клубов и имена пиши по-русски, как принято в российской спортивной прессе.\n"
        "- Без markdown и без эмодзи в тексте. Абзацы разделяй пустой строкой.\n"
        'Ответь только JSON: {"headline": "...", "body": "..."}\n\n'
        f"Тема: {fact['title']}\nФакты:\n{details}", as_json=True)


def do_history(state):
    now_k = datetime.now(KYIV)
    slot = now_k.replace(hour=HISTORY_HOUR, minute=0, second=0, microsecond=0)
    key = f"{slot:%Y-%m-%d}"
    if key in state["history_done"] or not (slot <= now_k < slot + timedelta(hours=3)):
        return
    team_id = get_team_id(state)
    if has_match_today(team_id, now_k):
        state["history_done"].append(key)        # в день матча история не выходит
        return
    facts = load_facts()
    used, today = state["history_used"], now_k.date()

    def free(f, days):
        d = used.get(f["id"])
        return d is None or (today - date.fromisoformat(d)).days >= days

    todays = [f for f in facts if f.get("date") == f"{now_k:%m-%d}" and free(f, 300)]
    on_this_day = bool(todays)
    pool = todays or [f for f in facts if f["id"] not in used] or [f for f in facts if free(f, 60)]
    if not pool:
        print("История: база фактов исчерпана, нужны новые факты")
        state["history_done"].append(key)
        return
    fact = random.choice(pool)
    try:
        out = write_history(fact)
        headline, body = out["headline"].strip(), out["body"].strip()
    except Exception as ex:
        print("history error", ex)
        return
    head = f"📅 <i>В этот день, {fact['year']} год</i>\n" if on_this_day and fact.get("year") else ""
    if tg_send(f"{head}{fact['emoji']} <b>{esc(headline)}</b>\n\n{esc(body)}"):
        used[fact["id"]] = str(today)
        state["history_done"].append(key)
        print("История опубликована:", fact["id"])


def do_stats(state):
    now_k = datetime.now(KYIV)
    slot = now_k.replace(hour=STATS_HOUR, minute=0, second=0, microsecond=0)
    key = f"{slot:%Y-%m-%d}"
    if key in state["stats_done"] or not (slot <= now_k < slot + timedelta(hours=3)):
        return
    team_id = get_team_id(state)
    today = now_k.date()
    ms = season_finished(team_id)
    if not ms:
        return
    last_day = max(parse_dt(m["utcDate"]).astimezone(KYIV).date() for m in ms)
    ups = next_matches(team_id)
    next_id = ups[0]["id"] if ups else None
    next_soon = bool(ups) and parse_dt(ups[0]["utcDate"]) - datetime.now(timezone.utc) <= timedelta(days=4)

    if has_match_today(team_id, now_k):          # в день матча статистика не выходит
        state["stats_done"].append(key)
        return
    day_after = (today - last_day).days == 1

    def eligible(name):
        d = state["rubric_last"].get(name)
        age = None if d is None else (today - date.fromisoformat(d)).days
        if name in ("scorers", "form", "homeaway"):
            return d is None or last_day > date.fromisoformat(d)   # после поста был новый матч
        if name == "opponent":
            return next_soon and state["rubric_key"].get("opponent") != next_id
        return age is None or age >= 4                              # calendar, table, fact

    base = ["scorers", "form", "homeaway", "opponent", "calendar", "table", "fact"]
    order = base if day_after else ["opponent"] + [n for n in base if n != "opponent"]
    failed = posted = False
    for name in order:
        if not eligible(name):
            continue
        try:
            text = RUBRICS[name](team_id, state)
        except Exception as ex:
            print(f"rubric {name} error:", ex)
            failed = True
            continue
        if not text:
            continue
        if tg_send(text):
            state["rubric_last"][name] = str(today)
            print("Рубрика опубликована:", name)
            posted = True
            break
        failed = True
    if posted or not failed:
        state["stats_done"].append(key)


def main():
    state = load_state()
    NAMES.update(state.get("names", {}))
    for step in (do_matches, do_lineups, do_history, do_stats, do_news):
        try:
            step(state)
        except Exception as ex:
            print(f"{step.__name__} failed:", ex, file=sys.stderr)
    state["names"] = dict(list(NAMES.items())[-400:])
    state["init"] = True
    save_state(state)


if __name__ == "__main__":
    main()
