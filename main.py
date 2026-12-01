import datetime
import json
import os
import re
import time
import urllib.request

import pytz

import functions_framework
import google.auth
from google.oauth2 import service_account
from googleapiclient.discovery import build
from signalwire.rest import Client as signalwire_client

# Define the scopes needed for Google Calendar access
SCOPES = ['https://www.googleapis.com/auth/calendar.readonly']

HOLIDAYS_API_BASE = "https://canada-holidays.ca/api/v1/provinces"
HOLIDAY_API_RETRIES = 3
HOLIDAY_API_RETRY_DELAY_SEC = 10
DELAY_NOTICE = "Holiday this week — pickup may be delayed by 24h."

def load_credentials():
    """
    Loads Google Cloud credentials using Application Default Credentials (ADC).
    Falls back to a local creds.json file if available.
    """
    custom_creds = os.environ.get("SERVICE_ACCOUNT_FILE", "creds.json")
    
    # If a local custom creds file exists and GOOGLE_APPLICATION_CREDENTIALS is not set,
    # set it automatically for local testing convenience.
    if os.path.exists(custom_creds) and not os.environ.get("GOOGLE_APPLICATION_CREDENTIALS"):
        os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = custom_creds
        print(f"Local environment: Setting GOOGLE_APPLICATION_CREDENTIALS to {custom_creds}")

    try:
        # standard Google ADC loading (works natively inside GCP)
        credentials, project = google.auth.default(scopes=SCOPES)
        return credentials
    except Exception as e:
        print(f"Application Default Credentials not found or invalid: {e}")
        # Fallback to direct service account file loading
        if os.path.exists(custom_creds):
            print(f"Fallback: Loading credentials from local file '{custom_creds}'")
            return service_account.Credentials.from_service_account_file(custom_creds, scopes=SCOPES)
        raise RuntimeError(
            "Could not load Google credentials. Please configure Application Default Credentials "
            f"or place a valid '{custom_creds}' file in the root directory."
        ) from e

def build_calendar_service(credentials):
    """Builds and returns the Google Calendar API service client."""
    return build('calendar', 'v3', credentials=credentials)

def load_unit_list():
    """
    Loads the unit recipient list mapping units to phone numbers.
    Tries to load from the 'UNIT_LIST_JSON' environment variable,
    and falls back to reading a local 'units.json' file.
    """
    # 1. Try to load from UNIT_LIST_JSON environment variable
    unit_list_json = os.environ.get("UNIT_LIST_JSON")
    if unit_list_json:
        try:
            return json.loads(unit_list_json)
        except Exception as e:
            print(f"Error parsing UNIT_LIST_JSON with json.loads: {e}")
            try:
                import ast
                parsed_list = ast.literal_eval(unit_list_json)
                print("Successfully parsed UNIT_LIST_JSON using ast.literal_eval (Python dict format).")
                return parsed_list
            except Exception as e2:
                print(f"Error parsing UNIT_LIST_JSON with ast.literal_eval: {e2}")
    
    # 2. Try to load from units.json file (default or configured via UNIT_LIST_FILE)
    unit_list_file = os.environ.get("UNIT_LIST_FILE", "units.json")
    if os.path.exists(unit_list_file):
        try:
            with open(unit_list_file, 'r') as f:
                return json.load(f)
        except Exception as e:
            print(f"Error reading unit list file '{unit_list_file}': {e}")
            
    print("Warning: No unit list configured. No notifications will be sent.")
    return {}

EASTERN = pytz.timezone('US/Eastern')

def get_tomorrow_date():
    """Returns tomorrow's date in US/Eastern."""
    return datetime.datetime.now(pytz.utc).astimezone(EASTERN).date() + datetime.timedelta(days=1)

def get_tomorrow_time_range(tomorrow=None):
    """Returns RFC3339 start/end times covering tomorrow (6:00 AM to end of day, US/Eastern).

    The times carry the real Eastern UTC offset; previously they were naive Eastern
    times with a 'Z' suffix, which shifted the window by 4-5 hours.
    """
    if tomorrow is None:
        tomorrow = get_tomorrow_date()
    start = EASTERN.localize(datetime.datetime.combine(tomorrow, datetime.time(hour=6)))
    end = EASTERN.localize(datetime.datetime.combine(tomorrow, datetime.time.max))
    return start.isoformat(), end.isoformat()

def get_events_for_tomorrow(service, start, end):
    """Fetches events from the configured Google Calendar for the tomorrow time range."""
    calendar_id = os.environ.get("CALENDAR_ID")
    if not calendar_id:
        print("Error: CALENDAR_ID environment variable is not configured.")
        return []
    try:
        events_result = service.events().list(
            calendarId=calendar_id,
            timeMin=start,
            timeMax=end,
            singleEvents=True,
            orderBy='startTime'
        ).execute()
        return events_result.get('items', [])
    except Exception as e:
        print(f"Error fetching events from Google Calendar '{calendar_id}': {e}")
        return []

# Calendar events are titled "<unit> - <waste type>", e.g. "192A - Green Bin".
EVENT_SUMMARY_PATTERN = re.compile(r"^\s*(?P<unit>.+?)\s+[-\u2013\u2014]\s+(?P<type>.+?)\s*$")

def parse_pickup_event(event):
    """Parses a single "<unit> - <waste type>" event into (unit_number, garbage_type).

    Returns (None, None) if the event summary doesn't match the expected format.
    """
    summary = event.get('summary', '')
    match = EVENT_SUMMARY_PATTERN.match(summary)
    if not match:
        return None, None
    return match.group('unit'), match.group('type')

def normalize_unit_key(unit):
    """Normalizes a unit label so "192A", "192 A" and "192 Unit A" all compare equal."""
    return re.sub(r"[^0-9a-z]", "", unit.lower().replace("unit", ""))

def find_phone_numbers(unit_list, unit_number):
    """Looks up recipients for a unit, falling back to a normalized key match."""
    if unit_number in unit_list:
        return unit_list[unit_number]
    target = normalize_unit_key(unit_number)
    for key, numbers in unit_list.items():
        if normalize_unit_key(key) == target:
            return numbers
    return []

def fetch_province_holidays(province, year):
    """Fetch statutory holidays for a Canadian province and year from canada-holidays.ca.

    Retries on failure. Returns [] if all attempts fail so the reminder still goes out.
    """
    url = f"{HOLIDAYS_API_BASE}/{province}?year={year}"
    last_err = None
    for attempt in range(1, HOLIDAY_API_RETRIES + 1):
        try:
            with urllib.request.urlopen(url, timeout=10) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"non-200 status: {resp.status}")
                data = json.loads(resp.read().decode("utf-8"))
            return data.get("province", {}).get("holidays", []) or []
        except Exception as e:
            last_err = e
            print(f"Holiday API attempt {attempt}/{HOLIDAY_API_RETRIES} failed for {province} {year}: {e}")
            if attempt < HOLIDAY_API_RETRIES:
                time.sleep(HOLIDAY_API_RETRY_DELAY_SEC)
    print(f"Holiday API exhausted retries for {province} {year}: {last_err}")
    return []

def get_pickup_week_range(pickup_date):
    """Returns (Monday, Sunday) date pair for the calendar week containing pickup_date."""
    monday = pickup_date - datetime.timedelta(days=pickup_date.weekday())
    sunday = monday + datetime.timedelta(days=6)
    return monday, sunday

def holidays_in_week(holidays, week_start, week_end):
    matches = []
    for h in holidays:
        try:
            d = datetime.date.fromisoformat(h["date"])
        except (KeyError, ValueError, TypeError):
            continue
        if week_start <= d <= week_end:
            matches.append(h)
    return matches

def is_pickup_delayed(garbage_type, week_holidays):
    """Apply per-bin holiday delay rules.

    Garbage is only delayed by Dec 25 or Jan 1. Recycling and Green Bin are delayed
    by any holiday in the pickup week.
    """
    if not week_holidays:
        return False
    if "garbage" in garbage_type.lower():
        for h in week_holidays:
            try:
                d = datetime.date.fromisoformat(h["date"])
            except (KeyError, ValueError, TypeError):
                continue
            if (d.month == 12 and d.day == 25) or (d.month == 1 and d.day == 1):
                return True
        return False
    return True

# Delivery tracking: after sending, poll each message's status and resend failures.
MAX_SEND_ATTEMPTS = 3            # initial send + 2 retries
STATUS_POLL_INTERVAL_SEC = 15
STATUS_MAX_POLLS = 6             # ~90s total budget for delivery receipts
FAILED_STATUSES = {"failed", "undelivered"}
# Codes where resending won't help (invalid/landline/opted-out/blocked/filtered numbers).
# SignalWire doesn't document its codes; these follow the Twilio-compatible convention.
# Anything else (including 20001 "Unknown error") is treated as retryable.
PERMANENT_ERROR_CODES = {"21211", "21610", "21614", "30004", "30005", "30006", "30007"}

def get_signalwire_client():
    """Builds a SignalWire REST client from environment configuration."""
    config = {
        "SIGNALWIRE_PROJECT_ID": os.environ.get("SIGNALWIRE_PROJECT_ID"),
        "SIGNALWIRE_TOKEN": os.environ.get("SIGNALWIRE_TOKEN"),
        "SIGNALWIRE_SPACE_URL": os.environ.get("SIGNALWIRE_SPACE_URL"),
        "SIGNALWIRE_FROM_NUMBER": os.environ.get("SIGNALWIRE_FROM_NUMBER"),
    }
    missing = [k for k, v in config.items() if not v]
    if missing:
        raise ValueError(f"Missing required SignalWire configuration environment variables: {', '.join(missing)}")
    return signalwire_client(config["SIGNALWIRE_PROJECT_ID"], config["SIGNALWIRE_TOKEN"],
                             signalwire_space_url=config["SIGNALWIRE_SPACE_URL"])

def send_message(client, body, phone_number):
    """Sends an SMS message using SignalWire REST API and returns its SID."""
    message = client.messages.create(
        from_=os.environ.get("SIGNALWIRE_FROM_NUMBER"),
        to=phone_number,
        body=body
    )
    return message.sid

def mask_number(phone_number):
    """Hides all but the last 4 digits of a phone number for logs and responses."""
    return f"***{phone_number[-4:]}" if len(phone_number) > 4 else "***"

def _attempt_send(client, delivery):
    """Sends (or resends) one delivery, updating its tracking state in place."""
    delivery["attempts"] += 1
    delivery["error_code"] = None
    try:
        delivery["sid"] = send_message(client, delivery["body"], delivery["to"])
        delivery["status"] = "queued"
    except Exception as e:
        delivery["sid"] = None
        delivery["status"] = "send_error"
        print(f"Send attempt {delivery['attempts']} to {mask_number(delivery['to'])} raised: {e}")

def _is_done(delivery):
    return delivery["gave_up"] or delivery["status"] == "delivered"

def deliver_with_retries(client, outgoing, sleep=time.sleep):
    """Sends each (phone_number, body) pair and confirms delivery via message status.

    Polls SignalWire every STATUS_POLL_INTERVAL_SEC. Messages that end up
    failed/undelivered (or whose send call raised) are resent unless the error
    code is permanent, up to MAX_SEND_ATTEMPTS in total. Messages still in flight
    (queued/sent) when the polling budget runs out are left alone, since no
    receipt yet is not the same as a failure.
    """
    deliveries = [
        {"to": to, "body": body, "attempts": 0, "sid": None,
         "status": None, "error_code": None, "gave_up": False}
        for to, body in outgoing
    ]
    for d in deliveries:
        _attempt_send(client, d)

    for _ in range(STATUS_MAX_POLLS):
        if all(_is_done(d) for d in deliveries):
            break
        sleep(STATUS_POLL_INTERVAL_SEC)
        for d in deliveries:
            if _is_done(d):
                continue
            if d["status"] != "send_error":
                try:
                    msg = client.messages(d["sid"]).fetch()
                except Exception as e:
                    print(f"Status check for {d['sid']} failed: {e}")
                    continue
                d["status"] = msg.status
                d["error_code"] = str(msg.error_code) if msg.error_code is not None else None
                if d["status"] not in FAILED_STATUSES:
                    continue
                print(f"Message {d['sid']} to {mask_number(d['to'])} {d['status']} "
                      f"(error {d['error_code']}: {msg.error_message})")
            if d["error_code"] in PERMANENT_ERROR_CODES or d["attempts"] >= MAX_SEND_ATTEMPTS:
                print(f"Giving up on {mask_number(d['to'])} after {d['attempts']} attempt(s).")
                d["gave_up"] = True
                continue
            _attempt_send(client, d)

    return [
        {
            "to": mask_number(d["to"]),
            "status": d["status"],
            "gave_up": d["gave_up"],
            "attempts": d["attempts"],
            "error_code": d["error_code"],
            "sid": d["sid"],
        }
        for d in deliveries
    ]

@functions_framework.http
def main(request):
    """HTTP Cloud Function endpoint that coordinates calendar checks and sends SMS notifications."""
    calendar_id = os.environ.get("CALENDAR_ID")
    if not calendar_id:
        return "Error: CALENDAR_ID environment variable is not set.", 500
        
    try:
        credentials = load_credentials()
        service = build_calendar_service(credentials)
    except Exception as e:
        return f"Authentication Error: {e}", 500
        
    tomorrow = get_tomorrow_date()
    start, end = get_tomorrow_time_range(tomorrow)
    events = get_events_for_tomorrow(service, start, end)

    if not events:
        return "No events found for tomorrow."

    pickups = []
    for event in events:
        unit_number, garbage_type = parse_pickup_event(event)
        if unit_number and garbage_type:
            pickups.append((unit_number, garbage_type))
        else:
            print(f"Skipping event with unrecognized summary: {event.get('summary', '')!r}")

    if not pickups:
        return "No garbage pickup events found for tomorrow."

    province = os.environ.get("HOLIDAYS_PROVINCE", "ON")
    week_start, week_end = get_pickup_week_range(tomorrow)
    holidays = []
    for y in {week_start.year, week_end.year}:
        holidays.extend(fetch_province_holidays(province, y))
    week_holidays = holidays_in_week(holidays, week_start, week_end)

    unit_list = load_unit_list()
    outgoing = []
    missing_units = []

    for unit_number, garbage_type in pickups:
        message = f"Reminder {unit_number}! Waste Connections will pickup {garbage_type.lower()} tomorrow."
        if is_pickup_delayed(garbage_type, week_holidays):
            message = f"{message} {DELAY_NOTICE}"

        phone_numbers = find_phone_numbers(unit_list, unit_number)
        if not phone_numbers:
            print(f"Warning: No phone numbers configured for unit '{unit_number}'.")
            missing_units.append(unit_number)
            continue

        outgoing.extend((number, message) for number in phone_numbers)

    if not outgoing:
        return f"No phone numbers configured for unit: {', '.join(missing_units)}"

    try:
        client = get_signalwire_client()
    except ValueError as e:
        return f"Configuration Error: {e}", 500

    results = deliver_with_retries(client, outgoing)
    for r in results:
        print(f"Delivery result: {json.dumps(r)}")

    return {
        "status": "success",
        "delivered": sum(1 for r in results if r["status"] == "delivered"),
        "failed": sum(1 for r in results if r["gave_up"]),
        "pending": sum(1 for r in results if r["status"] != "delivered" and not r["gave_up"]),
        "missing_units": missing_units,
        "results": results,
    }
