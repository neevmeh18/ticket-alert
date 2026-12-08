"""Watch District for India vs Sri Lanka (Bengaluru) tickets and alert by push + email.

Sources:
  1. The District event page: its sale status (sold out / live / upcoming phase).
  2. District's events sitemap: a new India vs Sri Lanka Bengaluru page appearing.
  3. Google News: new headlines about tickets for the Bengaluru match.

Alerts go to an ntfy topic (phone push) and, when BREVO_API_KEY is set, by email.
State lives in state.json so we only alert on changes.

Env: NTFY_TOPIC (required), BREVO_API_KEY, ALERT_EMAILS (comma-separated),
     SENDER_EMAIL, DRY_RUN=1 (print instead of sending).
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

EVENT_URL = (
    "https://www.district.in/events/"
    "muthoot-fincorp-series-2nd-odi--india-vs-sri-lanka--bengaluru-buy-tickets"
)
SITEMAP_URL = "https://cdn.district.in/sitemap/event-detail-pages.xml"
NEWS_QUERY = '"Sri Lanka" tickets when:2d'
NEWS_URL = "https://news.google.com/rss/search?" + urllib.parse.urlencode(
    {"q": NEWS_QUERY, "hl": "en-IN", "gl": "IN", "ceid": "IN:en"}
)
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130 Safari/537.36"
)
STATE_FILE = Path(os.environ.get("STATE_FILE") or Path(__file__).with_name("state.json"))
# Hours (IST) to check in, e.g. "6-20". GitHub's schedule already limits its runs.
ACTIVE_HOURS = os.environ.get("ACTIVE_HOURS")
HEARTBEAT = os.environ.get("HEARTBEAT", "1") == "1"
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
FAILURES_BEFORE_ALERT = 3
DRY_RUN = os.environ.get("DRY_RUN") == "1"
# Which checks to run: District blocks cloud servers, so GitHub runs only sitemap,news.
CHECKS = set(os.environ.get("CHECKS", "event,sitemap,news").split(","))


def fetch(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "en-IN"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read().decode("utf-8", errors="replace")


# ---------- District event page ----------

def event_status(html: str) -> dict:
    """Pull the fields that change when tickets come back."""
    s = html.replace('\\"', '"')
    if "india-vs-sri-lanka" not in s or "event_state" not in s:
        raise ValueError("page did not look like the event page (blocked or changed)")

    def all_of(pattern: str) -> list[str]:
        return sorted(set(re.findall(pattern, s)))

    # Every sale phase on the page (member sale, general sale, a later phase...).
    sales = []
    for m in re.finditer(r'\{"start_utc_timestamp":(\d+),"end_utc_timestamp":(\d+),"sale_type"', s):
        seg = s[m.start() : m.start() + 2500]

        def field(name: str) -> str:
            f = re.search(rf'"{name}":"?([^",}}]*)', seg)
            return f.group(1) if f else "?"

        def when(ms: str) -> str:
            if ms == "0":
                return "TBA"
            return dt.datetime.fromtimestamp(int(ms) / 1000, IST).strftime("%a %d %b %I:%M %p IST")

        sales.append(
            f"{field('title')} ({field('sale_type')}): {field('status')}"
            f", starts {when(m.group(1))}, ends {when(m.group(2))}"
        )

    return {
        "event_state": all_of(r'"event_state":"([^"]*)"'),
        "button": all_of(r'"ctaLabel":"([^"]*)"'),
        "button_disabled": all_of(r'"isDisabled":(true|false)'),
        "available_shows": all_of(r'"available_shows":(\d+)'),
        "notify_me": all_of(r'"isNotifyMeEnabled":(true|false)'),
        "presale": all_of(r'"isPreSale":(true|false)'),
        "price": all_of(r'"price_display_string":"([^"]*)"'),
        "sales": sorted(set(sales)),
    }


def looks_bookable(status: dict) -> bool:
    not_open_states = {"sold_out", "coming_soon"}
    not_open_buttons = {"Sold Out", "Notify me", "Coming soon"}
    return (
        any(n != "0" for n in status["available_shows"])
        or not set(status["event_state"]) <= not_open_states
        or not set(status["button"]) <= not_open_buttons
    )


def summary(status: dict) -> str:
    lines = [
        f"State: {', '.join(status['event_state'])}",
        f"Button: {', '.join(status['button'])}",
        f"Price: {', '.join(status['price'])}",
        f"Presale: {', '.join(status['presale'])}  Notify-me: {', '.join(status['notify_me'])}",
        "Sale phases:",
    ]
    lines += [f"- {x}" for x in status["sales"]] or ["- none listed"]
    return "\n".join(lines)


# ---------- District sitemap ----------

def matching_pages(xml: str) -> list[str]:
    urls = re.findall(r"<loc>([^<]+)</loc>", xml)
    return sorted(u for u in urls if "sri-lanka" in u and ("bengaluru" in u or "bangalore" in u))


# ---------- Google News ----------

def news_items(xml: str) -> list[dict]:
    root = ET.fromstring(xml)
    items = []
    for it in root.iter("item"):
        title = it.findtext("title") or ""
        # Only headlines about tickets for the Bengaluru match (other venues are noise).
        if re.search(r"ticket", title, re.I) and re.search(
            r"bengaluru|bangalore|chinnaswamy|ksca|2nd odi|district", title, re.I
        ):
            items.append({"title": title, "link": it.findtext("link") or "", "date": it.findtext("pubDate") or ""})
    return items


# ---------- Notifications ----------

def notify(title: str, body: str, click: str = EVENT_URL, urgent: bool = True) -> None:
    print(f"ALERT: {title}\n{body}\n")
    if DRY_RUN:
        return
    topic = os.environ["NTFY_TOPIC"]
    req = urllib.request.Request(
        f"https://ntfy.sh/{topic}",
        data=body.encode(),
        headers={
            "Title": title.encode("ascii", "ignore").decode(),
            "Priority": "5" if urgent else "3",
            "Tags": "rotating_light" if urgent else "information_source",
            "Click": click,
        },
    )
    try:
        urllib.request.urlopen(req, timeout=30).read()
    except Exception as e:  # keep going: email may still work
        print(f"ntfy failed: {e}", file=sys.stderr)

    key = os.environ.get("BREVO_API_KEY")
    emails = [e.strip() for e in os.environ.get("ALERT_EMAILS", "").split(",") if e.strip()]
    sender = os.environ.get("SENDER_EMAIL") or (emails[0] if emails else "")
    if key and emails:
        payload = {
            "sender": {"name": "Ticket Alert", "email": sender},
            "to": [{"email": e} for e in emails],
            "subject": title,
            "textContent": f"{body}\n\nOpen: {click}",
        }
        req = urllib.request.Request(
            "https://api.brevo.com/v3/smtp/email",
            data=json.dumps(payload).encode(),
            headers={"api-key": key, "Content-Type": "application/json", "Accept": "application/json"},
        )
        try:
            urllib.request.urlopen(req, timeout=30).read()
        except Exception as e:
            print(f"email failed: {e}", file=sys.stderr)


# ---------- Main ----------

def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {}


def main() -> None:
    now = dt.datetime.now(IST)
    if ACTIVE_HOURS:
        lo, hi = (int(x) for x in ACTIVE_HOURS.split("-"))
        if not lo <= now.hour < hi:
            print(f"outside {ACTIVE_HOURS} IST, skipping")
            return

    state = load_state()
    first_run = not state
    state.setdefault("failures", {})

    def run(source: str, check) -> None:
        try:
            check()
            state["failures"][source] = 0
        except Exception as e:
            n = state["failures"].get(source, 0) + 1
            state["failures"][source] = n
            print(f"{source} failed ({n}): {e}", file=sys.stderr)
            if n == FAILURES_BEFORE_ALERT:
                notify(f"Ticket checker can't read {source}", f"{n} checks in a row failed: {e}. Check manually.", urgent=False)

    def check_event() -> None:
        status = event_status(fetch(EVENT_URL))
        old = state.get("event")
        if old is not None and status != old:
            new_phases = sorted(set(status["sales"]) - set(old.get("sales", [])))
            if looks_bookable(status):
                head = "TICKETS MAY BE LIVE - Bengaluru ODI"
            elif new_phases:
                head = "NEW SALE PHASE on District - Bengaluru ODI"
            else:
                head = "District page changed - Bengaluru ODI"
            changed = ", ".join(k for k in status if old.get(k) != status[k])
            notify(head, f"Open District NOW.\nChanged: {changed}\n\n{summary(status)}")
        elif old is None and looks_bookable(status):
            notify("TICKETS MAY BE LIVE - Bengaluru ODI", f"Open District NOW.\n\n{summary(status)}")
        state["event"] = status
        print(summary(status))

    def check_sitemap() -> None:
        pages = matching_pages(fetch(SITEMAP_URL))
        new = sorted(set(pages) - set(state.get("pages", pages if first_run else [])))
        for url in new:
            notify("New District page: India vs Sri Lanka Bengaluru", url, click=url)
        state["pages"] = pages
        print("pages:", pages)

    def check_news() -> None:
        items = news_items(fetch(NEWS_URL))
        seen = set(state.get("news", [i["link"] for i in items] if first_run else []))
        for it in items:
            if it["link"] not in seen:
                notify(f"News: {it['title'][:120]}", f"{it['title']}\n{it['date']}", click=it["link"])
        state["news"] = sorted(seen | {i["link"] for i in items})[-300:]
        print("news items:", len(items))

    if "event" in CHECKS:
        run("District page", check_event)
    if "sitemap" in CHECKS:
        run("District sitemap", check_sitemap)
    if "news" in CHECKS:
        run("Google News", check_news)

    # Daily "still running" message on the first check after 6 AM IST.
    today = now.strftime("%Y-%m-%d")
    if HEARTBEAT and state.get("heartbeat") != today and now.hour >= 6:
        notify("Ticket checker is running", "Watching District + news today.", urgent=False)
        state["heartbeat"] = today

    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
