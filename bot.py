"""Бот канала про Ковентри Сити: новости, анонсы матчей, результаты и таблица.
Запускается по расписанию в GitHub Actions. Состояние хранится в state.json."""
import json, os, re, sys, time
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


def esc(t):
    return t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# ---------- Новости ----------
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

    # Первый запуск: просто запоминаем старое, чтобы не завалить канал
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


# ---------- Матчи и таблица ----------
def get_team_id(state):
    if state["team_id"]:
        return state["team_id"]
    for t in fd_get(f"/competitions/{COMPETITION}/teams")["teams"]:
        if TEAM_NAME.lower() in t["name"].lower():
            state["team_id"] = t["id"]
            return t["id"]
    raise RuntimeError("Команда не найдена в турнире")


def standings_line(team_id):
    try:
        table = fd_get(f"/competitions/{COMPETITION}/standings")["standings"][0]["table"]
        for row in table:
            if row["team"]["id"] == team_id:
                return (f"📊 Сейчас: {row['position']}-е место, {row['points']} очк. "
                        f"({row['playedGames']} игр: {row['won']}В {row['draw']}Н {row['playedGames']-row['won']-row['draw']}П, "
                        f"разница мячей {row['goalDifference']:+d})")
    except Exception as ex:
        print("standings error", ex)
    return ""


def do_matches(state):
    team_id = get_team_id(state)
    now = datetime.now(timezone.utc)
    london = ZoneInfo("Europe/London")

    # Результаты
    finished = fd_get(f"/teams/{team_id}/matches?status=FINISHED")["matches"]
    for m in finished:
        if m["id"] in state["results"]:
            continue
        when = datetime.fromisoformat(m["utcDate"].replace("Z", "+00:00"))
        if now - when > timedelta(days=3) or not state["init"]:
            state["results"].append(m["id"])   # старые не публикуем
            continue
        h, a = m["homeTeam"]["name"], m["awayTeam"]["name"]
        sh, sa = m["score"]["fullTime"]["home"], m["score"]["fullTime"]["away"]
        is_home = m["homeTeam"]["id"] == team_id
        ours, theirs = (sh, sa) if is_home else (sa, sh)
        mark = "✅ Победа" if ours > theirs else "🤝 Ничья" if ours == theirs else "❌ Поражение"
        msg = (f"🏁 <b>Финальный свисток</b>\n\n{esc(h)} {sh}:{sa} {esc(a)}\n"
               f"{mark} • {esc(m['competition']['name'])}\n\n{standings_line(team_id)}")
        if tg_send(msg):
            state["results"].append(m["id"])

    # Анонсы (за ~24 часа до матча)
    upcoming = fd_get(f"/teams/{team_id}/matches?status=SCHEDULED,TIMED")["matches"]
    for m in upcoming:
        if m["id"] in state["previews"]:
            continue
        when = datetime.fromisoformat(m["utcDate"].replace("Z", "+00:00"))
        if not (timedelta(0) < when - now <= timedelta(hours=24)):
            continue
        t = when.astimezone(london).strftime("%d.%m в %H:%M")
        msg = (f"⚽ <b>Скоро матч</b>\n\n{esc(m['homeTeam']['name'])} — {esc(m['awayTeam']['name'])}\n"
               f"🏆 {esc(m['competition']['name'])}\n🕐 {t} (по Лондону)\n\n{standings_line(team_id)}")
        if tg_send(msg):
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
