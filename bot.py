"""Бот канала про Ковентри Сити. Этап 1: красивые анонсы и результаты.
Запускается по расписанию в GitHub Actions. Состояние хранится в state.json."""
import json, os, random, re, sys, time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import feedparser
import requests

TG_TOKEN = os.environ["TELEGRAM_TOKEN"]
CHANNEL = os.environ["CHANNEL_ID"]            # например @coventry_ru
FD_KEY = os.environ["FOOTBALL_API_KEY"]       # football-data.org
GEMINI_KEY = os.environ["GEMINI_API_KEY"]
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")

TEAM_NAME = "Coventry"
COMPETITION = "PL"
FEEDS = [
    "https://feeds.bbci.co.uk/sport/football/teams/coventry-city/rss.xml",
    "https://www.coventrytelegraph.net/sport/football/coventry-city-fc/?service=rss",
]
MAX_NEWS_PER_RUN = 3
STATE_FILE = "state.json"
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


def esc(t):
    return t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def parse_dt(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


# ---------- Состояние, Telegram, API ----------
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {"news": [], "results": [], "previews": [], "team_id": None, "init": False}


def save_state(s):
    s["news"] = s["news"][-300:]
    s["results"] = s["results"][-100:]
    s["previews"] = s["previews"][-100:]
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
    r = requests.get(FD + path, headers={"X-Auth-Token": FD_KEY}, timeout=30)
    r.raise_for_status()
    return r.json()


def gemini(prompt):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    r = requests.post(url, params={"key": GEMINI_KEY},
                      json={"contents": [{"parts": [{"text": prompt}]}]}, timeout=60)
    r.raise_for_status()
    return r.json()["candidates"][0]["content"]["parts"][0]["text"].strip()


# ---------- Новости (пока без изменений) ----------
def do_news(state):
    seen = set(state["news"])
    fresh = []
    for url in FEEDS:
        try:
            feed = feedparser.parse(url)
        except Exception as e:
            print("feed error", url, e)
            continue
        for e in feed.entries:
            key = e.get("id") or e.get("link")
            if not key or key in seen:
                continue
            text = (e.get("title", "") + " " + e.get("summary", "")).lower()
            if "coventry" not in text:
                continue
            fresh.append((key, e))

    if not state["init"]:
        state["news"] += [k for k, _ in fresh]
        return

    posted = 0
    for key, e in fresh:
        if posted >= MAX_NEWS_PER_RUN:
            break
        title = e.get("title", "")
        summary = re.sub(r"<[^>]+>", "", e.get("summary", ""))
        try:
            ru = gemini(
                "Ты редактор русскоязычного Telegram-канала о футбольном клубе Ковентри Сити. "
                "Перескажи новость по-русски своими словами в 2-3 предложениях. "
                "Не выдумывай фактов, используй только то, что есть в тексте. "
                "Ответь в формате: первая строка - короткий заголовок, дальше пересказ. "
                "Без markdown и без эмодзи.\n\n"
                f"Заголовок: {title}\nТекст: {summary}"
            )
        except Exception as ex:
            print("gemini error", ex)
            continue
        head, _, body = ru.partition("\n")
        msg = f"📰 <b>{esc(head.strip())}</b>\n\n{esc(body.strip())}\n\n<a href=\"{e.link}\">Источник</a>"
        if tg_send(msg):
            state["news"].append(key)
            posted += 1
        time.sleep(3)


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
            f"{times_text(when)}\n\n{standings_text(team_id)}").strip()


def scorers_text(match_id, team_id):
    """Авторы голов. Если API не отдаёт их на бесплатном тарифе, строка пропускается."""
    try:
        goals = fd_get(f"/matches/{match_id}").get("goals") or []
    except Exception as ex:
        print("goals error", ex)
        return ""
    ours, theirs = [], []
    for g in goals:
        name = ((g.get("scorer") or {}).get("name") or "").split(" ")[-1]
        if not name:
            continue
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


def main():
    state = load_state()
    for step in (do_matches, do_news):
        try:
            step(state)
        except Exception as ex:
            print(f"{step.__name__} failed:", ex, file=sys.stderr)
    state["init"] = True
    save_state(state)


if __name__ == "__main__":
    main()
