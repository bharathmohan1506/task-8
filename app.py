#!/usr/bin/env python3
"""
Weather Agent (console app)

1. Fetches live weather for your exact coordinates from Open-Meteo (no API key).
2. Sends the data to an LLM on Groq (tries several models and uses the first that works).
3. Builds a clean, table-based HTML email (plus a plain-text fallback).
4. Sends it to the receiver through Gmail SMTP.
5. Runs at the times you schedule (Asia/Kolkata), triggered to the second.

Standard library only. No pip install needed. Python 3.9+.
"""

import html
import json
import os
import smtplib
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from email.message import EmailMessage
from zoneinfo import ZoneInfo

# =====================================================================
# CONFIG  (edit these, or set the matching environment variables)
# =====================================================================
LATITUDE = 11.0168          # <-- your exact coordinates (example: Coimbatore)
LONGITUDE = 76.9558
PLACE_NAME = "My current location"
TIMEZONE = "Asia/Kolkata"
TZ = ZoneInfo(TIMEZONE)

# Groq LLM (the "qroq" API in your message). Models are tried in this order.
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "PASTE_YOUR_GROQ_API_KEY")
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODELS = [
    "llama-3.3-70b-versatile",
    "llama-3.1-8b-instant",
    "gemma2-9b-it",
]

# Gmail SMTP (use a Gmail App Password, not your normal password)
SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 465
SMTP_USER = os.getenv("GMAIL_ADDRESS", "your.name@gmail.com")
SMTP_PASSWORD = os.getenv("GMAIL_APP_PASSWORD", "PASTE_16_CHAR_APP_PASSWORD")
DEFAULT_RECEIVER = os.getenv("RECEIVER_EMAIL", "receiver@example.com")

SETTINGS_FILE = "weather_agent_settings.json"
HTTP_UA = "weather-agent/1.0 (python-urllib)"

WMO_CODES = {
    0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Depositing rime fog",
    51: "Light drizzle", 53: "Moderate drizzle", 55: "Dense drizzle",
    56: "Light freezing drizzle", 57: "Dense freezing drizzle",
    61: "Slight rain", 63: "Moderate rain", 65: "Heavy rain",
    66: "Light freezing rain", 67: "Heavy freezing rain",
    71: "Slight snow", 73: "Moderate snow", 75: "Heavy snow", 77: "Snow grains",
    80: "Slight rain showers", 81: "Moderate rain showers", 82: "Violent rain showers",
    85: "Slight snow showers", 86: "Heavy snow showers",
    95: "Thunderstorm", 96: "Thunderstorm with hail", 99: "Severe thunderstorm with hail",
}


def wmo(code):
    return WMO_CODES.get(code, f"Weather code {code}")


# =====================================================================
# HTTP helpers
# =====================================================================
def http_get_json(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": HTTP_UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def http_post_json(url, payload, headers, timeout=60):
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", HTTP_UA)
    for k, v in headers.items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")
        raise RuntimeError(f"HTTP {e.code}: {detail[:300]}") from e


# =====================================================================
# 1. Weather (Open-Meteo)
# =====================================================================
def fetch_weather():
    params = {
        "latitude": LATITUDE,
        "longitude": LONGITUDE,
        "timezone": TIMEZONE,
        "forecast_days": 2,
        "current": "temperature_2m,apparent_temperature,relative_humidity_2m,"
                   "precipitation,weather_code,wind_speed_10m",
        "hourly": "temperature_2m,precipitation_probability,precipitation,weather_code",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,"
                 "precipitation_probability_max,precipitation_sum,sunrise,sunset,uv_index_max",
    }
    url = "https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(params)
    data = http_get_json(url)

    cur = data["current"]
    hourly = data["hourly"]
    daily = data["daily"]

    # Find the current hour in the hourly list (Open-Meteo returns local times)
    now_key = datetime.now(TZ).strftime("%Y-%m-%dT%H:00")
    times = hourly["time"]
    start = times.index(now_key) if now_key in times else 0

    next_hours = []
    for i in range(start, min(start + 12, len(times))):
        next_hours.append({
            "time": times[i][11:16],
            "temp": hourly["temperature_2m"][i],
            "pop": hourly["precipitation_probability"][i],
            "precip": hourly["precipitation"][i],
            "desc": wmo(hourly["weather_code"][i]),
        })

    today = {
        "max": daily["temperature_2m_max"][0],
        "min": daily["temperature_2m_min"][0],
        "pop": daily["precipitation_probability_max"][0],
        "precip_sum": daily["precipitation_sum"][0],
        "sunrise": daily["sunrise"][0][11:16],
        "sunset": daily["sunset"][0][11:16],
        "uv": daily["uv_index_max"][0],
    }

    return {
        "current": {
            "temp": cur["temperature_2m"],
            "feels": cur["apparent_temperature"],
            "humidity": cur["relative_humidity_2m"],
            "precip": cur["precipitation"],
            "wind": cur["wind_speed_10m"],
            "desc": wmo(cur["weather_code"]),
        },
        "today": today,
        "next_hours": next_hours,
        "units_note": "Temperatures in Celsius, wind in km/h, precipitation in mm.",
    }


# =====================================================================
# 2. LLM advice (Groq) with model checking
# =====================================================================
def ask_llm(weather):
    prompt = (
        "Here is the current weather and the next 12 hours for a traveller.\n"
        f"Data:\n{json.dumps(weather, ensure_ascii=False, indent=2)}\n\n"
        "Give practical travel advice. Reply ONLY with valid JSON in this shape:\n"
        '{"summary": "one short sentence", "rows": [{"topic": "...", "recommendation": "..."}]}\n'
        "Use exactly these topics, in this order: Umbrella, Vehicle (car or bike), "
        "What to wear, Health and comfort, Best time to travel.\n"
        "Rules: plain professional English, short and concise, no emojis, no markdown, "
        "no bullet symbols. Each recommendation is one or two sentences."
    )
    messages = [
        {"role": "system", "content": "You are a concise, practical travel weather assistant. "
                                      "You always answer with valid JSON only."},
        {"role": "user", "content": prompt},
    ]

    last_error = None
    for model in GROQ_MODELS:
        print(f"  Trying LLM model: {model}")
        try:
            payload = {
                "model": model,
                "messages": messages,
                "temperature": 0.3,
                "response_format": {"type": "json_object"},
            }
            resp = http_post_json(
                GROQ_URL, payload,
                headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
            )
            content = resp["choices"][0]["message"]["content"]
            advice = json.loads(content)
            if not isinstance(advice.get("rows"), list) or not advice["rows"]:
                raise ValueError("LLM returned no rows")
            print(f"  Model OK: {model}")
            return model, advice
        except Exception as e:
            last_error = e
            print(f"  Model failed ({model}): {e}")
    raise RuntimeError(f"No working LLM model. Last error: {last_error}")


# =====================================================================
# 3. Email template (table based, no emojis, soft colours)
# =====================================================================
def esc(x):
    return html.escape(str(x))


def html_table(headers, rows):
    th = "".join(
        f"<th align='left' style='padding:9px 10px;border:1px solid #d5dbe3;"
        f"background:#eef2f6;color:#333333;font-size:13px;'>{esc(h)}</th>"
        for h in headers
    )
    body = ""
    for r in rows:
        cells = "".join(
            f"<td style='padding:9px 10px;border:1px solid #d5dbe3;color:#333333;"
            f"font-size:14px;line-height:1.5;vertical-align:top;'>{esc(c)}</td>"
            for c in r
        )
        body += f"<tr>{cells}</tr>"
    return (
        "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' "
        "style='border-collapse:collapse;margin:0 0 22px 0;'>"
        f"<thead><tr>{th}</tr></thead><tbody>{body}</tbody></table>"
    )


def build_email(weather, advice, model_used, now):
    cur = weather["current"]
    today = weather["today"]

    now_rows = [
        ("Condition", cur["desc"]),
        ("Temperature", f"{cur['temp']} C"),
        ("Feels like", f"{cur['feels']} C"),
        ("Humidity", f"{cur['humidity']} %"),
        ("Wind", f"{cur['wind']} km/h"),
        ("Rain right now", f"{cur['precip']} mm"),
    ]
    today_rows = [
        ("High / Low", f"{today['max']} C / {today['min']} C"),
        ("Chance of rain", f"{today['pop']} %"),
        ("Expected rainfall", f"{today['precip_sum']} mm"),
        ("Sunrise / Sunset", f"{today['sunrise']} / {today['sunset']}"),
        ("Max UV index", today["uv"]),
    ]
    hourly_rows = [
        (h["time"], f"{h['temp']} C", f"{h['pop']} %", f"{h['precip']} mm", h["desc"])
        for h in weather["next_hours"]
    ]
    advice_rows = [(r.get("topic", ""), r.get("recommendation", "")) for r in advice["rows"]]

    stamp = now.strftime("%d %b %Y, %H:%M %Z")
    summary = esc(advice.get("summary", ""))

    body_html = f"""<!doctype html>
<html><body style='margin:0;padding:0;background:#f5f6f8;font-family:Arial,Helvetica,sans-serif;'>
<table role='presentation' width='100%' cellpadding='0' cellspacing='0' style='background:#f5f6f8;'>
<tr><td align='center' style='padding:24px 12px;'>
<table role='presentation' width='640' cellpadding='0' cellspacing='0'
       style='width:640px;max-width:100%;background:#ffffff;border:1px solid #d5dbe3;'>
<tr><td style='padding:22px 24px;border-bottom:1px solid #d5dbe3;'>
  <div style='font-size:20px;color:#333333;font-weight:bold;'>Weather Travel Report</div>
  <div style='font-size:13px;color:#6b7480;margin-top:4px;'>{esc(PLACE_NAME)} &middot; {esc(stamp)}</div>
</td></tr>
<tr><td style='padding:22px 24px;'>
  <div style='font-size:15px;color:#333333;margin-bottom:18px;'>{summary}</div>

  <div style='font-size:15px;color:#333333;font-weight:bold;margin:0 0 8px 0;'>Current conditions</div>
  {html_table(["Item", "Value"], now_rows)}

  <div style='font-size:15px;color:#333333;font-weight:bold;margin:0 0 8px 0;'>Today</div>
  {html_table(["Item", "Value"], today_rows)}

  <div style='font-size:15px;color:#333333;font-weight:bold;margin:0 0 8px 0;'>Next 12 hours</div>
  {html_table(["Time", "Temp", "Rain chance", "Rain", "Condition"], hourly_rows)}

  <div style='font-size:15px;color:#333333;font-weight:bold;margin:0 0 8px 0;'>Travel advice</div>
  {html_table(["Topic", "Recommendation"], advice_rows)}
</td></tr>
<tr><td style='padding:14px 24px;border-top:1px solid #d5dbe3;font-size:12px;color:#6b7480;'>
  Weather data: Open-Meteo. Advice generated by {esc(model_used)} (Groq).
</td></tr>
</table>
</td></tr></table>
</body></html>"""

    # Plain-text fallback for mail clients that do not show HTML
    lines = [f"Weather Travel Report - {PLACE_NAME} - {stamp}", "", advice.get("summary", ""), ""]
    lines.append("CURRENT CONDITIONS")
    lines += [f"  {k}: {v}" for k, v in now_rows]
    lines += ["", "TODAY"]
    lines += [f"  {k}: {v}" for k, v in today_rows]
    lines += ["", "NEXT 12 HOURS"]
    lines += [f"  {t} | {tp} | rain {p} | {pr} | {d}" for t, tp, p, pr, d in hourly_rows]
    lines += ["", "TRAVEL ADVICE"]
    lines += [f"  {t}: {r}" for t, r in advice_rows]
    text_body = "\n".join(lines)

    return body_html, text_body


# =====================================================================
# 4. Send email (Gmail SMTP)
# =====================================================================
def send_email(receiver, subject, html_body, text_body):
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = SMTP_USER
    msg["To"] = receiver
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")

    context = ssl.create_default_context()
    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=context, timeout=30) as server:
        server.login(SMTP_USER, SMTP_PASSWORD)
        server.send_message(msg)


# =====================================================================
# One full job: fetch -> LLM -> email
# =====================================================================
def check_config():
    problems = []
    if "PASTE" in GROQ_API_KEY:
        problems.append("Groq API key (GROQ_API_KEY)")
    if "PASTE" in SMTP_PASSWORD:
        problems.append("Gmail App Password (GMAIL_APP_PASSWORD)")
    if "your.name" in SMTP_USER:
        problems.append("Gmail address (GMAIL_ADDRESS)")
    return problems


def run_job(settings):
    now = datetime.now(TZ)
    print(f"\n[{now:%Y-%m-%d %H:%M:%S %Z}] Starting weather job...")

    missing = check_config()
    if missing:
        print("  Cannot run. Please set: " + ", ".join(missing))
        return False

    try:
        print("  Fetching weather from Open-Meteo...")
        weather = fetch_weather()

        print("  Asking the LLM for travel advice...")
        model_used, advice = ask_llm(weather)

        print("  Building email...")
        html_body, text_body = build_email(weather, advice, model_used, now)

        receiver = settings["receiver"]
        subject = f"Weather report for {PLACE_NAME} - {now:%d %b %Y %H:%M}"
        print(f"  Sending email to {receiver}...")
        send_email(receiver, subject, html_body, text_body)
        print("  Done. Email sent.")
        return True
    except Exception as e:
        print(f"  Job failed: {e}")
        return False


# =====================================================================
# 5. Scheduler (precise trigger)
# =====================================================================
def next_run(times, now):
    candidates = []
    for t in times:
        hour, minute = map(int, t.split(":"))
        candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate <= now:
            candidate += timedelta(days=1)
        candidates.append(candidate)
    return min(candidates) if candidates else None


def run_scheduler(settings):
    times = settings["times"]
    if not times:
        print("No run times set yet. Add one first (option 1).")
        return

    print("\nScheduler running. Press Ctrl+C to return to the menu.")
    print("Daily run times: " + ", ".join(times) + f" ({TIMEZONE})")

    while True:
        target = next_run(times, datetime.now(TZ))
        print(f"Next run: {target:%a %d %b %Y, %H:%M:%S %Z}")

        while True:
            remaining = (target - datetime.now(TZ)).total_seconds()
            if remaining <= 0:
                break
            # Coarse sleep first, then short sleeps near the target for accuracy
            time.sleep(0.05 if remaining <= 2 else min(remaining - 1, 30))

        run_job(settings)


# =====================================================================
# Settings + console UI
# =====================================================================
def load_settings():
    settings = {"times": [], "receiver": DEFAULT_RECEIVER}
    if os.path.exists(SETTINGS_FILE):
        try:
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
            settings["times"] = sorted(saved.get("times", []))
            settings["receiver"] = saved.get("receiver", DEFAULT_RECEIVER)
        except (OSError, json.JSONDecodeError):
            print("Settings file unreadable; using defaults.")
    return settings


def save_settings(settings):
    with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(settings, f, indent=2)


def parse_time(text):
    text = text.strip().upper()
    for fmt in ("%H:%M", "%I:%M %p", "%I:%M%p", "%I %p"):
        try:
            return datetime.strptime(text, fmt).strftime("%H:%M")
        except ValueError:
            pass
    return None


def show_schedule(settings):
    print(f"\nReceiver : {settings['receiver']}")
    print(f"Timezone : {TIMEZONE}")
    if settings["times"]:
        print("Run times: " + ", ".join(settings["times"]))
    else:
        print("Run times: (none set)")


def menu():
    print("\n==============================")
    print("   WEATHER AGENT")
    print("==============================")
    print("1) Add a daily run time")
    print("2) Remove a run time")
    print("3) Show settings and schedule")
    print("4) Run the report now")
    print("5) Start scheduler (keeps running, Ctrl+C to stop)")
    print("6) Change receiver email")
    print("0) Exit")


def main():
    settings = load_settings()
    print(f"Location: {PLACE_NAME} ({LATITUDE}, {LONGITUDE})")

    while True:
        menu()
        choice = input("Choose an option: ").strip()

        if choice == "1":
            t = parse_time(input("Time to send (e.g. 07:30, or 7:30 PM): "))
            if not t:
                print("Invalid time. Use 24h like 07:30 or 12h like 7:30 PM.")
            elif t in settings["times"]:
                print(f"{t} is already scheduled.")
            else:
                settings["times"] = sorted(settings["times"] + [t])
                save_settings(settings)
                print(f"Added {t}.")

        elif choice == "2":
            if not settings["times"]:
                print("Nothing to remove.")
                continue
            for i, t in enumerate(settings["times"], 1):
                print(f"  {i}) {t}")
            raw = input("Number to remove: ").strip()
            if raw.isdigit() and 1 <= int(raw) <= len(settings["times"]):
                removed = settings["times"].pop(int(raw) - 1)
                save_settings(settings)
                print(f"Removed {removed}.")
            else:
                print("Invalid choice.")

        elif choice == "3":
            show_schedule(settings)

        elif choice == "4":
            run_job(settings)

        elif choice == "5":
            try:
                run_scheduler(settings)
            except KeyboardInterrupt:
                print("\nScheduler stopped. Back to menu.")

        elif choice == "6":
            email = input("New receiver email: ").strip()
            if "@" in email and "." in email.split("@")[-1]:
                settings["receiver"] = email
                save_settings(settings)
                print("Receiver updated.")
            else:
                print("That does not look like a valid email.")

        elif choice == "0":
            print("Goodbye.")
            break

        else:
            print("Please choose a number from the menu.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nExiting.")
