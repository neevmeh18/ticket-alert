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
STATE_FILE = Path(__file__).with_name("state.json")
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

    sales = []
    for m in re.finditer(r'"start_utc_timestamp":(\d{12,})', s):
        seg = s[m.start() : m.start() + 1500]
        title = re.search(r'"title":"([^"]*)"', seg)
        status = re.search(r'"status":"([^"]*)"', seg)
        start = dt.datetime.fromtimestamp(int(m.group(1)) / 1000, IST).strftime("%a %d %b %I:%M %p IST")
        sales.append(f"{title.group(1) if title else '?'} | {status.group(1) if status else '?'} | {start}")

    return {
        "event_state": all_of(r'"event_state":"([^"]*)"'),
        "button": all_of(r'"ctaLabel":"([^"]*)"'),
        "button_disabled": all_of(r'"isDisabled":(true|false)'),
        "available_shows": all_of(r'"available_shows":(\d+)'),
        "notify_me": all_of(r'"isNotifyMeEnabled":(true|false)'),
        "sales": sorted(set(sales)),
    }


def looks_bookable(status: dict) -> bool:
    return (
        status["event_state"] != ["sold_out"]
        or "Sold Out" not in status["button"]
        or any(n != "0" for n in status["available_shows"])
    )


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
    state = load_state()
    first_run = not state
    state.setdefault("failures", {})
    now = dt.datetime.now(IST)

    def failed(source: str, err: Exception) -> None:
        n = state["failures"].get(source, 0) + 1
        state["failures"][source] = n
        print(f"{source} failed ({n}): {err}", file=sys.stderr)
        if n == FAILURES_BEFORE_ALERT:
            notify(f"Ticket checker can't read {source}", f"{n} checks in a row failed: {err}. Check manually.", urgent=False)

    # 1. Event page
    try:
        if "event" not in CHECKS:
            raise LookupError("skipped")
        status = event_status(fetch(EVENT_URL))
        state["failures"]["District page"] = 0
        old = state.get("event")
        if old is not None and status != old:
            changes = "\n".join(f"{k}: {old.get(k)} -> {v}" for k, v in status.items() if old.get(k) != v)
            head = "TICKETS MAY BE LIVE - Bengaluru ODI" if looks_bookable(status) else "District page changed - Bengaluru ODI"
            notify(head, f"Open District NOW.\n\n{changes}")
        elif old is None and looks_bookable(status):
            notify("TICKETS MAY BE LIVE - Bengaluru ODI", f"Open District NOW.\n\n{status}")
        state["event"] = status
        print("event:", json.dumps(status))
    except LookupError:
        pass
    except Exception as e:
        failed("District page", e)

    # 2. Sitemap: new India vs Sri Lanka Bengaluru pages
    try:
        pages = matching_pages(fetch(SITEMAP_URL))
        state["failures"]["District sitemap"] = 0
        new = sorted(set(pages) - set(state.get("pages", pages if first_run else [])))
        for url in new:
            notify("New District page: India vs Sri Lanka Bengaluru", url, click=url)
        state["pages"] = pages
        print("pages:", pages)
    except Exception as e:
        failed("District sitemap", e)

    # 3. News
    try:
        items = news_items(fetch(NEWS_URL))
        state["failures"]["Google News"] = 0
        seen = set(state.get("news", [i["link"] for i in items] if first_run else []))
        for it in items:
            if it["link"] not in seen:
                notify(f"News: {it['title'][:120]}", f"{it['title']}\n{it['date']}", click=it["link"], urgent=True)
        state["news"] = sorted(seen | {i["link"] for i in items})[-300:]
        print("news items:", len(items))
    except Exception as e:
        failed("Google News", e)

    # Daily "still running" message on the first check after 6 AM IST.
    today = now.strftime("%Y-%m-%d")
    if state.get("heartbeat") != today and now.hour >= 6:
        ev = state.get("event", {})
        notify(
            "Ticket checker is running",
            f"Watching District + news today. Current: {ev.get('event_state')} / {ev.get('button')}",
            urgent=False,
        )
        state["heartbeat"] = today

    STATE_FILE.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
