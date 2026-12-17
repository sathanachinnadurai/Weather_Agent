#!/usr/bin/env python3
"""Daily weather and news email, built to run in GitHub Actions."""
import html, os, smtplib, ssl, sys, time
import xml.etree.ElementTree as ET
from datetime import datetime
from email.message import EmailMessage
from zoneinfo import ZoneInfo

import requests

TZ = ZoneInfo("Asia/Kolkata")
LATITUDE = float(os.getenv("LATITUDE") or 13.0827)
LONGITUDE = float(os.getenv("LONGITUDE") or 80.2707)
SEND_AT = os.getenv("SEND_AT", "")          # "HH:MM", empty = send now
NEWS_FEEDS = {
    "International News": "https://feeds.bbci.co.uk/news/world/rss.xml",
    "Indian News": "https://www.thehindu.com/news/national/feeder/default.rss",
}
WMO = {0: "Clear", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast", 45: "Fog",
       48: "Rime fog", 51: "Light drizzle", 53: "Drizzle", 55: "Heavy drizzle",
       61: "Light rain", 63: "Rain", 65: "Heavy rain", 80: "Light showers",
       81: "Showers", 82: "Violent showers", 95: "Thunderstorm",
       96: "Thunderstorm with hail", 99: "Thunderstorm with hail"}


def get(url, **kw):
    for attempt in range(1, 4):
        try:
            r = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0"}, **kw)
            r.raise_for_status()
            return r
        except requests.RequestException:
            if attempt == 3:
                raise
            time.sleep(3 * attempt)


def weather_rows():
    d = get("https://api.open-meteo.com/v1/forecast", params={
        "latitude": LATITUDE, "longitude": LONGITUDE, "timezone": str(TZ),
        "current": "temperature_2m,apparent_temperature,relative_humidity_2m,"
                   "weather_code,wind_speed_10m",
        "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max,"
                 "precipitation_sum,sunrise,sunset",
        "forecast_days": 1}).json()
    c = d["current"]
    day = {k: v[0] for k, v in d["daily"].items()}
    return [
        ("Sky", WMO.get(c["weather_code"], f"Code {c['weather_code']}"), None),
        ("Temperature", f"{c['temperature_2m']} °C (feels {c['apparent_temperature']} °C)", None),
        ("Today's range", f"{day['temperature_2m_min']} to {day['temperature_2m_max']} °C", None),
        ("Humidity", f"{c['relative_humidity_2m']} %", None),
        ("Wind", f"{c['wind_speed_10m']} km/h", None),
        ("Rain chance", f"{day['precipitation_probability_max']} %", None),
        ("Rain total", f"{day['precipitation_sum']} mm", None),
        ("Sunrise / sunset", f"{day['sunrise'][-5:]} / {day['sunset'][-5:]}", None),
    ]


def news_rows(url):
    try:
        items = ET.fromstring(get(url).content).findall("./channel/item")[:2]
        rows = [(str(n), i.findtext("title", "").strip(), i.findtext("link", "").strip())
                for n, i in enumerate(items, 1)]
        return rows or [("-", "No headlines available", None)]
    except (requests.RequestException, ET.ParseError) as e:
        print(f"News feed failed: {url}: {e}")
        return [("-", "News unavailable right now", None)]


def to_text(title, sections):
    lines = [title]
    for name, rows in sections.items():
        lines += ["", name.upper()]
        lines += [f"{k}: {v}" + (f"\n   {link}" if link else "") for k, v, link in rows]
    return "\n".join(lines)


def to_html(title, sections):
    e = html.escape
    cell = "padding:9px 12px;border:1px solid #d9dde1;font-size:14px;text-align:left;"
    tables = ""
    for name, rows in sections.items():
        body = ""
        for key, value, link in rows:
            text = e(value)
            if link:
                text = f'<a href="{e(link)}" style="color:#3b5773;">{text}</a>'
            body += (f'<tr><td style="{cell}width:28%;background:#f6f7f8;">{e(key)}</td>'
                     f'<td style="{cell}">{text}</td></tr>')
        tables += (f'<table width="100%" cellspacing="0" style="border-collapse:collapse;'
                   f'margin-top:20px;"><tr><th colspan="2" style="{cell}background:#e9ecef;">'
                   f'{e(name)}</th></tr>{body}</table>')
    return (f'<html><body style="font-family:Arial,sans-serif;color:#33383d;">'
            f'<div style="max-width:620px;margin:auto;">'
            f'<h2 style="font-size:18px;">{e(title)}</h2>{tables}'
            f'<p style="font-size:12px;color:#70767c;">Weather: Open-Meteo. '
            f'News: BBC and The Hindu.</p></div></body></html>')


def wait_for_send_time():
    if not SEND_AT:
        return
    hour, minute = map(int, SEND_AT.split(":"))
    now = datetime.now(TZ)
    delay = (now.replace(hour=hour, minute=minute, second=0, microsecond=0) - now).total_seconds()
    if delay > 0:
        print(f"Waiting {delay:.0f}s until {SEND_AT}")
        time.sleep(delay)
    else:
        print("Past the send time, sending now")


def main():
    missing = [k for k in ("SENDER_EMAIL", "RECEIVER_EMAIL", "GMAIL_APP_PASSWORD")
               if not os.getenv(k)]
    if missing:
        sys.exit("Missing environment variables: " + ", ".join(missing))

    wait_for_send_time()     # wait first, so the data is fresh when sent
    title = f"Daily Weather and News: {datetime.now(TZ):%d %b %Y}"
    sections = {"Weather": weather_rows()}
    sections.update({name: news_rows(url) for name, url in NEWS_FEEDS.items()})

    msg = EmailMessage()
    msg["Subject"] = title
    msg["From"] = os.environ["SENDER_EMAIL"]
    msg["To"] = os.environ["RECEIVER_EMAIL"]
    msg.set_content(to_text(title, sections))
    msg.add_alternative(to_html(title, sections), subtype="html")

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30,
                          context=ssl.create_default_context()) as smtp:
        smtp.login(os.environ["SENDER_EMAIL"],
                   os.environ["GMAIL_APP_PASSWORD"].replace(" ", ""))
        smtp.send_message(msg)
    print("Email sent")


if __name__ == "__main__":
    main()