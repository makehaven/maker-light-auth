"""What makes this computer a station: its key, its saved config, and its lookups.

Nothing about a station is configured on the computer. Staff describe it on the
website (/admin/config/system/access-stations) and it pairs once with a one-time
code. After that this computer holds only two files in its state directory: the
key, and the last config the website sent, which is what the station runs on
when the website is down.

No GUI code lives here, so all of it can be tested without a display.
"""
import csv
import hashlib
import json
import os
import sys
import tempfile
from datetime import datetime
from urllib.parse import quote

import requests

VERSION = "2.0.0"
DEFAULT_WEBSITE_URL = "https://www.makehaven.org"
DEBUG = os.environ.get("MAKERAUTH_DEBUG", "") == "1"

# Seconds to wait before giving up, so an outage can't freeze the station. The
# box answers from its own copy and allows itself 2.5s to ask the website.
WEBSITE_TIMEOUT = 10
LOCAL_TIMEOUT = 5

# Some website routes have only ever been called with this User-Agent.
USER_AGENT = "curl/7.68.0"

# Outcomes of talking to the website about this station.
OK = "ok"
REVOKED = "revoked"
BAD_CODE = "bad_code"
OFFLINE = "offline"

# Outcomes of sending a problem report.
REPORT_SENT = "sent"
REPORT_SAVED = "saved"
REPORT_REJECTED = "rejected"

# The keys are the website's own: its report webform uses the tool ones as options.
TOOL_ISSUES = [
    ("broken_nonfuctional", "Broken, not working"),
    ("damaged_functional", "Damaged, but still works"),
    ("parts_missing", "Missing parts"),
    ("supplies_missing", "Out of supplies"),
]
STATION_ISSUES = [
    ("software", "Software problem"),
    ("computer", "Problem with this computer"),
    ("other", "Something else"),
]
LONGEST_NOTE = 240

# How far ahead to warn about someone else's reservation.
LOGIN_WARNING_MINUTES = 60
SESSION_WARNING_MINUTES = 30

LOG_HEADER = ["Timestamp", "Action", "First Name", "Last Name", "Permission", "Station", "Duration", "Rating", "Details"]


def state_dir():
    """The per-machine folder, created on first use and kept out of the app folder."""
    path = os.environ.get("MAKERAUTH_STATE_DIR")
    if not path:
        if sys.platform == "win32":
            base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
            path = os.path.join(base, "MakerAuth")
        else:
            base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
            path = os.path.join(base, "makerauth")
    os.makedirs(path, exist_ok=True)
    return path


def state_path(name):
    return os.path.join(state_dir(), name)


def _write_private(name, text):
    """Replace a state file in one step, so a power cut can't leave half of it."""
    fd, tmp = tempfile.mkstemp(dir=state_dir(), prefix=name + ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp, state_path(name))
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def _website_url():
    """The real website, unless setup came from a test site or a test says otherwise."""
    url = os.environ.get("MAKERAUTH_WEBSITE_URL")
    if not url:
        try:
            with open(state_path("website-url.txt"), encoding="utf-8") as handle:
                url = handle.read().strip()
        except OSError:
            pass
    return (url or DEFAULT_WEBSITE_URL).rstrip("/")


WEBSITE_URL = _website_url()


def remember_website():
    """Keep using the website this computer paired with, if it isn't the real one."""
    if WEBSITE_URL == DEFAULT_WEBSITE_URL:
        try:
            os.remove(state_path("website-url.txt"))
        except OSError:
            pass
    else:
        _write_private("website-url.txt", WEBSITE_URL)


def load_key():
    try:
        with open(state_path("station.key"), encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def save_key(key):
    _write_private("station.key", key)


def forget_key():
    try:
        os.remove(state_path("station.key"))
    except OSError:
        pass


def load_saved_config():
    """The last config the website sent, or None if there isn't a usable one."""
    try:
        with open(state_path("station-config.json"), encoding="utf-8") as handle:
            config = json.load(handle)
    except (OSError, ValueError):
        return None
    return config if isinstance(config, dict) else None


def save_config(config):
    _write_private("station-config.json", json.dumps(config))


def _headers(key=None):
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "Cache-Control": "no-cache",
        "X-Station-Version": VERSION,
    }
    if key:
        headers["X-API-Key"] = key
    return headers


def pair(code):
    """Swap a pairing code for this station's key. Returns (outcome, config)."""
    try:
        response = requests.post(
            f"{WEBSITE_URL}/api/v0/station/pair",
            json={"code": code},
            headers=_headers(),
            timeout=WEBSITE_TIMEOUT,
        )
    except requests.RequestException:
        return OFFLINE, None
    if response.status_code in (400, 403):
        return BAD_CODE, None
    try:
        body = response.json()
        key, config = body["key"], body["config"]
    except (ValueError, KeyError, TypeError):
        return OFFLINE, None
    if response.status_code != 200 or not key or not isinstance(config, dict):
        return OFFLINE, None
    save_key(key)
    save_config(config)
    return OK, config


def fetch_config(key):
    """Ask the website for this station's setup. Also its heartbeat.

    Returns (outcome, config). Only a 401 means the station is revoked; anything
    else that goes wrong is an outage, and the saved config stays in charge.
    """
    try:
        response = requests.get(
            f"{WEBSITE_URL}/api/v0/station/config",
            headers=_headers(key),
            timeout=WEBSITE_TIMEOUT,
        )
    except requests.RequestException:
        return OFFLINE, None
    if response.status_code == 401:
        return REVOKED, None
    if response.status_code != 200:
        return OFFLINE, None
    try:
        config = response.json()
    except ValueError:
        return OFFLINE, None
    if not isinstance(config, dict) or "station" not in config:
        return OFFLINE, None
    save_config(config)
    return OK, config


def permission_id(config):
    return ((config or {}).get("station") or {}).get("permission_id") or ""


def source_id(config):
    return ((config or {}).get("station") or {}).get("source_id") or ""


def local_url(config):
    return (((config or {}).get("access") or {}).get("local_url") or "").rstrip("/")


def _box_answered(response):
    """True when the box gave a real verdict, not just some HTTP response.

    A 403 or 404 is a verdict: the box has already asked the website when its
    copy can't answer, so asking again would log the same tap twice. A 200 must
    hold a list of records. Everything else (401, 400 for a badge it hasn't
    synced, 5xx, or an error page from something else on that address) means
    this source can't answer, so the website gets asked.
    """
    if response.status_code in (403, 404):
        return True
    if response.status_code != 200:
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    return isinstance(body, list)


def check_access(identifier, is_email, config, key):
    """Ask for a member's verdict: the box first, then the website.

    Returns the response that answered, or None if nothing could. The station
    stays locked on None. The key only ever goes to the website: lookups to the
    box travel over plain HTTP on the LAN, and the box doesn't want a key.
    """
    endpoint = "email" if is_email else "serial"
    path = (
        f"/api/v0/{endpoint}/{quote(identifier, safe='')}"
        f"/permission/{quote(permission_id(config), safe='')}"
    )
    params = {"source": source_id(config), "method": "MakerAuth"}

    box = local_url(config)
    if box:
        try:
            response = requests.get(box + path, params=params, headers=_headers(), timeout=LOCAL_TIMEOUT)
            if _box_answered(response):
                return response
        except requests.RequestException:
            pass

    try:
        return requests.get(WEBSITE_URL + path, params=params, headers=_headers(key), timeout=WEBSITE_TIMEOUT)
    except requests.RequestException:
        return None


def denial_reason(response):
    """The sources explain a 403 in {"error": "..."}; fall back to a generic message."""
    try:
        reason = response.json().get("error")
    except (ValueError, AttributeError):
        reason = None
    if response.status_code == 404:
        return "Denied: account not recognized. Check your email or card."
    if reason:
        return f"Denied: {reason}"
    return "Access denied."


def upcoming_reservations(config, now=None):
    """Reservations that haven't ended, with "in progress" worked out from this clock.

    The config can be many minutes old, or hours during an outage, so what it says
    about "now" is out of date. Only the start and end times can be trusted.
    """
    now = now or datetime.now().astimezone()
    kept = []
    for reservation in (config or {}).get("reservations") or []:
        current = dict(reservation)
        try:
            if datetime.fromisoformat(reservation["end"]) <= now:
                continue
            current["in_progress"] = datetime.fromisoformat(reservation["start"]) <= now
        except (KeyError, TypeError, ValueError):
            pass
        kept.append(current)
    return kept


def display_signature(config, website_up, now=None):
    """Everything the login screen draws. If this hasn't changed, don't redraw it."""
    shown = {key: value for key, value in (config or {}).items() if key not in ("server_time", "reservations")}
    shown["reservations"] = upcoming_reservations(config, now)
    shown["reservation_warning"] = reservation_warning(config, LOGIN_WARNING_MINUTES, now=now)
    shown["website_up"] = website_up
    return json.dumps(shown, sort_keys=True)


def _clock(moment):
    hour = moment.hour % 12 or 12
    return f"{hour}:{moment.minute:02d} {'AM' if moment.hour < 12 else 'PM'}"


def reservation_parts(reservation):
    """A reservation's (title, when, who) as screen text."""
    try:
        start = datetime.fromisoformat(reservation["start"])
        end = datetime.fromisoformat(reservation["end"])
        when = f"{start.strftime('%a %b')} {start.day}, {_clock(start)} to {_clock(end)}"
    except (KeyError, TypeError, ValueError):
        when = "Time unknown"
    title = reservation.get("equipment") or "Reservation"
    who = " · ".join(part for part in (reservation.get("member"), reservation.get("purpose")) if part)
    return title, when, who


IMAGE_TIMEOUT = 5


def idle_tool(config):
    """What the waiting screen says about the station's first tool, or None.

    The website sends a short description, how to get the badge, and who can
    help (first names). Older website versions send none of it, so every part
    may be missing.
    """
    equipment = (config or {}).get("equipment") or []
    if not equipment:
        return None
    item = equipment[0]
    badge = item.get("badge") or None
    if badge and not badge.get("url"):
        badge = None
    return {
        "title": item.get("title") or "",
        "summary": (item.get("summary") or "").strip(),
        "image": item.get("image") or "",
        "badge": badge,
        "helpers": [h for h in (item.get("helpers") or []) if h.get("name")],
        "slack_channel": (item.get("slack_channel") or "").lstrip("#"),
        "book_url": item.get("book_url") or "",
    }


def names_line(names):
    """["Darcy", "Ruby", "Bob"] -> "Darcy, Ruby and Bob"."""
    names = [n for n in names if n]
    if len(names) < 2:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


def tool_photo(url):
    """The tool photo's bytes, from the website or the last saved copy.

    Saved under the state folder so the screen keeps its photo in an outage.
    None when there is no photo and nothing saved.
    """
    if not url:
        return None
    name = "tool-photo-" + hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]
    try:
        response = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=IMAGE_TIMEOUT)
        response.raise_for_status()
        data = response.content
        if data:
            fd, tmp = tempfile.mkstemp(dir=state_dir(), prefix=name + ".")
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.replace(tmp, state_path(name))
            return data
    except (requests.RequestException, OSError) as error:
        print(f"Could not fetch the tool photo: {error}")
    try:
        with open(state_path(name), "rb") as handle:
            return handle.read()
    except OSError:
        return None


def status_notices(config):
    """What members should know about the tools here, as (kind, text), worst first."""
    notices = []
    for item in (config or {}).get("equipment") or []:
        status = item.get("status") or {}
        level = status.get("level") or "ok"
        if level == "ok":
            continue
        title = item.get("title") or "This tool"
        if status.get("label") == "Reported Concern":
            text = f"{title}: a problem was reported. Staff are checking it."
        else:
            text = f"{title}: {status.get('label') or 'Not fully working'}."
            note = (status.get("note") or "").strip()
            if note:
                text += " " + (note if len(note) <= LONGEST_NOTE else note[:LONGEST_NOTE].rstrip() + "...")
            back = _short_date(status.get("expected_back"))
            if back:
                text += f" Expected back {back}."
        notices.append(("bad" if level == "down" else "warn", text))
    return sorted(notices, key=lambda notice: notice[0] != "bad")


def _short_date(value):
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return ""
    return f"{moment.strftime('%b')} {moment.day}"


def issue_choices(config):
    """A station with a tool asks about the tool first, then its computer."""
    return (TOOL_ISSUES if (config or {}).get("equipment") else []) + STATION_ISSUES


def is_tool_issue(issue):
    return issue in (key for key, _label in TOOL_ISSUES)


def _post_report(report, key):
    """Returns (outcome, reason). Only a clear refusal stops it being tried again."""
    try:
        response = requests.post(
            f"{WEBSITE_URL}/api/v0/station/report",
            json=report,
            headers=_headers(key),
            timeout=WEBSITE_TIMEOUT,
        )
    except requests.RequestException:
        return REPORT_SAVED, ""
    if response.status_code == 200:
        return REPORT_SENT, ""
    if response.status_code == 400:
        try:
            return REPORT_REJECTED, response.json().get("error") or ""
        except (ValueError, AttributeError):
            return REPORT_REJECTED, ""
    return REPORT_SAVED, ""


def _load_pending_reports():
    try:
        with open(state_path("pending-reports.json"), encoding="utf-8") as handle:
            pending = json.load(handle)
    except (OSError, ValueError):
        return []
    return pending if isinstance(pending, list) else []


def submit_report(report):
    """Send a report, or keep it to send later. A member's report must not be lost."""
    outcome, reason = _post_report(report, load_key())
    if outcome == REPORT_SAVED:
        _write_private("pending-reports.json", json.dumps(_load_pending_reports() + [report]))
    return outcome, reason


def send_pending_reports():
    """Try the saved reports again, oldest first, stopping at the first that can't go."""
    pending = _load_pending_reports()
    if not pending:
        return
    key = load_key()
    while pending and _post_report(pending[0], key)[0] != REPORT_SAVED:
        pending.pop(0)
    _write_private("pending-reports.json", json.dumps(pending))


def chat_url(item):
    """A tool's chat-only page, or its tool page on a site that doesn't have one."""
    return item.get("chat_url") or item.get("url") or ""


def member_from_answer(record, config):
    """What a session keeps about the person a lookup let in.

    A guest who checked in today can sign in at a Door station (website,
    JR 12-08); the answer then names their host, for the welcome and the log.
    """
    member = {
        "first_name": record.get("first_name"),
        "last_name": record.get("last_name"),
        "permission": permission_id(config),
        "station": source_id(config),
        "uuid": record.get("uuid"),
    }
    if record.get("guest"):
        member["guest_of"] = record.get("guest_of") or ""
    return member


def welcome_text(member):
    name = " ".join(part for part in (member.get("first_name"), member.get("last_name")) if part) or "there"
    if "guest_of" in member:
        host = member["guest_of"]
        return f"Welcome, {name}, guest of {host}." if host else f"Welcome, {name} (guest)."
    return f"Welcome, {name}."


def chat_needs_login(item):
    """False when the website put a pass in the chat link (see the website's StationChatPass)."""
    return "pass=" not in (item.get("chat_url") or "")


def short_name(first_name, last_name):
    """A name as the website writes it on reservations, e.g. "Jane D."."""
    first = (first_name or "").strip()
    last = (last_name or "").strip()
    return f"{first} {last[0]}." if first and last else first


def reservation_warning(config, within_minutes, member=None, now=None):
    """Warn about the next reservation someone else holds, or None.

    "member" leaves out their own, matched on the short name a reservation shows.
    That can't tell two people with the same short name apart, and then the only
    cost is a missing warning.
    """
    now = now or datetime.now().astimezone()
    soonest = None
    for reservation in upcoming_reservations(config, now):
        if member and reservation.get("member") == member:
            continue
        try:
            start = datetime.fromisoformat(reservation["start"])
            end = datetime.fromisoformat(reservation["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if (start - now).total_seconds() > within_minutes * 60:
            continue
        if soonest is None or start < soonest[0]:
            soonest = (start, end, reservation)
    if soonest is None:
        return None
    start, end, reservation = soonest
    title = reservation.get("equipment") or "This tool"
    who = reservation.get("member")
    by = f" by {who}" if who else ""
    if start <= now:
        return f"{title} is reserved now{by}, until {_clock(end)}."
    # A short name like "Jane D." already ends the sentence.
    return f"{title} is reserved at {_clock(start)}{by}".rstrip(".") + "."


def log_event(action, user_info=None, duration="", rating="", details=""):
    """Add a line to this computer's session log. Never allowed to stop a session."""
    user_info = user_info or {}
    if action == "start" and not details and "guest_of" in user_info:
        details = f"Guest of {user_info['guest_of']}" if user_info["guest_of"] else "Guest"
    row = [
        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        action,
        user_info.get("first_name", "Unknown"),
        user_info.get("last_name", "Unknown"),
        user_info.get("permission", ""),
        user_info.get("station", ""),
        duration,
        rating,
        details,
    ]
    try:
        path = state_path("SessionLog.csv")
        is_new = not os.path.exists(path)
        with open(path, "a", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            if is_new:
                writer.writerow(LOG_HEADER)
            writer.writerow(row)
    except OSError as error:
        print(f"Could not write the session log: {error}")
