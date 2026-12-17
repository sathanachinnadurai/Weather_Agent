#!/usr/bin/env python3
"""Weather travel agent: Open-Meteo -> Groq -> Gmail report, on a precise schedule.

Setup:  pip install requests tzdata
Run:    python app.py
"""
import getpass, html, json, logging, math, os, smtplib, ssl, time
from datetime import datetime, timedelta
from email.message import EmailMessage
from zoneinfo import ZoneInfo

import requests

# ================= EDIT THESE =================
LATITUDE = 13.082700            # your exact latitude
LONGITUDE = 80.270700           # your exact longitude
PLACE_NAME = "Home"
TIMEZONE = "Asia/Kolkata"
SCHEDULE_TIMES = ["07:00"]      # 24h HH:MM or HH:MM:SS, several allowed
SENDER_EMAIL = os.getenv("SENDER_EMAIL", "")
RECEIVER_EMAIL = os.getenv("RECEIVER_EMAIL", "")
# Secrets: use environment variables, or type them when asked. Never hard-code them.
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
GMAIL_APP_PASSWORD = os.getenv("GMAIL_APP_PASSWORD", "")
# ==============================================

GROQ_URL = "https://api.groq.com/openai/v1"
# Tried in this order; each is test-called before use.
PREFERRED_MODELS = ["openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b"]
PREPARE_LEAD = 120              # seconds before send time to fetch data
LATE_LIMIT = 600                # skip a run if the machine wakes this late
_model = None

logging.basicConfig(filename="weather_agent.log", level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s")

WMO = {0: "Clear", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast", 45: "Fog",
       48: "Rime fog", 51: "Light drizzle", 53: "Drizzle", 55: "Heavy drizzle",
       56: "Freezing drizzle", 57: "Freezing drizzle", 61: "Light rain", 63: "Rain",
       65: "Heavy rain", 66: "Freezing rain", 67: "Freezing rain", 71: "Light snow",
       73: "Snow", 75: "Heavy snow", 77: "Snow grains", 80: "Light showers",
       81: "Showers", 82: "Violent showers", 85: "Snow showers", 86: "Snow showers",
       95: "Thunderstorm", 96: "Thunderstorm with hail", 99: "Thunderstorm with hail"}


def now():
    return datetime.now(ZoneInfo(TIMEZONE))


def say(msg):
    print(f"[{now():%H:%M:%S}] {msg}")
    logging.info(msg)


def request(method, url, **kw):
    """HTTP call with three attempts."""
    for attempt in range(1, 4):
        try:
            r = requests.request(method, url, timeout=20, **kw)
            r.raise_for_status()
            return r.json()
        except requests.RequestException as e:
            status = getattr(e.response, "status_code", None)
            if attempt == 3 or status in (400, 401, 403, 404):
                raise
            time.sleep(2 * attempt)


def ask_secrets(email=True):
    global GROQ_API_KEY, GMAIL_APP_PASSWORD, SENDER_EMAIL, RECEIVER_EMAIL
    if not GROQ_API_KEY:
        GROQ_API_KEY = getpass.getpass("Groq API key (hidden): ").strip()
    if email:
        SENDER_EMAIL = SENDER_EMAIL or input("Your Gmail address: ").strip()
        RECEIVER_EMAIL = RECEIVER_EMAIL or input("Receiver email: ").strip()
        if not GMAIL_APP_PASSWORD:
            GMAIL_APP_PASSWORD = getpass.getpass("Gmail app password (hidden): ").replace(" ", "")


# ---------- Weather ----------
def fetch_weather():
    d = request("GET", "https://api.open-meteo.com/v1/forecast", params={
        "latitude": LATITUDE, "longitude": LONGITUDE, "timezone": TIMEZONE,
        "current": "temperature_2m,apparent_temperature,relative_humidity_2m,"
                   "precipitation,weather_code,wind_speed_10m,wind_gusts_10m",
        "hourly": "temperature_2m,precipitation_probability,precipitation,"
                  "weather_code,wind_gusts_10m,uv_index,visibility",
        "forecast_hours": 12,
        "daily": "sunrise,sunset", "forecast_days": 1})

    # Distance between your point and the model grid cell that answered
    p1, p2 = math.radians(LATITUDE), math.radians(d["latitude"])
    dl = math.radians(d["longitude"] - LONGITUDE)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    d["grid_km"] = 12742 * math.asin(math.sqrt(a))
    return d


def analyse(d):
    """Safety decisions come from fixed rules, not from the LLM."""
    h = d["hourly"]
    vals = lambda k: [v for v in h[k] if v is not None]
    s = {"rain_chance": max(vals("precipitation_probability"), default=0),
         "rain_mm": round(sum(vals("precipitation")), 1),
         "gust": max(vals("wind_gusts_10m"), default=0),
         "uv": max(vals("uv_index"), default=0),
         "min_vis_km": round(min(vals("visibility"), default=10000) / 1000, 1),
         "low": min(vals("temperature_2m")), "high": max(vals("temperature_2m")),
         "thunder": any(c >= 95 for c in vals("weather_code"))}

    if s["rain_chance"] >= 40 or s["rain_mm"] >= 0.5:
        s["umbrella"] = "Yes, carry one (rain)"
    elif s["uv"] >= 8:
        s["umbrella"] = "Useful for strong sun"
    else:
        s["umbrella"] = "Not needed"

    if s["thunder"] or s["rain_mm"] >= 5 or s["gust"] >= 50 or s["min_vis_km"] < 1:
        s["vehicle"] = "Car (avoid two-wheeler)"
    elif s["rain_chance"] >= 50:
        s["vehicle"] = "Car preferred; bike only with rain gear"
    else:
        s["vehicle"] = "Bike or car"
    return s


# ---------- Groq ----------
def chat(model, messages, max_tokens, json_mode=False):
    body = {"model": model, "messages": messages,
            "max_completion_tokens": max_tokens, "temperature": 0.3}
    if "gpt-oss" in model:
        body["reasoning_effort"] = "low"
    elif "qwen" in model:
        body["reasoning_effort"] = "none"
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    r = request("POST", f"{GROQ_URL}/chat/completions", json=body,
                headers={"Authorization": f"Bearer {GROQ_API_KEY}"})
    return r["choices"][0]["message"]["content"]


def check_models(show_all=False):
    """List the account's models and test-call candidates. Returns the first that works."""
    global _model
    ask_secrets(email=False)
    data = request("GET", f"{GROQ_URL}/models",
                   headers={"Authorization": f"Bearer {GROQ_API_KEY}"})["data"]
    available = {m["id"] for m in data if m.get("active", True)}
    working = None
    for model in PREFERRED_MODELS:
        if model not in available:
            say(f"  {model}: not available on this account")
            continue
        try:
            chat(model, [{"role": "user", "content": "Reply with OK"}], 200)
            say(f"  {model}: working")
            working = working or model
            if not show_all:
                break
        except Exception as e:
            say(f"  {model}: failed ({e})")
    _model = working
    return working


def llm_advice(d, s):
    fallback = {"summary": "Automated rule-based report (AI advice unavailable).",
                "go_out": "Check the table above before leaving.",
                "clothing": "Dress for the temperature range shown.",
                "travel_tip": "Allow extra time if roads are wet.",
                "health_tip": "Stay hydrated."}
    try:
        model = _model or check_models()
        if not model:
            return fallback, "none"
        payload = {"current": d["current"], "next_12_hours": s}
        text = chat(model, [
            {"role": "system", "content":
                "You are a travel weather assistant. Use only the data given. Do not "
                "contradict the umbrella or vehicle decisions. No emojis. Reply as JSON "
                "with string keys summary, go_out, clothing, travel_tip, health_tip, "
                "each under 30 words."},
            {"role": "user", "content": json.dumps(payload)}], 1500, json_mode=True)
        out = json.loads(text)
        return {k: str(out.get(k) or v) for k, v in fallback.items()}, model
    except Exception as e:
        say(f"LLM step failed, using fallback: {e}")
        return fallback, "none"


# ---------- Report ----------
def build_report():
    say("Fetching weather from Open-Meteo")
    d = fetch_weather()
    s = analyse(d)
    say("Asking Groq for travel advice")
    ai, model = llm_advice(d, s)
    c, day = d["current"], d["daily"]
    sections = {
        "Travel decision": [
            ("Umbrella", s["umbrella"]), ("Vehicle", s["vehicle"]),
            ("Going out", ai["go_out"]), ("Clothing", ai["clothing"]),
            ("Travel tip", ai["travel_tip"]), ("Health tip", ai["health_tip"])],
        "Current conditions": [
            ("Sky", WMO.get(c["weather_code"], "Unknown")),
            ("Temperature", f"{c['temperature_2m']} °C (feels {c['apparent_temperature']} °C)"),
            ("Humidity", f"{c['relative_humidity_2m']} %"),
            ("Wind / gusts", f"{c['wind_speed_10m']} / {c['wind_gusts_10m']} km/h"),
            ("Precipitation", f"{c['precipitation']} mm")],
        "Next 12 hours": [
            ("Temperature range", f"{s['low']} to {s['high']} °C"),
            ("Rain chance (peak)", f"{s['rain_chance']} %"),
            ("Rain total", f"{s['rain_mm']} mm"),
            ("Thunderstorm", "Expected" if s["thunder"] else "Not forecast"),
            ("Peak gust", f"{s['gust']} km/h"),
            ("Lowest visibility", f"{s['min_vis_km']} km"),
            ("Peak UV index", s["uv"]),
            ("Sunrise / sunset", f"{day['sunrise'][0][-5:]} / {day['sunset'][0][-5:]}")],
    }
    title = f"Weather and Travel Report: {PLACE_NAME}, {now():%d %b %Y}"
    note = (f"Coordinates {LATITUDE:.6f}, {LONGITUDE:.6f}; forecast grid point "
            f"{d['grid_km']:.1f} km away. Data as of {c['time'].replace('T', ' ')} "
            f"({TIMEZONE}). Source: Open-Meteo. Advice model: {model}.")
    return title, ai["summary"], sections, note


def to_text(report):
    title, summary, sections, note = report
    lines = [title, "=" * len(title), summary]
    for name, rows in sections.items():
        lines += ["", name.upper(), "-" * 60]
        lines += [f"{k:<20} {v}" for k, v in rows]
    return "\n".join(lines + ["", note])


def to_html(report):
    title, summary, sections, note = report
    e = lambda x: html.escape(str(x))
    cell = "padding:9px 12px;border:1px solid #d9dde1;font-size:14px;text-align:left;"
    tables = ""
    for name, rows in sections.items():
        body = "".join(
            f'<tr><td style="{cell}width:35%;background:#f6f7f8;">{e(k)}</td>'
            f'<td style="{cell}">{e(v)}</td></tr>' for k, v in rows)
        tables += (f'<table width="100%" cellspacing="0" style="border-collapse:collapse;'
                   f'margin-top:20px;"><tr><th colspan="2" style="{cell}background:#e9ecef;">'
                   f'{e(name)}</th></tr>{body}</table>')
    return (f'<html><body style="margin:0;padding:20px;font-family:Arial,sans-serif;'
            f'color:#33383d;background:#ffffff;"><div style="max-width:620px;margin:auto;">'
            f'<h2 style="font-size:18px;font-weight:600;">{e(title)}</h2>'
            f'<p style="font-size:14px;line-height:1.5;">{e(summary)}</p>{tables}'
            f'<p style="font-size:12px;color:#70767c;line-height:1.5;">{e(note)}</p>'
            f'</div></body></html>')


# ---------- Email ----------
def make_email(report):
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = report[0], SENDER_EMAIL, RECEIVER_EMAIL
    msg.set_content(to_text(report))
    msg.add_alternative(to_html(report), subtype="html")
    return msg


def wait_until(target):
    """Coarse sleeps with a countdown, then fine sleeps for the final second."""
    while (left := (target - now()).total_seconds()) > 0:
        if left > 1:
            h, rem = divmod(int(left), 3600)
            print(f"\r  Waiting {h:02d}:{rem // 60:02d}:{rem % 60:02d}  ", end="", flush=True)
        time.sleep(min(left - 0.5, 1) if left > 1 else min(left, 0.01))
    print("\r" + " " * 30 + "\r", end="")


def send_email(msg, at=None):
    """Log in early, then send at the exact second."""
    if at:
        wait_until(at - timedelta(seconds=15))
    for attempt in range(1, 4):
        try:
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30,
                                  context=ssl.create_default_context()) as smtp:
                smtp.login(SENDER_EMAIL, GMAIL_APP_PASSWORD)
                if at:
                    wait_until(at)
                smtp.send_message(msg)
            say(f"Email sent to {msg['To']}")
            return
        except smtplib.SMTPAuthenticationError:
            raise RuntimeError("Gmail rejected the login. Use a 16-character app password.")
        except (smtplib.SMTPException, OSError) as e:
            if attempt == 3:
                raise
            say(f"Send attempt {attempt} failed: {e}")
            time.sleep(5)


# ---------- Schedule ----------
def parse_time(text):
    fmt = "%H:%M:%S" if text.count(":") == 2 else "%H:%M"
    return datetime.strptime(text.strip(), fmt).time()


def next_run():
    current = now()
    runs = []
    for t in SCHEDULE_TIMES:
        run = datetime.combine(current.date(), parse_time(t), current.tzinfo)
        runs.append(run if run > current else run + timedelta(days=1))
    return min(runs)


def run_scheduler():
    ask_secrets()
    if not check_models():
        say("No Groq model works right now; reports will use rule-based advice.")
    say("Scheduler running. Keep this window open. Ctrl+C returns to the menu.")
    while True:
        target = next_run()
        say(f"Next email: {target:%d %b %Y %H:%M:%S}")
        wait_until(target - timedelta(seconds=PREPARE_LEAD))
        try:
            msg = make_email(build_report())
            if (now() - target).total_seconds() > LATE_LIMIT:
                say("Run missed (computer was probably asleep). Skipping.")
            else:
                send_email(msg, at=target)
        except Exception as e:
            say(f"Run failed: {e}")
        wait_until(target + timedelta(seconds=1))


def set_schedule():
    global SCHEDULE_TIMES
    raw = input("Times, comma separated (e.g. 07:00,17:30): ")
    times = [t.strip() for t in raw.split(",") if t.strip()]
    for t in times:
        parse_time(t)            # raises on a bad value
    if times:
        SCHEDULE_TIMES = times
        print("Schedule updated for this session.")


def main():
    menu = """
==================== WEATHER TRAVEL AGENT ====================
 Location : {place} ({lat}, {lon})
 Schedule : {times} ({tz})
--------------------------------------------------------------
 1  Preview report        4  Change schedule
 2  Send report now       5  Start scheduler
 3  Check Groq models     0  Exit
--------------------------------------------------------------"""
    while True:
        print(menu.format(place=PLACE_NAME, lat=LATITUDE, lon=LONGITUDE,
                          times=", ".join(SCHEDULE_TIMES), tz=TIMEZONE))
        try:
            choice = input("Select: ").strip()
            if choice == "1":
                ask_secrets(email=False)
                print("\n" + to_text(build_report()))
            elif choice == "2":
                ask_secrets()
                report = build_report()
                print("\n" + to_text(report))
                if input("\nSend this email? (y/n): ").lower() == "y":
                    send_email(make_email(report))
            elif choice == "3":
                print(f"Selected: {check_models(show_all=True) or 'none working'}")
            elif choice == "4":
                set_schedule()
            elif choice == "5":
                run_scheduler()
            elif choice == "0":
                break
            else:
                print("Choose a number from the menu.")
        except KeyboardInterrupt:
            print("\nBack to menu.")
        except EOFError:
            break
        except Exception as e:
            say(f"Error: {e}")


if __name__ == "__main__":
    main()