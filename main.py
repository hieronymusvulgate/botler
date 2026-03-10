import os
import json
import pickle
import datetime
import requests
import re
import time
from dotenv import load_dotenv
from telegram import Update
from telegram.ext import (
    ApplicationBuilder, CommandHandler, MessageHandler,
    filters, ContextTypes, ConversationHandler
)
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from apscheduler.schedulers.asyncio import AsyncIOScheduler

load_dotenv()

# ── Constants ─────────────────────────────────────────────────────────────────

TOKEN  = os.getenv("TELEGRAM_TOKEN")
MY_ID  = int(os.getenv("MY_TELEGRAM_ID"))
SCOPES = ["https://www.googleapis.com/auth/calendar"]

HOME_FILE = "home.json"

# ── Conversation States ───────────────────────────────────────────────────────

(TITLE, ALL_DAY, START_DATE, MULTI_DAY, END_DATE,
 START_DATETIME, MULTI_DAY_TIME, END_DATETIME, END_TIME,
 LOCATION, DESCRIPTION, COLOR, STATUS, VISIBILITY,
 NOTIF_ASK, NOTIF_INPUT, CONFIRM,
 TRAVEL_ASK, TRAVEL_FROM_HOME, TRAVEL_ORIGIN, TRAVEL_TRANSPORT,
 READ_CHOICE, READ_DAY, READ_START, READ_END,
 REMOVE_DATE, REMOVE_PICK, REMOVE_CONFIRM,
 UPDATE_DATE, UPDATE_PICK, UPDATE_FIELD,
 UPDATE_TITLE, UPDATE_DATETIME, UPDATE_LOCATION,
 UPDATE_TRAVEL_ASK, UPDATE_TRAVEL_FROM_HOME,
 UPDATE_TRAVEL_ORIGIN, UPDATE_TRAVEL_TRANSPORT,
 UPDATE_DESCRIPTION, UPDATE_COLOR, UPDATE_STATUS,
 UPDATE_VISIBILITY, UPDATE_NOTIF_ASK, UPDATE_NOTIF_INPUT,
 UPDATE_CONFIRM) = range(45)

SETHOME_POSTAL = 100

# ── Color Map ─────────────────────────────────────────────────────────────────

COLOR_MAP = {
    "1":  ("Tomato 🔴",    "11"),
    "2":  ("Flamingo 🩷",  "4"),
    "3":  ("Tangerine 🟠", "6"),
    "4":  ("Banana 🟡",    "5"),
    "5":  ("Sage 🌿",      "2"),
    "6":  ("Basil 🟢",     "10"),
    "7":  ("Peacock 🔵",   "7"),
    "8":  ("Blueberry 🫐", "9"),
    "9":  ("Lavender 💜",  "1"),
    "10": ("Grape 🍇",     "3"),
    "11": ("Graphite ⚫",  "8"),
}

# ── Global Scheduler ──────────────────────────────────────────────────────────

_scheduler = None

# ── OneMap Token Cache ────────────────────────────────────────────────────────

_onemap_token  = None
_token_expiry  = 0

# ── OneMap Helpers ────────────────────────────────────────────────────────────

def get_onemap_token():
    """Auto-refresh OneMap token using email/password when expired."""
    global _onemap_token, _token_expiry
    if _onemap_token and time.time() < _token_expiry:
        return _onemap_token
    email    = os.getenv("ONEMAP_EMAIL")
    password = os.getenv("ONEMAP_PASSWORD")
    try:
        res = requests.post(
            "https://www.onemap.gov.sg/api/auth/post/getToken",
            json={"email": email, "password": password}
        ).json()
        _onemap_token = res["access_token"]
        _token_expiry = time.time() + (3 * 24 * 60 * 60) - 300  # 3 days minus 5 min buffer
        print("✅ OneMap token refreshed!")
        return _onemap_token
    except Exception as e:
        print(f"❌ Token refresh failed: {e}")
        return None


def postal_to_coords(postal: str):
    """Convert Singapore postal code to (lat, lng, address) via OneMap."""
    res = requests.get(
        "https://www.onemap.gov.sg/api/common/elastic/search",
        params={"searchVal": postal, "returnGeom": "Y", "getAddrDetails": "Y"}
    ).json()
    if res.get("found", 0) > 0:
        r = res["results"][0]
        return float(r["LATITUDE"]), float(r["LONGITUDE"]), r.get("ADDRESS", "")
    return None, None, None


def search_location(query: str):
    """Accept postal code or place name. Returns (lat, lng, address)."""
    if query.strip().isdigit() and len(query.strip()) == 6:
        return postal_to_coords(query.strip())
    res = requests.get(
        "https://www.onemap.gov.sg/api/common/elastic/search",
        params={"searchVal": query, "returnGeom": "Y", "getAddrDetails": "Y"}
    ).json()
    if res.get("found", 0) > 0:
        r = res["results"][0]
        return float(r["LATITUDE"]), float(r["LONGITUDE"]), r.get("ADDRESS", query)
    return None, None, None


def get_travel_time(start_lat, start_lng, end_lat, end_lng, transport: str,
                    event_dt: datetime.datetime = None):
    token      = get_onemap_token()
    route_type = "pt" if transport == "public" else "drive"
    ref_time   = event_dt if event_dt else datetime.datetime.now()

    params = {
        "start":     f"{start_lat},{start_lng}",
        "end":       f"{end_lat},{end_lng}",
        "routeType": route_type,
    }
    if route_type == "pt":
        params["date"]           = ref_time.strftime("%m-%d-%Y")
        params["time"]           = ref_time.strftime("%H:%M:%S")
        params["mode"]           = "TRANSIT"
        params["numItineraries"] = 1

    res = requests.get(
        "https://www.onemap.gov.sg/api/public/routingsvc/route",
        params=params,
        headers={"Authorization": token}  
    ).json()

    print(f"🗺 OneMap routing status: {res.get('status', res.get('message', 'unknown'))}")

    try:
        if route_type == "pt":
            duration_secs = res["plan"]["itineraries"][0]["duration"]
        else:
            duration_secs = res["route_summary"]["total_time"]
        return round(duration_secs / 60)
    except (KeyError, IndexError):
        print(f"❌ Full response: {res}")
        return None


def get_directions(origin_lat, origin_lng, dest_lat, dest_lng,
                   transport: str, event_dt=None):
    if transport == "private":
        link = (f"https://maps.google.com/maps"
                f"?saddr={origin_lat},{origin_lng}"
                f"&daddr={dest_lat},{dest_lng}")
        return None, link

    token    = get_onemap_token()
    ref_time = event_dt if event_dt else datetime.datetime.now()

    params = {
        "start":          f"{origin_lat},{origin_lng}",
        "end":            f"{dest_lat},{dest_lng}",
        "routeType":      "pt",
        "date":           ref_time.strftime("%m-%d-%Y"),
        "time":           ref_time.strftime("%H:%M:%S"),
        "mode":           "TRANSIT",
        "numItineraries": 1
    }
    res = requests.get(
        "https://www.onemap.gov.sg/api/public/routingsvc/route",
        params=params,
        headers={"Authorization": token}  
    ).json()

    try:
        legs  = res["plan"]["itineraries"][0]["legs"]
        steps = []
        for leg in legs:
            mode = leg["mode"]
            if mode == "WALK":
                dist = round(leg["distance"])
                to   = leg.get("to", {}).get("name", "")
                steps.append(f"🚶 Walk {dist}m to {to}")
            elif mode == "BUS":
                route    = leg.get("routeId", "")
                from_stp = leg.get("from", {}).get("name", "")
                to_stp   = leg.get("to",   {}).get("name", "")
                steps.append(f"🚌 Bus *{route}* from {from_stp}")
                steps.append(f"   Alight at {to_stp}")
            elif mode == "SUBWAY":
                route    = leg.get("routeId", "")
                from_stp = leg.get("from", {}).get("name", "")
                to_stp   = leg.get("to",   {}).get("name", "")
                steps.append(f"🚇 MRT *{route}* from {from_stp}")
                steps.append(f"   Alight at {to_stp}")
        return steps, None
    except (KeyError, IndexError):
        return None, None

# ── Google Calendar Helpers ───────────────────────────────────────────────────

def get_calendar_service():
    """Get authenticated Google Calendar service."""
    creds = None
    if os.path.exists("token.pickle"):
        with open("token.pickle", "rb") as f:
            creds = pickle.load(f)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow  = InstalledAppFlow.from_client_secrets_file("credentials.json", SCOPES)
            creds = flow.run_local_server(port=0)
        with open("token.pickle", "wb") as f:
            pickle.dump(creds, f)
    return build("calendar", "v3", credentials=creds)


def build_description(data: dict):
    """Build event description with optional [TRAVEL] block above human description."""
    parts = []
    if data.get("travel"):
        t = data["travel"]
        from_home = t["from_home"] if isinstance(t["from_home"], bool) else t["from_home"] == "true"
        lines = [
            "[TRAVEL]",
            f"from_home: {str(from_home).lower()}",
            f"transport: {t['transport']}",
            f"dest_lat: {t.get('location_lat') or t.get('dest_lat')}",
            f"dest_lng: {t.get('location_lng') or t.get('dest_lng')}",
            f"dest_address: {t.get('location_address', '')}",
        ]
        if not from_home:
            lines += [
                f"origin_lat: {t['origin_lat']}",
                f"origin_lng: {t['origin_lng']}",
                f"origin_address: {t.get('origin_address', '')}",
            ]
        lines.append("[/TRAVEL]")
        parts.append("\n".join(lines))

    if data.get("description") and data["description"].lower() != "no":
        parts.append(data["description"])

    return "\n\n".join(parts) if parts else ""


def create_calendar_event(data: dict):
    """Create a Google Calendar event. Returns (event_id, html_link)."""
    service     = get_calendar_service()
    description = build_description(data)

    event = {
        "summary":      data["title"],
        "colorId":      data["color_id"],
        "transparency": "transparent" if data["status"] == "Free" else "opaque",
        "visibility":   data["visibility"].lower(),
    }
    if data["location"].lower() != "no":
        event["location"] = data.get("location_address") or data["location"]
    if description:
        event["description"] = description

    if data["all_day"]:
        event["start"] = {"date": data["start_date"]}
        event["end"]   = {"date": data["end_date"]}
    else:
        event["start"] = {"dateTime": data["start_dt"], "timeZone": "Asia/Singapore"}
        event["end"]   = {"dateTime": data["end_dt"],   "timeZone": "Asia/Singapore"}

    if data["notifications"]:
        event["reminders"] = {
            "useDefault": False,
            "overrides":  [{"method": "popup", "minutes": m} for m in data["notifications"]],
        }
    else:
        event["reminders"] = {"useDefault": False, "overrides": []}

    result = service.events().insert(calendarId="primary", body=event).execute()
    return result["id"], result.get("htmlLink")

# ── Home Helpers ──────────────────────────────────────────────────────────────

def get_home():
    """Load home coords from home.json."""
    if os.path.exists(HOME_FILE):
        with open(HOME_FILE, "r") as f:
            return json.load(f)
    return None

# ── ML Prep Time ──────────────────────────────────────────────────────────────

def get_prep_time():
    """Return ML-estimated prep time. Falls back to 30 min until 3+ sessions."""
    if not os.path.exists("prep_log.json"):
        return 30
    with open("prep_log.json", "r") as f:
        log = json.load(f)
    sessions = log.get("sessions", [])
    if len(sessions) < 3:
        return 30
    recent = sessions[-10:]
    return round(sum(s["duration_mins"] for s in recent) / len(recent))


def log_prep_time(duration_mins: int):
    """Append a prep session to prep_log.json."""
    log = {"sessions": []}
    if os.path.exists("prep_log.json"):
        with open("prep_log.json", "r") as f:
            log = json.load(f)
    log["sessions"].append({
        "date":          datetime.datetime.now().strftime("%Y-%m-%d"),
        "duration_mins": duration_mins
    })
    with open("prep_log.json", "w") as f:
        json.dump(log, f, indent=2)

# ── Travel Block Parser ───────────────────────────────────────────────────────

def parse_travel_block(description: str):
    """Extract key-value pairs from [TRAVEL]...[/TRAVEL] in event description."""
    if not description:
        return None
    match = re.search(r'\[TRAVEL\](.*?)\[/TRAVEL\]', description, re.DOTALL)
    if not match:
        return None
    data = {}
    for line in match.group(1).strip().splitlines():
        if ":" in line:
            key, val = line.split(":", 1)
            data[key.strip()] = val.strip()
    return data

# ── Travel Timing Calculator ──────────────────────────────────────────────────

def calculate_times(travel: dict, event_time: datetime.datetime):
    """
    Given a travel dict and event datetime, calculate:
      travel_mins, leave_at, remind_at, recheck_at
    Handles both user_data dicts (bool from_home, location_lat/lng keys)
    and parsed [TRAVEL] block dicts (string from_home, dest_lat/lng keys).
    Returns a tuple or None on failure.
    """
    # Normalise from_home
    raw_from_home = travel.get("from_home", True)
    from_home = raw_from_home if isinstance(raw_from_home, bool) else raw_from_home == "true"

    transport = travel.get("transport", "public")

    # Support both key naming conventions
    dest_lat = float(travel.get("dest_lat") or travel.get("location_lat") or 0)
    dest_lng = float(travel.get("dest_lng") or travel.get("location_lng") or 0)

    if from_home:
        home = get_home()
        if not home:
            print("❌ No home set!")
            return None
        origin_lat = home["lat"]
        origin_lng = home["lng"]
    else:
        origin_lat = float(travel.get("origin_lat", 0))
        origin_lng = float(travel.get("origin_lng", 0))

    travel_mins = get_travel_time(
        origin_lat, origin_lng,
        dest_lat, dest_lng,
        transport, event_time
    )
    if travel_mins is None:
        return None

    prep_mins    = get_prep_time() if from_home else 0
    leave_at     = event_time - datetime.timedelta(minutes=travel_mins + (0 if from_home else 15))
    remind_at    = leave_at - datetime.timedelta(minutes=prep_mins)
    recheck_mins = max(1, round(travel_mins * 0.2))
    recheck_at   = remind_at - datetime.timedelta(minutes=recheck_mins)

    return travel_mins, leave_at, remind_at, recheck_at

# ── Scheduler Jobs ────────────────────────────────────────────────────────────

async def send_reminder(bot, title, leave_at, travel_mins, travel,
                        event_time, from_home):
    """
    Fire the final reminder message with full breakdown and directions.
    Also writes pending_leaving.json for /leaving to consume.
    """
    transport = travel.get("transport", "public")
    dest_lat  = float(travel.get("dest_lat") or travel.get("location_lat") or 0)
    dest_lng  = float(travel.get("dest_lng") or travel.get("location_lng") or 0)

    if from_home:
        home       = get_home()
        origin_lat = home["lat"]
        origin_lng = home["lng"]
    else:
        origin_lat = float(travel.get("origin_lat", 0))
        origin_lng = float(travel.get("origin_lng", 0))

    steps, maps_link = get_directions(
        origin_lat, origin_lng,
        dest_lat, dest_lng,
        transport, event_time
    )

    prep_mins = get_prep_time() if from_home else 0

    if from_home:
        header = (
            f"🏠 *Start prepping for:* {title}\n"
            f"🕐 *Leave by:* {leave_at.strftime('%H:%M')}\n"
            f"🚌 *Transport:* {transport.capitalize()}\n"
            f"⏱ *Travel time:* {travel_mins} min\n"
            f"💪 *Prep time:* {prep_mins} min"
        )
    else:
        header = (
            f"📍 *Time to leave for:* {title}\n"
            f"🕐 *Leave by:* {leave_at.strftime('%H:%M')}\n"
            f"🚌 *Transport:* {transport.capitalize()}\n"
            f"⏱ *Travel time:* {travel_mins} min"
        )

    await bot.send_message(chat_id=MY_ID, text=header, parse_mode="Markdown")

    if transport == "private":
        await bot.send_message(
            chat_id=MY_ID,
            text=f"🗺 *Directions:*\n{maps_link}",
            parse_mode="Markdown"
        )
    else:
        if steps:
            await bot.send_message(
                chat_id=MY_ID,
                text="🗺 *Directions:*\n" + "\n".join(steps),
                parse_mode="Markdown"
            )

    # Save context for /leaving
    pending = {
        "title":      title,
        "from_home":  from_home,
        "prep_start": datetime.datetime.now().isoformat() if from_home else None,
        "dest_lat":   dest_lat,
        "dest_lng":   dest_lng,
        "transport":  transport,
        "event_time": event_time.isoformat()
    }
    with open("pending_leaving.json", "w") as f:
        json.dump(pending, f)

    if from_home:
        await bot.send_message(
            chat_id=MY_ID,
            text="When you leave, send /leaving"
        )


async def recheck_and_update(bot, event_id, title, travel, event_time,
                              old_remind_at, old_leave_at, old_travel_mins):
    """
    Recalculate travel time close to event.
    If leave time shifts by more than 5 min, reschedule reminder and notify.
    """
    print(f"🔄 Rechecking travel for: {title}")
    result = calculate_times(travel, event_time)
    if result is None:
        print(f"❌ Recheck failed for {title}")
        return

    new_travel_mins, new_leave_at, new_remind_at, _ = result
    diff = abs((new_leave_at - old_leave_at).total_seconds() / 60)
    print(f"   Old leave: {old_leave_at.strftime('%H:%M')} | "
          f"New leave: {new_leave_at.strftime('%H:%M')} | Diff: {diff:.1f} min")

    if diff > 5:
        from_home = travel.get("from_home")
        from_home = from_home if isinstance(from_home, bool) else from_home == "true"

        try:
            _scheduler.remove_job(f"{event_id}_reminder")
        except Exception:
            pass

        now = datetime.datetime.now()
        if new_remind_at > now:
            _scheduler.add_job(
                send_reminder, "date",
                run_date=new_remind_at,
                args=[bot, title, new_leave_at, new_travel_mins,
                      travel, event_time, from_home],
                id=f"{event_id}_reminder",
                replace_existing=True
            )

        await bot.send_message(
            chat_id=MY_ID,
            text=(
                f"⚠️ *Leave time updated for:* {title}\n"
                f"🕐 *New leave time:* {new_leave_at.strftime('%H:%M')} "
                f"(was {old_leave_at.strftime('%H:%M')})\n"
                f"⏱ *New travel time:* {new_travel_mins} min"
            ),
            parse_mode="Markdown"
        )
        print(f"   ✅ Rescheduled reminder at {new_remind_at.strftime('%H:%M')}")
    else:
        print(f"   ✅ No significant change, keeping original reminder")


async def schedule_travel_reminders(bot, event_id: str, title: str,
                                     travel: dict, event_time: datetime.datetime):
    """
    Calculate times and schedule:
      1. recheck job at (remind_at - 20% of travel_mins)
      2. reminder job at remind_at
    """
    global _scheduler
    now = datetime.datetime.now()

    result = calculate_times(travel, event_time)
    if result is None:
        print(f"❌ Could not calculate times for {title}")
        return

    travel_mins, leave_at, remind_at, recheck_at = result
    from_home = travel.get("from_home")
    from_home = from_home if isinstance(from_home, bool) else from_home == "true"

    print(f"📌 {title}")
    print(f"   Travel: {travel_mins}min | Leave: {leave_at.strftime('%H:%M')} | "
          f"Remind: {remind_at.strftime('%H:%M')} | Recheck: {recheck_at.strftime('%H:%M')}")

    if recheck_at > now:
        _scheduler.add_job(
            recheck_and_update, "date",
            run_date=recheck_at,
            args=[bot, event_id, title, travel, event_time,
                  remind_at, leave_at, travel_mins],
            id=f"{event_id}_recheck",
            replace_existing=True
        )
        print(f"   ⏰ Recheck scheduled at {recheck_at.strftime('%H:%M')}")

    if remind_at > now:
        _scheduler.add_job(
            send_reminder, "date",
            run_date=remind_at,
            args=[bot, title, leave_at, travel_mins, travel, event_time, from_home],
            id=f"{event_id}_reminder",
            replace_existing=True
        )
        print(f"   ⏰ Reminder scheduled at {remind_at.strftime('%H:%M')}")
    else:
        print(f"   ⏭ Remind time already passed, skipping")

# ── General Helpers ───────────────────────────────────────────────────────────

def is_me(update: Update):
    return update.message.from_user.id == MY_ID


def parse_date(text: str):
    """ddmmyy → datetime.date"""
    return datetime.datetime.strptime(text.strip(), "%d%m%y").date()


def parse_datetime(text: str):
    """ddmmyy hhmm → datetime.datetime"""
    return datetime.datetime.strptime(text.strip(), "%d%m%y %H%M")


def parse_notification(text: str):
    """30M / 2H / 1D → minutes as int, or None on bad input."""
    text = text.strip().upper()
    try:
        if text.endswith("M"):
            return int(text[:-1])
        elif text.endswith("H"):
            return int(text[:-1]) * 60
        elif text.endswith("D"):
            return int(text[:-1]) * 1440
    except ValueError:
        pass
    return None


def format_summary(data: dict):
    """Build a human-readable event summary string."""
    lines = [
        f"📋 *Title:* {data['title']}",
        f"📅 *All Day:* {'Yes' if data['all_day'] else 'No'}",
    ]
    if data["all_day"]:
        lines.append(f"🗓 *Start:* {data['start_date']}")
        lines.append(f"🗓 *End:* {data['end_date']}")
    else:
        lines.append(f"🗓 *Start:* {data['start_dt']}")
        lines.append(f"🗓 *End:* {data['end_dt']}")

    lines.append(f"📍 *Location:* {data.get('location_address') or data['location']}")

    if data.get("travel"):
        t         = data["travel"]
        from_home = t["from_home"] if isinstance(t["from_home"], bool) else t["from_home"] == "true"
        if from_home:
            lines.append(f"🚗 *Travel:* {t['transport'].capitalize()} from 🏠 Home")
        else:
            lines.append(f"🚗 *Travel:* {t['transport'].capitalize()} "
                         f"from 📍 {t.get('origin_address', 'Stored location')}")
    else:
        lines.append("🚗 *Travel:* None")

    lines += [
        f"📝 *Description:* {data['description']}",
        f"🎨 *Color:* {data['color_name']}",
        f"📌 *Status:* {data['status']}",
        f"👁 *Visibility:* {data['visibility']}",
    ]
    if data["notifications"]:
        notif_str = ", ".join(f"{m} min" for m in data["notifications"])
        lines.append(f"🔔 *Notifications:* {notif_str} before")
    else:
        lines.append("🔔 *Notifications:* None")

    return "\n".join(lines)

# ── /start ────────────────────────────────────────────────────────────────────

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_me(update):
        await update.message.reply_text("Sorry, this bot is private.")
        return
    await update.message.reply_text("Hey! I'm your smart scheduling assistant 🗓️")
    await update.message.reply_text(
        "Commands:\n"
        "/createevent – Create a calendar event\n"
        "/read – View events\n"
        "/sethome – Set your home location\n"
        "/leaving – Log that you're leaving"
        "/remove – Delete an event\n"
        "/update – Edit an event\n"
    )

# ── /sethome ──────────────────────────────────────────────────────────────────

async def sethome(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_me(update):
        await update.message.reply_text("Sorry, this bot is private.")
        return ConversationHandler.END
    home = get_home()
    if home:
        await update.message.reply_text(
            f"🏠 Current home: {home['address']}\n\n"
            f"Send a new postal code to update, or 'cancel' to keep it."
        )
    else:
        await update.message.reply_text(
            "🏠 *What is your home postal code?*", parse_mode="Markdown"
        )
    return SETHOME_POSTAL


async def get_home_postal(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        await update.message.reply_text("❌ Cancelled.")
        return ConversationHandler.END

    postal = update.message.text.strip()
    if not postal.isdigit() or len(postal) != 6:
        await update.message.reply_text("❌ Please enter a valid 6-digit Singapore postal code.")
        return SETHOME_POSTAL

    await update.message.reply_text("🔍 Looking up your address...")
    lat, lng, address = postal_to_coords(postal)
    if lat is None:
        await update.message.reply_text("❌ Couldn't find that postal code. Please try again.")
        return SETHOME_POSTAL

    with open(HOME_FILE, "w") as f:
        json.dump({"postal": postal, "lat": lat, "lng": lng, "address": address}, f)

    await update.message.reply_text("✅ Home saved!")
    await update.message.reply_text(f"📍 *{address}*", parse_mode="Markdown")
    return ConversationHandler.END

# ── /createevent – Entry & Date/Time ─────────────────────────────────────────

async def createevent(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_me(update):
        await update.message.reply_text("Sorry, this bot is private.")
        return ConversationHandler.END
    context.user_data.clear()
    context.user_data["notifications"] = []
    await update.message.reply_text("Let's create an event! Type 'cancel' anytime to abort.")
    await update.message.reply_text("📋 *Title?*", parse_mode="Markdown")
    return TITLE


async def get_title(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    context.user_data["title"] = update.message.text
    await update.message.reply_text("📅 *All day event?* (yes/no)", parse_mode="Markdown")
    return ALL_DAY


async def get_all_day(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    ans = update.message.text.lower()
    if ans not in ["yes", "no"]:
        await update.message.reply_text("Please reply with *yes* or *no*", parse_mode="Markdown")
        return ALL_DAY
    context.user_data["all_day"] = (ans == "yes")
    if context.user_data["all_day"]:
        await update.message.reply_text("🗓 *Start date?* (ddmmyy)", parse_mode="Markdown")
        return START_DATE
    await update.message.reply_text("🗓 *Start date & time?* (ddmmyy hhmm)", parse_mode="Markdown")
    return START_DATETIME


# All-day path
async def get_start_date(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    try:
        d = parse_date(update.message.text)
        context.user_data["start_date_obj"] = d
        context.user_data["start_date"]     = d.isoformat()
    except ValueError:
        await update.message.reply_text("❌ Invalid format. Use *ddmmyy* e.g. 200125", parse_mode="Markdown")
        return START_DATE
    await update.message.reply_text("🗓 *Does it end on a different day?* (yes/no)", parse_mode="Markdown")
    return MULTI_DAY


async def get_multi_day(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    ans = update.message.text.lower()
    if ans not in ["yes", "no"]:
        await update.message.reply_text("Please reply with *yes* or *no*", parse_mode="Markdown")
        return MULTI_DAY
    if ans == "yes":
        await update.message.reply_text("🗓 *End date?* (ddmmyy)", parse_mode="Markdown")
        return END_DATE
    d = context.user_data["start_date_obj"]
    context.user_data["end_date"] = (d + datetime.timedelta(days=1)).isoformat()
    return await ask_location(update, context)


async def get_end_date(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    try:
        d = parse_date(update.message.text)
        context.user_data["end_date"] = (d + datetime.timedelta(days=1)).isoformat()
    except ValueError:
        await update.message.reply_text("❌ Invalid format. Use *ddmmyy*", parse_mode="Markdown")
        return END_DATE
    return await ask_location(update, context)


# Timed path
async def get_start_datetime(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    try:
        dt = parse_datetime(update.message.text)
        context.user_data["start_dt_obj"] = dt
        context.user_data["start_dt"]     = dt.strftime("%Y-%m-%dT%H:%M:%S")
    except ValueError:
        await update.message.reply_text("❌ Invalid format. Use *ddmmyy hhmm* e.g. 200125 1430", parse_mode="Markdown")
        return START_DATETIME
    await update.message.reply_text("🗓 *Does it end on a different day?* (yes/no)", parse_mode="Markdown")
    return MULTI_DAY_TIME


async def get_multi_day_time(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    ans = update.message.text.lower()
    if ans not in ["yes", "no"]:
        await update.message.reply_text("Please reply with *yes* or *no*", parse_mode="Markdown")
        return MULTI_DAY_TIME
    if ans == "yes":
        await update.message.reply_text("🗓 *End date & time?* (ddmmyy hhmm)", parse_mode="Markdown")
        return END_DATETIME
    await update.message.reply_text("⏰ *End time?* (hhmm)", parse_mode="Markdown")
    return END_TIME


async def get_end_datetime(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    try:
        dt = parse_datetime(update.message.text)
        context.user_data["end_dt"] = dt.strftime("%Y-%m-%dT%H:%M:%S")
    except ValueError:
        await update.message.reply_text("❌ Invalid format. Use *ddmmyy hhmm*", parse_mode="Markdown")
        return END_DATETIME
    return await ask_location(update, context)


async def get_end_time(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    try:
        t      = datetime.datetime.strptime(update.message.text.strip(), "%H%M").time()
        start  = context.user_data["start_dt_obj"]
        end_dt = datetime.datetime.combine(start.date(), t)
        context.user_data["end_dt"] = end_dt.strftime("%Y-%m-%dT%H:%M:%S")
    except ValueError:
        await update.message.reply_text("❌ Invalid format. Use *hhmm* e.g. 1530", parse_mode="Markdown")
        return END_TIME
    return await ask_location(update, context)

# ── /createevent – Location & Travel ─────────────────────────────────────────

async def ask_location(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("📍 *Location?* (postal code, place name, or 'no')", parse_mode="Markdown")
    return LOCATION


async def get_location(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    context.user_data["location"] = update.message.text
    if update.message.text.lower() == "no":
        context.user_data["travel"] = None
        await update.message.reply_text("📝 *Description?* (or 'no')", parse_mode="Markdown")
        return DESCRIPTION
    await update.message.reply_text("🚗 *Do you need to travel to this event?* (yes/no)", parse_mode="Markdown")
    return TRAVEL_ASK


async def get_travel_ask(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    ans = update.message.text.lower()
    if ans not in ["yes", "no"]:
        await update.message.reply_text("Please reply with *yes* or *no*", parse_mode="Markdown")
        return TRAVEL_ASK
    if ans == "no":
        context.user_data["travel"] = None
        await update.message.reply_text("📝 *Description?* (or 'no')", parse_mode="Markdown")
        return DESCRIPTION
    await update.message.reply_text("🏠 *Leaving from home?* (yes/no)", parse_mode="Markdown")
    return TRAVEL_FROM_HOME


async def get_travel_from_home(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    ans = update.message.text.lower()
    if ans not in ["yes", "no"]:
        await update.message.reply_text("Please reply with *yes* or *no*", parse_mode="Markdown")
        return TRAVEL_FROM_HOME
    context.user_data["travel_from_home"] = (ans == "yes")
    if ans == "no":
        await update.message.reply_text(
            "📍 *Where are you travelling from?* (postal code or place name)",
            parse_mode="Markdown"
        )
        return TRAVEL_ORIGIN
    await update.message.reply_text("🚌 *Transport mode?* (public/private)", parse_mode="Markdown")
    return TRAVEL_TRANSPORT


async def get_travel_origin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    await update.message.reply_text("🔍 Looking up origin location...")
    lat, lng, address = search_location(update.message.text)
    if lat is None:
        await update.message.reply_text("❌ Couldn't find that location. Please try again.")
        return TRAVEL_ORIGIN
    context.user_data["origin_lat"]     = lat
    context.user_data["origin_lng"]     = lng
    context.user_data["origin_address"] = address
    await update.message.reply_text(f"📍 Found: *{address}*", parse_mode="Markdown")
    await update.message.reply_text("🚌 *Transport mode?* (public/private)", parse_mode="Markdown")
    return TRAVEL_TRANSPORT


async def get_travel_transport(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    ans = update.message.text.lower()
    if ans not in ["public", "private"]:
        await update.message.reply_text("Please reply with *public* or *private*", parse_mode="Markdown")
        return TRAVEL_TRANSPORT

    await update.message.reply_text("🔍 Looking up event location...")
    lat, lng, address = search_location(context.user_data["location"])
    if lat is None:
        await update.message.reply_text("❌ Couldn't find that location. Please re-enter the event location.")
        return TRAVEL_TRANSPORT

    context.user_data["location_lat"]     = lat
    context.user_data["location_lng"]     = lng
    context.user_data["location_address"] = address

    travel = {
        "from_home":       context.user_data["travel_from_home"],
        "transport":       ans,
        "location_lat":    lat,
        "location_lng":    lng,
        "location_address": address,
    }
    if not context.user_data["travel_from_home"]:
        travel["origin_lat"]     = context.user_data["origin_lat"]
        travel["origin_lng"]     = context.user_data["origin_lng"]
        travel["origin_address"] = context.user_data["origin_address"]

    context.user_data["travel"] = travel
    await update.message.reply_text(f"📍 Event location: *{address}*", parse_mode="Markdown")
    await update.message.reply_text("📝 *Description?* (or 'no')", parse_mode="Markdown")
    return DESCRIPTION

# ── /createevent – Remaining Fields ──────────────────────────────────────────

async def get_description(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    context.user_data["description"] = update.message.text
    color_list = "\n".join(f"{k}. {v[0]}" for k, v in COLOR_MAP.items())
    await update.message.reply_text(f"🎨 *Color?* Choose a number:\n{color_list}", parse_mode="Markdown")
    return COLOR


async def get_color(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    choice = update.message.text.strip()
    if choice not in COLOR_MAP:
        await update.message.reply_text("❌ Please pick a number from 1 to 11")
        return COLOR
    context.user_data["color_name"] = COLOR_MAP[choice][0]
    context.user_data["color_id"]   = COLOR_MAP[choice][1]
    await update.message.reply_text("📌 *Status?* (Busy/Free)", parse_mode="Markdown")
    return STATUS


async def get_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    ans = update.message.text.strip().capitalize()
    if ans not in ["Busy", "Free"]:
        await update.message.reply_text("Please reply with *Busy* or *Free*", parse_mode="Markdown")
        return STATUS
    context.user_data["status"] = ans
    await update.message.reply_text("👁 *Visibility?* (Default/Public/Private)", parse_mode="Markdown")
    return VISIBILITY


async def get_visibility(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    ans = update.message.text.strip().capitalize()
    if ans not in ["Default", "Public", "Private"]:
        await update.message.reply_text("Please reply with *Default*, *Public*, or *Private*", parse_mode="Markdown")
        return VISIBILITY
    context.user_data["visibility"] = ans
    await update.message.reply_text("🔔 *Notifications?* (yes/no)", parse_mode="Markdown")
    return NOTIF_ASK


async def get_notif_ask(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    ans = update.message.text.lower()
    if ans not in ["yes", "no"]:
        await update.message.reply_text("Please reply with *yes* or *no*", parse_mode="Markdown")
        return NOTIF_ASK
    if ans == "yes":
        await update.message.reply_text(
            "🔔 Enter notifications one at a time (e.g. *30M*, *2H*, *1D*)\n"
            "Type *done* when finished.",
            parse_mode="Markdown"
        )
        return NOTIF_INPUT
    return await show_summary(update, context)


async def get_notif_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    if update.message.text.lower() == "done":
        return await show_summary(update, context)
    minutes = parse_notification(update.message.text)
    if minutes is None:
        await update.message.reply_text("❌ Invalid format. Use *30M*, *2H*, or *1D*", parse_mode="Markdown")
        return NOTIF_INPUT
    context.user_data["notifications"].append(minutes)
    await update.message.reply_text("✅ Added! Enter another or type *done*", parse_mode="Markdown")
    return NOTIF_INPUT


async def show_summary(update: Update, context: ContextTypes.DEFAULT_TYPE):
    summary = format_summary(context.user_data)
    await update.message.reply_text("Here's your event summary:")
    await update.message.reply_text(summary, parse_mode="Markdown")
    await update.message.reply_text("✅ *Confirm?* (yes/no)", parse_mode="Markdown")
    return CONFIRM


async def get_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    ans = update.message.text.lower()
    if ans not in ["yes", "no"]:
        await update.message.reply_text("Please reply with *yes* or *no*", parse_mode="Markdown")
        return CONFIRM
    if ans == "no":
        await update.message.reply_text("❌ Event cancelled.")
        return ConversationHandler.END

    await update.message.reply_text("Creating your event...")
    try:
        event_id, link = create_calendar_event(context.user_data)
        await update.message.reply_text("✅ Event created!")
        await update.message.reply_text(f"🔗 {link}")
        if context.user_data.get("travel") and context.user_data.get("start_dt"):
            event_time = datetime.datetime.fromisoformat(context.user_data["start_dt"])
            await schedule_travel_reminders(
                context.bot,
                event_id,
                context.user_data["title"],
                context.user_data["travel"],
                event_time
            )
            await update.message.reply_text("⏰ Travel reminders scheduled!")

    except Exception as e:
        await update.message.reply_text(f"❌ Something went wrong: {str(e)}")
    return ConversationHandler.END


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("❌ Cancelled.")
    return ConversationHandler.END

# ── /leaving ──────────────────────────────────────────────────────────────────

waiting_for_location = False

async def leaving(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global waiting_for_location
    if not is_me(update):
        return

    if not os.path.exists("pending_leaving.json"):
        await update.message.reply_text("No pending travel event found.")
        return

    with open("pending_leaving.json", "r") as f:
        pending = json.load(f)

    from_home = pending.get("from_home", True)
    now       = datetime.datetime.now()

    if from_home:
        prep_start = pending.get("prep_start")
        duration   = 0
        if prep_start:
            duration = round((now - datetime.datetime.fromisoformat(prep_start)).total_seconds() / 60)
            log_prep_time(duration)

        home = get_home()
        if not home:
            await update.message.reply_text("❌ Home not set. Use /sethome first.")
            return

        travel_mins = get_travel_time(
            home["lat"], home["lng"],
            pending["dest_lat"], pending["dest_lng"],
            pending["transport"]
        )
        if travel_mins is None:
            await update.message.reply_text("❌ Couldn't calculate travel time.")
            return

        arrive_at  = now + datetime.timedelta(minutes=travel_mins)
        event_time = datetime.datetime.fromisoformat(pending["event_time"])
        buffer     = round((event_time - arrive_at).total_seconds() / 60)

        await update.message.reply_text(
            f"✅ *Prep time logged:* {duration} min\n"
            f"🚌 *Travel time:* {travel_mins} min\n"
            f"🏁 *Estimated arrival:* {arrive_at.strftime('%H:%M')}\n"
            f"{'✅ On time!' if buffer >= 0 else '⚠️ You might be late!'}",
            parse_mode="Markdown"
        )
        os.remove("pending_leaving.json")
    else:
        waiting_for_location = True
        await update.message.reply_text(
            "📍 Please share your current location (Telegram attachment → Location)"
        )


async def handle_location(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global waiting_for_location
    if not is_me(update) or not waiting_for_location:
        return
    if not os.path.exists("pending_leaving.json"):
        return

    waiting_for_location = False
    with open("pending_leaving.json", "r") as f:
        pending = json.load(f)

    user_lat = update.message.location.latitude
    user_lng = update.message.location.longitude

    travel_mins = get_travel_time(
        user_lat, user_lng,
        pending["dest_lat"], pending["dest_lng"],
        pending["transport"]
    )
    if travel_mins is None:
        await update.message.reply_text("❌ Couldn't calculate travel time. Please try again.")
        return

    now        = datetime.datetime.now()
    arrive_at  = now + datetime.timedelta(minutes=travel_mins + 5)
    event_time = datetime.datetime.fromisoformat(pending["event_time"])
    buffer     = round((event_time - arrive_at).total_seconds() / 60)

    await update.message.reply_text(
        f"🚌 *Transport:* {pending['transport'].capitalize()}\n"
        f"⏱ *Travel time:* {travel_mins} min\n"
        f"🏁 *Estimated arrival:* {arrive_at.strftime('%H:%M')}\n"
        f"{'✅ On time!' if buffer >= 0 else f'⚠️ You might be late by {abs(buffer)} min!'}",
        parse_mode="Markdown"
    )
    os.remove("pending_leaving.json")

# ── Bot Initialisation ────────────────────────────────────────────────────────

async def post_init(application):
    """Start the APScheduler after the event loop is running."""
    global _scheduler
    token = get_onemap_token() # can just leave here for debug if you want to
    print(f"🔑 Token result: {token}")

    _scheduler = AsyncIOScheduler()
    _scheduler.start()
    print("✅ Scheduler started!")

# ── /read ─────────────────────────────────────────────────────────────────────

def fetch_events_in_range(start_dt: datetime.datetime, end_dt: datetime.datetime):
    """Fetch Google Calendar events between two datetimes."""
    try:
        service  = get_calendar_service()
        time_min = start_dt.isoformat() + "Z"
        time_max = end_dt.isoformat() + "Z"
        result   = service.events().list(
            calendarId="primary",
            timeMin=time_min,
            timeMax=time_max,
            singleEvents=True,
            orderBy="startTime"
        ).execute()
        return result.get("items", [])
    except Exception as e:
        print(f"❌ Error fetching events: {e}")
        return []


def format_event_list(events: list):
    """Format a list of Google Calendar events into readable messages."""
    if not events:
        return ["📭 No events found."]

    messages = []
    for i, event in enumerate(events, 1):
        title    = event.get("summary", "Untitled")
        location = event.get("location", "No location")
        desc     = event.get("description", "")
        travel   = parse_travel_block(desc)

        # Time
        start = event["start"]
        if "dateTime" in start:
            dt       = datetime.datetime.fromisoformat(start["dateTime"])
            time_str = dt.strftime("%d/%m/%y %H:%M")
        else:
            time_str = f"{start['date']} (All Day)"

        # Travel info
        if travel:
            from_home  = travel.get("from_home", "true") == "true"
            transport  = travel.get("transport", "").capitalize()
            origin_str = "🏠 Home" if from_home else f"📍 {travel.get('origin_address', 'Stored location')}"
            travel_str = f"\n🚗 *Travel:* {transport} from {origin_str}"
        else:
            travel_str = ""

        messages.append(
            f"*{i}. {title}*\n"
            f"🕐 {time_str}\n"
            f"📍 {location}"
            f"{travel_str}"
        )
    return messages

async def read(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_me(update):
        await update.message.reply_text("Sorry, this bot is private.")
        return ConversationHandler.END
    await update.message.reply_text(
        "📅 *Read events — Day or range?* (day/range)",
        parse_mode="Markdown"
    )
    return READ_CHOICE


async def read_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    ans = update.message.text.lower()
    if ans not in ["day", "range"]:
        await update.message.reply_text("Please reply with *day* or *range*", parse_mode="Markdown")
        return READ_CHOICE
    context.user_data["read_mode"] = ans
    await update.message.reply_text(
        "🗓 *Which day?* (ddmmyy)" if ans == "day" else "🗓 *Start date?* (ddmmyy)",
        parse_mode="Markdown"
    )
    return READ_DAY


async def read_day(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    try:
        d = parse_date(update.message.text)
    except ValueError:
        await update.message.reply_text("❌ Invalid format. Use *ddmmyy*", parse_mode="Markdown")
        return READ_DAY

    if context.user_data["read_mode"] == "day":
        # Fetch single day
        start_dt = datetime.datetime.combine(d, datetime.time.min)
        end_dt   = datetime.datetime.combine(d, datetime.time.max)
        events   = fetch_events_in_range(start_dt, end_dt)
        messages = format_event_list(events)
        await update.message.reply_text(
            f"📅 *Events on {d.strftime('%d/%m/%y')}:*",
            parse_mode="Markdown"
        )
        for msg in messages:
            await update.message.reply_text(msg, parse_mode="Markdown")
        return ConversationHandler.END
    else:
        context.user_data["read_start"] = d
        await update.message.reply_text("🗓 *End date?* (ddmmyy)", parse_mode="Markdown")
        return READ_END


async def read_end(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    try:
        d = parse_date(update.message.text)
    except ValueError:
        await update.message.reply_text("❌ Invalid format. Use *ddmmyy*", parse_mode="Markdown")
        return READ_END

    start_d  = context.user_data["read_start"]
    start_dt = datetime.datetime.combine(start_d, datetime.time.min)
    end_dt   = datetime.datetime.combine(d, datetime.time.max)

    if end_dt < start_dt:
        await update.message.reply_text("❌ End date must be after start date.")
        return READ_END

    events   = fetch_events_in_range(start_dt, end_dt)
    messages = format_event_list(events)
    await update.message.reply_text(
        f"📅 *Events from {start_d.strftime('%d/%m/%y')} to {d.strftime('%d/%m/%y')}:*",
        parse_mode="Markdown"
    )
    for msg in messages:
        await update.message.reply_text(msg, parse_mode="Markdown")
    return ConversationHandler.END

# ── /remove ───────────────────────────────────────────────────────────────────

async def remove(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_me(update):
        await update.message.reply_text("Sorry, this bot is private.")
        return ConversationHandler.END
    await update.message.reply_text("🗑 *Which date?* (ddmmyy)", parse_mode="Markdown")
    return REMOVE_DATE


async def remove_date(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    try:
        d = parse_date(update.message.text)
    except ValueError:
        await update.message.reply_text("❌ Invalid format. Use *ddmmyy*", parse_mode="Markdown")
        return REMOVE_DATE

    start_dt = datetime.datetime.combine(d, datetime.time.min)
    end_dt   = datetime.datetime.combine(d, datetime.time.max)
    events   = fetch_events_in_range(start_dt, end_dt)

    if not events:
        await update.message.reply_text(f"📭 No events found on {d.strftime('%d/%m/%y')}.")
        return ConversationHandler.END

    # Store events for next step
    context.user_data["remove_events"] = events

    # Show numbered list
    messages = format_event_list(events)
    await update.message.reply_text(
        f"📅 *Events on {d.strftime('%d/%m/%y')}:*",
        parse_mode="Markdown"
    )
    for msg in messages:
        await update.message.reply_text(msg, parse_mode="Markdown")
    await update.message.reply_text(
        "Which event to remove? Enter the number.",
        parse_mode="Markdown"
    )
    return REMOVE_PICK


async def remove_pick(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)

    events = context.user_data.get("remove_events", [])
    try:
        idx   = int(update.message.text.strip()) - 1
        event = events[idx]
    except (ValueError, IndexError):
        await update.message.reply_text(f"❌ Please enter a number between 1 and {len(events)}.")
        return REMOVE_PICK

    context.user_data["remove_event"] = event

    # Show summary
    title    = event.get("summary", "Untitled")
    location = event.get("location", "No location")
    start    = event["start"]
    if "dateTime" in start:
        dt       = datetime.datetime.fromisoformat(start["dateTime"])
        time_str = dt.strftime("%d/%m/%y %H:%M")
    else:
        time_str = f"{start['date']} (All Day)"

    await update.message.reply_text(
        f"🗑 *Remove this event?*\n\n"
        f"📋 *{title}*\n"
        f"🕐 {time_str}\n"
        f"📍 {location}\n\n"
        f"Confirm? (yes/no)",
        parse_mode="Markdown"
    )
    return REMOVE_CONFIRM


async def remove_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    ans = update.message.text.lower()
    if ans not in ["yes", "no"]:
        await update.message.reply_text("Please reply with *yes* or *no*", parse_mode="Markdown")
        return REMOVE_CONFIRM
    if ans == "no":
        await update.message.reply_text("❌ Removal cancelled.")
        return ConversationHandler.END

    event    = context.user_data["remove_event"]
    event_id = event["id"]
    title    = event.get("summary", "Untitled")

    try:
        service = get_calendar_service()
        service.events().delete(calendarId="primary", eventId=event_id).execute()

        # Cancel any scheduled reminders for this event
        for suffix in ["_reminder", "_recheck"]:
            try:
                _scheduler.remove_job(f"{event_id}{suffix}")
                print(f"🗑 Cancelled job {event_id}{suffix}")
            except Exception:
                pass

        await update.message.reply_text(f"✅ *{title}* has been removed!")
    except Exception as e:
        await update.message.reply_text(f"❌ Something went wrong: {str(e)}")

    return ConversationHandler.END

# ── /update ───────────────────────────────────────────────────────────────────

def event_to_data(event: dict):
    """Convert a Google Calendar event object into an editable data dict."""
    data = {}
    data["title"]     = event.get("summary", "")
    data["color_id"]  = event.get("colorId", "1")
    data["color_name"] = next(
        (v[0] for v in COLOR_MAP.values() if v[1] == data["color_id"]),
        "Default"
    )
    data["status"]     = "Busy" if event.get("transparency", "opaque") == "opaque" else "Free"
    data["visibility"] = event.get("visibility", "default").capitalize()
    data["location"]   = event.get("location", "no")

    # Description and travel block
    raw_desc = event.get("description", "")
    travel   = parse_travel_block(raw_desc)
    clean_desc = re.sub(r'\[TRAVEL\].*?\[/TRAVEL\]', '', raw_desc, flags=re.DOTALL).strip()
    data["description"] = clean_desc if clean_desc else "no"
    data["travel"]      = travel

    # Notifications
    reminders = event.get("reminders", {})
    overrides = reminders.get("overrides", [])
    data["notifications"] = [r["minutes"] for r in overrides]

    # Times
    start = event["start"]
    end   = event["end"]
    if "date" in start:
        data["all_day"]    = True
        data["start_date"] = start["date"]
        data["end_date"]   = end["date"]
        data["start_dt"]   = None
        data["end_dt"]     = None
    else:
        data["all_day"]  = False
        data["start_dt"] = start["dateTime"][:19]
        data["end_dt"]   = end["dateTime"][:19]
        data["start_date"] = None
        data["end_date"]   = None

    return data


def apply_update_to_event(event: dict, data: dict):
    """Apply edited data dict back onto a Google Calendar event object."""
    event["summary"]      = data["title"]
    event["colorId"]      = data["color_id"]
    event["transparency"] = "transparent" if data["status"] == "Free" else "opaque"
    event["visibility"]   = data["visibility"].lower()

    if data["location"].lower() != "no":
        event["location"] = data.get("location_address") or data["location"]
    elif "location" in event:
        del event["location"]

    event["description"] = build_description(data)

    if data["all_day"]:
        event["start"] = {"date": data["start_date"]}
        event["end"]   = {"date": data["end_date"]}
    else:
        event["start"] = {"dateTime": data["start_dt"], "timeZone": "Asia/Singapore"}
        event["end"]   = {"dateTime": data["end_dt"],   "timeZone": "Asia/Singapore"}

    if data["notifications"]:
        event["reminders"] = {
            "useDefault": False,
            "overrides":  [{"method": "popup", "minutes": m} for m in data["notifications"]],
        }
    else:
        event["reminders"] = {"useDefault": False, "overrides": []}

    return event

async def update(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_me(update):
        await update.message.reply_text("Sorry, this bot is private.")
        return ConversationHandler.END
    await update.message.reply_text("✏️ *Which date?* (ddmmyy)", parse_mode="Markdown")
    return UPDATE_DATE


async def update_date(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    try:
        d = parse_date(update.message.text)
    except ValueError:
        await update.message.reply_text("❌ Invalid format. Use *ddmmyy*", parse_mode="Markdown")
        return UPDATE_DATE

    start_dt = datetime.datetime.combine(d, datetime.time.min)
    end_dt   = datetime.datetime.combine(d, datetime.time.max)
    events   = fetch_events_in_range(start_dt, end_dt)

    if not events:
        await update.message.reply_text(f"📭 No events found on {d.strftime('%d/%m/%y')}.")
        return ConversationHandler.END

    context.user_data["update_events"] = events
    messages = format_event_list(events)
    await update.message.reply_text(
        f"📅 *Events on {d.strftime('%d/%m/%y')}:*",
        parse_mode="Markdown"
    )
    for msg in messages:
        await update.message.reply_text(msg, parse_mode="Markdown")
    await update.message.reply_text("Which event to edit? Enter the number.")
    return UPDATE_PICK


async def update_pick(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)

    events = context.user_data.get("update_events", [])
    try:
        idx   = int(update.message.text.strip()) - 1
        event = events[idx]
    except (ValueError, IndexError):
        await update.message.reply_text(f"❌ Please enter a number between 1 and {len(events)}.")
        return UPDATE_PICK

    # Store original event and convert to editable dict
    context.user_data["update_event_id"] = event["id"]
    context.user_data["update_event_raw"] = event
    context.user_data["update_data"] = event_to_data(event)
    context.user_data["update_notif_temp"] = []

    await update.message.reply_text(
        "✏️ *Which field to edit?*\n\n"
        "1. Title\n"
        "2. Date & Time\n"
        "3. Location & Travel\n"
        "4. Description\n"
        "5. Color\n"
        "6. Status\n"
        "7. Visibility\n"
        "8. Notifications",
        parse_mode="Markdown"
    )
    return UPDATE_FIELD

async def update_confirm_final(update: Update, context: ContextTypes.DEFAULT_TYPE):
    summary = format_summary(context.user_data["update_data"])
    await update.message.reply_text("📋 *Final summary before saving:*", parse_mode="Markdown")
    await update.message.reply_text(summary, parse_mode="Markdown")
    await update.message.reply_text("✅ *Confirm update?* (yes/no)", parse_mode="Markdown")
    return UPDATE_CONFIRM

async def update_field(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)

    if update.message.text.lower() == "done":
        return await update_confirm_final(update, context)
    
    choice = update.message.text.strip()
    context.user_data["update_field_choice"] = choice

    if choice == "1":
        await update.message.reply_text("📋 *New title?*", parse_mode="Markdown")
        return UPDATE_TITLE
    elif choice == "2":
        data = context.user_data["update_data"]
        if data["all_day"]:
            await update.message.reply_text("🗓 *New start date?* (ddmmyy)", parse_mode="Markdown")
        else:
            await update.message.reply_text("🗓 *New start date & time?* (ddmmyy hhmm)", parse_mode="Markdown")
        return UPDATE_DATETIME
    elif choice == "3":
        await update.message.reply_text("📍 *New location?* (postal code, place name, or 'no')", parse_mode="Markdown")
        return UPDATE_LOCATION
    elif choice == "4":
        await update.message.reply_text("📝 *New description?* (or 'no')", parse_mode="Markdown")
        return UPDATE_DESCRIPTION
    elif choice == "5":
        color_list = "\n".join(f"{k}. {v[0]}" for k, v in COLOR_MAP.items())
        await update.message.reply_text(f"🎨 *New color?*\n{color_list}", parse_mode="Markdown")
        return UPDATE_COLOR
    elif choice == "6":
        await update.message.reply_text("📌 *New status?* (Busy/Free)", parse_mode="Markdown")
        return UPDATE_STATUS
    elif choice == "7":
        await update.message.reply_text("👁 *New visibility?* (Default/Public/Private)", parse_mode="Markdown")
        return UPDATE_VISIBILITY
    elif choice == "8":
        context.user_data["update_data"]["notifications"] = []
        await update.message.reply_text(
            "🔔 *Add notifications?* (yes/no)",
            parse_mode="Markdown"
        )
        return UPDATE_NOTIF_ASK
    else:
        await update.message.reply_text("❌ Please pick a number from 1 to 8.")
        return UPDATE_FIELD


async def update_title(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    context.user_data["update_data"]["title"] = update.message.text
    return await show_update_summary(update, context)


async def update_datetime(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    data = context.user_data["update_data"]
    if data["all_day"]:
        try:
            d = parse_date(update.message.text)
            data["start_date"] = d.isoformat()
            await update.message.reply_text("🗓 *New end date?* (ddmmyy)", parse_mode="Markdown")
            context.user_data["update_awaiting_end"] = True
            return UPDATE_DATETIME
        except ValueError:
            await update.message.reply_text("❌ Invalid format. Use *ddmmyy*", parse_mode="Markdown")
            return UPDATE_DATETIME
    else:
        if not context.user_data.get("update_awaiting_end_time"):
            try:
                dt = parse_datetime(update.message.text)
                data["start_dt"] = dt.strftime("%Y-%m-%dT%H:%M:%S")
                context.user_data["update_start_dt_obj"] = dt
                await update.message.reply_text("⏰ *New end time?* (hhmm)", parse_mode="Markdown")
                context.user_data["update_awaiting_end_time"] = True
                return UPDATE_DATETIME
            except ValueError:
                await update.message.reply_text("❌ Invalid format. Use *ddmmyy hhmm*", parse_mode="Markdown")
                return UPDATE_DATETIME
        else:
            try:
                t      = datetime.datetime.strptime(update.message.text.strip(), "%H%M").time()
                start  = context.user_data["update_start_dt_obj"]
                end_dt = datetime.datetime.combine(start.date(), t)
                data["end_dt"] = end_dt.strftime("%Y-%m-%dT%H:%M:%S")
                context.user_data.pop("update_awaiting_end_time", None)
                return await show_update_summary(update, context)
            except ValueError:
                await update.message.reply_text("❌ Invalid format. Use *hhmm*", parse_mode="Markdown")
                return UPDATE_DATETIME

    # Handle all-day end date
    if context.user_data.get("update_awaiting_end"):
        try:
            d = parse_date(update.message.text)
            data["end_date"] = (d + datetime.timedelta(days=1)).isoformat()
            context.user_data.pop("update_awaiting_end", None)
            return await show_update_summary(update, context)
        except ValueError:
            await update.message.reply_text("❌ Invalid format. Use *ddmmyy*", parse_mode="Markdown")
            return UPDATE_DATETIME


async def update_location(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    context.user_data["update_data"]["location"] = update.message.text
    if update.message.text.lower() == "no":
        context.user_data["update_data"]["travel"] = None
        return await show_update_summary(update, context)
    await update.message.reply_text("🚗 *Do you need to travel to this event?* (yes/no)", parse_mode="Markdown")
    return UPDATE_TRAVEL_ASK


async def update_travel_ask(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    ans = update.message.text.lower()
    if ans not in ["yes", "no"]:
        await update.message.reply_text("Please reply with *yes* or *no*", parse_mode="Markdown")
        return UPDATE_TRAVEL_ASK
    if ans == "no":
        context.user_data["update_data"]["travel"] = None
        return await show_update_summary(update, context)
    await update.message.reply_text("🏠 *Leaving from home?* (yes/no)", parse_mode="Markdown")
    return UPDATE_TRAVEL_FROM_HOME


async def update_travel_from_home(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    ans = update.message.text.lower()
    if ans not in ["yes", "no"]:
        await update.message.reply_text("Please reply with *yes* or *no*", parse_mode="Markdown")
        return UPDATE_TRAVEL_FROM_HOME
    context.user_data["update_travel_from_home"] = (ans == "yes")
    if ans == "no":
        await update.message.reply_text("📍 *Where are you travelling from?* (postal code or place name)", parse_mode="Markdown")
        return UPDATE_TRAVEL_ORIGIN
    await update.message.reply_text("🚌 *Transport mode?* (public/private)", parse_mode="Markdown")
    return UPDATE_TRAVEL_TRANSPORT


async def update_travel_origin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    await update.message.reply_text("🔍 Looking up origin...")
    lat, lng, address = search_location(update.message.text)
    if lat is None:
        await update.message.reply_text("❌ Couldn't find that location. Try again.")
        return UPDATE_TRAVEL_ORIGIN
    context.user_data["update_origin_lat"]     = lat
    context.user_data["update_origin_lng"]     = lng
    context.user_data["update_origin_address"] = address
    await update.message.reply_text(f"📍 Found: *{address}*", parse_mode="Markdown")
    await update.message.reply_text("🚌 *Transport mode?* (public/private)", parse_mode="Markdown")
    return UPDATE_TRAVEL_TRANSPORT


async def update_travel_transport(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    ans = update.message.text.lower()
    if ans not in ["public", "private"]:
        await update.message.reply_text("Please reply with *public* or *private*", parse_mode="Markdown")
        return UPDATE_TRAVEL_TRANSPORT

    await update.message.reply_text("🔍 Looking up event location...")
    lat, lng, address = search_location(context.user_data["update_data"]["location"])
    if lat is None:
        await update.message.reply_text("❌ Couldn't find that location.")
        return UPDATE_TRAVEL_TRANSPORT

    context.user_data["update_data"]["location_lat"]     = lat
    context.user_data["update_data"]["location_lng"]     = lng
    context.user_data["update_data"]["location_address"] = address

    travel = {
        "from_home":        context.user_data["update_travel_from_home"],
        "transport":        ans,
        "location_lat":     lat,
        "location_lng":     lng,
        "location_address": address,
    }
    if not context.user_data["update_travel_from_home"]:
        travel["origin_lat"]     = context.user_data["update_origin_lat"]
        travel["origin_lng"]     = context.user_data["update_origin_lng"]
        travel["origin_address"] = context.user_data["update_origin_address"]

    context.user_data["update_data"]["travel"] = travel
    await update.message.reply_text(f"📍 Found: *{address}*", parse_mode="Markdown")
    return await show_update_summary(update, context)


async def update_description(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    context.user_data["update_data"]["description"] = update.message.text
    return await show_update_summary(update, context)


async def update_color(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    choice = update.message.text.strip()
    if choice not in COLOR_MAP:
        await update.message.reply_text("❌ Please pick a number from 1 to 11.")
        return UPDATE_COLOR
    context.user_data["update_data"]["color_name"] = COLOR_MAP[choice][0]
    context.user_data["update_data"]["color_id"]   = COLOR_MAP[choice][1]
    return await show_update_summary(update, context)


async def update_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    ans = update.message.text.strip().capitalize()
    if ans not in ["Busy", "Free"]:
        await update.message.reply_text("Please reply with *Busy* or *Free*", parse_mode="Markdown")
        return UPDATE_STATUS
    context.user_data["update_data"]["status"] = ans
    return await show_update_summary(update, context)


async def update_visibility(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    ans = update.message.text.strip().capitalize()
    if ans not in ["Default", "Public", "Private"]:
        await update.message.reply_text("Please reply with *Default*, *Public*, or *Private*", parse_mode="Markdown")
        return UPDATE_VISIBILITY
    context.user_data["update_data"]["visibility"] = ans
    return await show_update_summary(update, context)


async def update_notif_ask(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    ans = update.message.text.lower()
    if ans not in ["yes", "no"]:
        await update.message.reply_text("Please reply with *yes* or *no*", parse_mode="Markdown")
        return UPDATE_NOTIF_ASK
    if ans == "yes":
        await update.message.reply_text(
            "🔔 Enter notifications one at a time (e.g. *30M*, *2H*, *1D*)\nType *done* when finished.",
            parse_mode="Markdown"
        )
        return UPDATE_NOTIF_INPUT
    return await show_update_summary(update, context)


async def update_notif_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    if update.message.text.lower() == "done":
        return await show_update_summary(update, context)
    minutes = parse_notification(update.message.text)
    if minutes is None:
        await update.message.reply_text("❌ Invalid format. Use *30M*, *2H*, or *1D*", parse_mode="Markdown")
        return UPDATE_NOTIF_INPUT
    context.user_data["update_data"]["notifications"].append(minutes)
    await update.message.reply_text("✅ Added! Enter another or type *done*", parse_mode="Markdown")
    return UPDATE_NOTIF_INPUT


async def show_update_summary(update: Update, context: ContextTypes.DEFAULT_TYPE):
    summary = format_summary(context.user_data["update_data"])
    await update.message.reply_text("✅ *Updated! Current event summary:*", parse_mode="Markdown")
    await update.message.reply_text(summary, parse_mode="Markdown")
    await update.message.reply_text(
        "✏️ *Edit another field or type 'done' to save:*\n\n"
        "1. Title\n"
        "2. Date & Time\n"
        "3. Location & Travel\n"
        "4. Description\n"
        "5. Color\n"
        "6. Status\n"
        "7. Visibility\n"
        "8. Notifications",
        parse_mode="Markdown"
    )
    return UPDATE_FIELD


async def update_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text.lower() == "cancel":
        return await cancel(update, context)
    ans = update.message.text.lower()
    if ans not in ["yes", "no"]:
        await update.message.reply_text("Please reply with *yes* or *no*", parse_mode="Markdown")
        return UPDATE_CONFIRM
    if ans == "no":
        await update.message.reply_text("❌ Update cancelled.")
        return ConversationHandler.END

    event_id  = context.user_data["update_event_id"]
    event_raw = context.user_data["update_event_raw"]
    data      = context.user_data["update_data"]

    try:
        service       = get_calendar_service()
        updated_event = apply_update_to_event(event_raw, data)
        result        = service.events().update(
            calendarId="primary",
            eventId=event_id,
            body=updated_event
        ).execute()

        await update.message.reply_text("✅ Event updated!")
        await update.message.reply_text(f"🔗 {result.get('htmlLink')}")

        # Reschedule travel reminders if travel exists and event is timed
        if data.get("travel") and data.get("start_dt"):
            # Cancel old jobs
            for suffix in ["_reminder", "_recheck"]:
                try:
                    _scheduler.remove_job(f"{event_id}{suffix}")
                except Exception:
                    pass
            # Schedule new ones
            event_time = datetime.datetime.fromisoformat(data["start_dt"])
            await schedule_travel_reminders(
                context.bot, event_id,
                data["title"], data["travel"],
                event_time
            )
            await update.message.reply_text("⏰ Travel reminders rescheduled!")

    except Exception as e:
        await update.message.reply_text(f"❌ Something went wrong: {str(e)}")

    return ConversationHandler.END

# ── Main ──────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    app = ApplicationBuilder().token(TOKEN).post_init(post_init).build()

    conv_handler = ConversationHandler(
        entry_points=[CommandHandler("createevent", createevent)],
        states={
            TITLE:            [MessageHandler(filters.TEXT & ~filters.COMMAND, get_title)],
            ALL_DAY:          [MessageHandler(filters.TEXT & ~filters.COMMAND, get_all_day)],
            START_DATE:       [MessageHandler(filters.TEXT & ~filters.COMMAND, get_start_date)],
            MULTI_DAY:        [MessageHandler(filters.TEXT & ~filters.COMMAND, get_multi_day)],
            END_DATE:         [MessageHandler(filters.TEXT & ~filters.COMMAND, get_end_date)],
            START_DATETIME:   [MessageHandler(filters.TEXT & ~filters.COMMAND, get_start_datetime)],
            MULTI_DAY_TIME:   [MessageHandler(filters.TEXT & ~filters.COMMAND, get_multi_day_time)],
            END_DATETIME:     [MessageHandler(filters.TEXT & ~filters.COMMAND, get_end_datetime)],
            END_TIME:         [MessageHandler(filters.TEXT & ~filters.COMMAND, get_end_time)],
            LOCATION:         [MessageHandler(filters.TEXT & ~filters.COMMAND, get_location)],
            TRAVEL_ASK:       [MessageHandler(filters.TEXT & ~filters.COMMAND, get_travel_ask)],
            TRAVEL_FROM_HOME: [MessageHandler(filters.TEXT & ~filters.COMMAND, get_travel_from_home)],
            TRAVEL_ORIGIN:    [MessageHandler(filters.TEXT & ~filters.COMMAND, get_travel_origin)],
            TRAVEL_TRANSPORT: [MessageHandler(filters.TEXT & ~filters.COMMAND, get_travel_transport)],
            DESCRIPTION:      [MessageHandler(filters.TEXT & ~filters.COMMAND, get_description)],
            COLOR:            [MessageHandler(filters.TEXT & ~filters.COMMAND, get_color)],
            STATUS:           [MessageHandler(filters.TEXT & ~filters.COMMAND, get_status)],
            VISIBILITY:       [MessageHandler(filters.TEXT & ~filters.COMMAND, get_visibility)],
            NOTIF_ASK:        [MessageHandler(filters.TEXT & ~filters.COMMAND, get_notif_ask)],
            NOTIF_INPUT:      [MessageHandler(filters.TEXT & ~filters.COMMAND, get_notif_input)],
            CONFIRM:          [MessageHandler(filters.TEXT & ~filters.COMMAND, get_confirm)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )

    sethome_handler = ConversationHandler(
        entry_points=[CommandHandler("sethome", sethome)],
        states={
            SETHOME_POSTAL: [MessageHandler(filters.TEXT & ~filters.COMMAND, get_home_postal)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )

    app.add_handler(CommandHandler("start",   start))
    app.add_handler(CommandHandler("leaving", leaving))
    app.add_handler(MessageHandler(filters.LOCATION, handle_location))
    app.add_handler(sethome_handler)
    app.add_handler(conv_handler)

    read_handler = ConversationHandler(
        entry_points=[CommandHandler("read", read)],
        states={
            READ_CHOICE: [MessageHandler(filters.TEXT & ~filters.COMMAND, read_choice)],
            READ_DAY:    [MessageHandler(filters.TEXT & ~filters.COMMAND, read_day)],
            READ_END:    [MessageHandler(filters.TEXT & ~filters.COMMAND, read_end)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )

    app.add_handler(read_handler)

    remove_handler = ConversationHandler(
        entry_points=[CommandHandler("remove", remove)],
        states={
            REMOVE_DATE:    [MessageHandler(filters.TEXT & ~filters.COMMAND, remove_date)],
            REMOVE_PICK:    [MessageHandler(filters.TEXT & ~filters.COMMAND, remove_pick)],
            REMOVE_CONFIRM: [MessageHandler(filters.TEXT & ~filters.COMMAND, remove_confirm)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )

    app.add_handler(remove_handler)

    update_handler = ConversationHandler(
        entry_points=[CommandHandler("update", update)],
        states={
            UPDATE_DATE:             [MessageHandler(filters.TEXT & ~filters.COMMAND, update_date)],
            UPDATE_PICK:             [MessageHandler(filters.TEXT & ~filters.COMMAND, update_pick)],
            UPDATE_FIELD:            [MessageHandler(filters.TEXT & ~filters.COMMAND, update_field)],
            UPDATE_TITLE:            [MessageHandler(filters.TEXT & ~filters.COMMAND, update_title)],
            UPDATE_DATETIME:         [MessageHandler(filters.TEXT & ~filters.COMMAND, update_datetime)],
            UPDATE_LOCATION:         [MessageHandler(filters.TEXT & ~filters.COMMAND, update_location)],
            UPDATE_TRAVEL_ASK:       [MessageHandler(filters.TEXT & ~filters.COMMAND, update_travel_ask)],
            UPDATE_TRAVEL_FROM_HOME: [MessageHandler(filters.TEXT & ~filters.COMMAND, update_travel_from_home)],
            UPDATE_TRAVEL_ORIGIN:    [MessageHandler(filters.TEXT & ~filters.COMMAND, update_travel_origin)],
            UPDATE_TRAVEL_TRANSPORT: [MessageHandler(filters.TEXT & ~filters.COMMAND, update_travel_transport)],
            UPDATE_DESCRIPTION:      [MessageHandler(filters.TEXT & ~filters.COMMAND, update_description)],
            UPDATE_COLOR:            [MessageHandler(filters.TEXT & ~filters.COMMAND, update_color)],
            UPDATE_STATUS:           [MessageHandler(filters.TEXT & ~filters.COMMAND, update_status)],
            UPDATE_VISIBILITY:       [MessageHandler(filters.TEXT & ~filters.COMMAND, update_visibility)],
            UPDATE_NOTIF_ASK:        [MessageHandler(filters.TEXT & ~filters.COMMAND, update_notif_ask)],
            UPDATE_NOTIF_INPUT:      [MessageHandler(filters.TEXT & ~filters.COMMAND, update_notif_input)],
            UPDATE_CONFIRM:          [MessageHandler(filters.TEXT & ~filters.COMMAND, update_confirm)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )

    app.add_handler(update_handler)

    print("Bot is running...")
    app.run_polling()