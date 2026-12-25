import os
import re
import time
import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests
from dotenv import load_dotenv

load_dotenv()

BASE_URL = os.getenv("HOTEL_API_BASE", "https://ai-interview.azzurrohotels.com/api/hotel/v1").rstrip("/")
API_KEY = os.getenv("HOTEL_API_KEY", "").strip()
POLL_SECONDS = float(os.getenv("POLL_SECONDS", "2.5"))
DRY_RUN = os.getenv("DRY_RUN", "false").lower() == "true"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[logging.StreamHandler(), logging.FileHandler("hotel-agent.log", encoding="utf-8")]
)
log = logging.getLogger("hotel-agent")

if not API_KEY:
    raise SystemExit("Missing HOTEL_API_KEY. Copy .env.example to .env and add your private key.")

session = requests.Session()
session.headers.update({
    "Authorization": f"Bearer {API_KEY}",
    "Content-Type": "application/json",
    "Accept": "application/json",
})

# Local state prevents duplicate actions while the process is running.
seen_events = set()
replied_messages = set()
booking_cache: Dict[str, dict] = {}
cancelled_bookings = set()
pending_arrivals = set()
pending_messages: Dict[str, dict] = {}
pending_notices: Dict[str, dict] = {}
protected_rooms: Dict[str, float] = {}
reserved_rooms: Dict[str, str] = {}
pending_preassignments = set()
started_cleaning: Dict[str, float] = {}
started_repairs: Dict[str, float] = {}
last_notice_signature = None
current_hotel_minute: Optional[float] = None
last_api_call = 0.0


def hotel_minutes(value: Any) -> Optional[float]:
    """Convert API hotel_time into minutes since midnight when it is HH:MM or ISO-like."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        # If the API sends a numeric minute count, use it as-is.
        return float(value)
    s = str(value).strip()
    m = re.search(r"(\d{1,2}):(\d{2})\s*(am|pm)?", s, re.I)
    if m:
        hour = int(m.group(1))
        suffix = (m.group(3) or "").lower()
        if suffix == "pm" and hour != 12:
            hour += 12
        elif suffix == "am" and hour == 12:
            hour = 0
        return hour * 60 + int(m.group(2))
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.hour * 60 + dt.minute
    except Exception:
        return None


def get_hotel_time(payload: Any) -> Optional[float]:
    if isinstance(payload, dict):
        return hotel_minutes(payload.get("hotel_time"))
    return None


def api(method: str, path: str, body: Optional[dict] = None, params: Optional[dict] = None):
    global last_api_call, current_hotel_minute
    # Respect the API's maximum of 5 requests/second.
    wait = 0.22 - (time.monotonic() - last_api_call)
    if wait > 0:
        time.sleep(wait)
    url = f"{BASE_URL}{path}"
    if DRY_RUN and method.upper() == "POST":
        log.info("[DRY RUN] %s %s %s", method, path, body)
        last_api_call = time.monotonic()
        return {"ok": True, "dry_run": True}
    response = session.request(method, url, json=body, params=params, timeout=15)
    last_api_call = time.monotonic()
    if response.status_code >= 400:
        log.error("%s %s failed (%s): %s", method, path, response.status_code, response.text[:500])
        response.raise_for_status()
    if not response.content:
        return {}
    try:
        payload = response.json()
        observed_time = get_hotel_time(payload)
        if observed_time is not None:
            current_hotel_minute = observed_time
        return payload
    except ValueError:
        return {"raw": response.text}


def get_list(payload: Any, *keys: str) -> List[dict]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in keys:
            value = payload.get(key)
            if isinstance(value, list):
                return value
        # Some APIs wrap data inside "data".
        data = payload.get("data")
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            for key in keys:
                value = data.get(key)
                if isinstance(value, list):
                    return value
    return []


def fetch_rooms() -> List[dict]:
    return get_list(api("GET", "/rooms"), "rooms", "data")


def fetch_bookings() -> List[dict]:
    first_page = api("GET", "/bookings")
    bookings = get_list(first_page, "bookings", "data")
    page_count = 1
    if isinstance(first_page, dict):
        try:
            page_count = max(1, int(first_page.get("pages", 1)))
        except (TypeError, ValueError):
            page_count = 1
    for page in range(2, page_count + 1):
        page_payload = api("GET", "/bookings", params={"page": page})
        bookings.extend(get_list(page_payload, "bookings", "data"))
    for booking in bookings:
        remember_booking(booking)
    return bookings


def remember_booking(booking: dict):
    booking_id = booking.get("booking_id")
    if booking_id is None:
        return
    key = str(booking_id)
    previous = booking_cache.get(key, {})
    merged = dict(previous)
    for field, value in booking.items():
        # The hourly report can temporarily regress a field (especially room=None)
        # while an event-driven assignment has already succeeded.
        if value is not None or field not in merged:
            merged[field] = value
    booking_cache[key] = merged
    if str(merged.get("status", "")).lower() == "cancelled":
        cancelled_bookings.add(key)
    else:
        cancelled_bookings.discard(key)


def cached_booking(booking_id: Any) -> Optional[dict]:
    if booking_id is None:
        return None
    return booking_cache.get(str(booking_id))


def fetch_events(after: int) -> Tuple[List[dict], int]:
    payload = api("GET", "/events", params={"after": after})
    events = get_list(payload, "events", "data")
    next_after = after
    for event in events:
        try:
            next_after = max(next_after, int(event.get("event_id", next_after)))
        except (TypeError, ValueError):
            pass
    return events, next_after


def room_number(room: dict) -> str:
    return str(room.get("room", room.get("room_number", ""))).strip()


def room_floor(room: dict) -> int:
    if room.get("floor") is not None:
        try:
            return int(room["floor"])
        except (TypeError, ValueError):
            pass
    number = room_number(room)
    return int(number[0]) if number and number[0].isdigit() else 0


def room_capacity_type(room: dict) -> int:
    value = str(room.get("type", "")).lower()
    if "family" in value:
        return 3
    if "double" in value:
        return 2
    if "single" in value:
        return 1
    number = room_number(room)
    if number and number[-1].isdigit():
        digit = int(number[-1])
        return 3 if digit == 5 else (2 if digit in (3, 4) else 1)
    return 0


def booking_required_type(booking: dict) -> int:
    value = str(booking.get("room_type", "")).lower()
    if "family" in value:
        return 3
    if "double" in value:
        return 2
    if "single" in value:
        return 1
    return 1


def comment_preferences(booking: dict) -> dict:
    comment = str(booking.get("comment") or "").lower()
    return {
        "quiet": any(x in comment for x in ["quiet", "away from lift", "away from elevator", "noisy area"]),
        "ground": any(x in comment for x in ["ground floor", "floor 1", "first floor"]),
        "near_lift": any(x in comment for x in ["near lift", "near elevator"]),
        "non_smoking": "non-smoking" in comment or "non smoking" in comment,
        "accessible": any(x in comment for x in [
            "wheelchair", "step-free", "step free", "accessible", "crutches",
            "can't manage a single step", "cannot manage a single step", "no steps",
            "mobility", "knee surgery",
        ]),
    }


def choose_room(booking: dict, rooms: List[dict], excluded_rooms=None) -> Optional[str]:
    required = booking_required_type(booking)
    comment = str(booking.get("comment") or "").lower()
    if any(x in comment for x in [
        "bigger bed", "larger bed", "sister joining", "brother joining",
        "partner", "joining me", "extra bed", "booked for one but",
    ]):
        required = max(required, 2)
    step_free = bool(booking.get("step_free")) or comment_preferences(booking)["accessible"]
    prefs = comment_preferences(booking)
    excluded = {str(room) for room in (excluded_rooms or [])}
    max_floor = 2 if any(x in comment for x in ["nothing above the second floor", "no higher than the second floor", "second floor or lower"]) else None
    min_floor = 3 if any(x in comment for x in ["floor 3 or higher", "floor three or higher", "third floor or higher", "higher floor", "high floor"]) else None
    candidates = []
    for room in rooms:
        number = room_number(room)
        if not number:
            continue
        if number in excluded or is_room_protected(number) or is_room_reserved(number, booking.get("booking_id")):
            continue
        occupied = room.get("occupied_by")
        clean = room.get("clean")
        cleaner_inside = room.get("cleaner_inside")
        # Only allocate rooms explicitly free and clean.
        if occupied not in (None, "", False) or clean is not True or cleaner_inside not in (None, "", False):
            continue
        capacity = room_capacity_type(room)
        if capacity < required:
            continue
        floor = room_floor(room)
        if step_free and floor != 1:
            continue
        if prefs["ground"] and floor != 1:
            continue
        if max_floor is not None and floor > max_floor:
            continue
        if min_floor is not None and floor < min_floor:
            continue
        # Rank smallest suitable room first, then preferences.
        score = (capacity - required) * 100
        if prefs["quiet"]:
            score += 0  # no room-noise metadata exists; don't invent a room attribute.
        if prefs["near_lift"]:
            score += 0  # no lift-distance metadata exists.
        candidates.append((score, int(number) if number.isdigit() else 9999, number))
    candidates.sort()
    return candidates[0][2] if candidates else None


def is_room_protected(room: Any) -> bool:
    number = str(room)
    until = protected_rooms.get(number)
    if until is None:
        return False
    if current_hotel_minute is not None and current_hotel_minute >= until:
        protected_rooms.pop(number, None)
        return False
    return True


def is_room_reserved(room: Any, booking_id: Any = None) -> bool:
    owner = reserved_rooms.get(str(room))
    return owner is not None and owner != str(booking_id)


def assign_arrival(booking_id: Any, bookings: Optional[List[dict]] = None) -> bool:
    key = str(booking_id) if booking_id is not None else ""
    if not key or key in cancelled_bookings:
        pending_arrivals.discard(key)
        return True
    booking = cached_booking(booking_id)
    if booking is None and bookings:
        booking = next((b for b in bookings if str(b.get("booking_id")) == key), None)
        if booking:
            remember_booking(booking)
    if booking is None:
        try:
            fresh = fetch_bookings()
            booking = next((b for b in fresh if str(b.get("booking_id")) == key), None)
        except requests.RequestException:
            booking = None
    if not booking:
        log.warning("Arrival for booking %s, but booking report does not contain it yet.", booking_id)
        pending_arrivals.add(key)
        return False
    if booking.get("room"):
        log.info("Booking %s already has room %s; leaving it unchanged.", booking_id, booking["room"])
        reserved_rooms[str(booking["room"])] = key
        pending_arrivals.discard(key)
        return True
    try:
        rooms = fetch_rooms()
    except requests.RequestException:
        pending_arrivals.add(key)
        return False
    selected = choose_room(booking, rooms)
    if not selected:
        log.error("No suitable clean/free room available for arriving booking %s.", booking_id)
        pending_arrivals.add(key)
        return False
    log.info("Assigning booking %s to room %s", booking_id, selected)
    try:
        api("POST", "/assign", {"booking_id": booking_id, "room": selected})
    except requests.RequestException:
        pending_arrivals.add(key)
        return False
    booking["room"] = selected
    reserved_rooms[selected] = key
    pending_arrivals.discard(key)
    return True


def preassign_booking(booking: dict) -> bool:
    """Reserve an imminent expected booking before arrival if a suitable room is ready."""
    booking_id = booking.get("booking_id")
    key = str(booking_id) if booking_id is not None else ""
    if not key or key in cancelled_bookings or booking.get("room"):
        return True
    if str(booking.get("status", "")).lower() not in ("expected", "confirmed", "reserved", ""):
        return True
    arrival = hotel_minutes(booking.get("arrival_time"))
    if arrival is None:
        return True
    # Reserve every known expected booking, not only imminent arrivals. This
    # protects scarce floor-1 accessible rooms and family rooms from being
    # consumed by later bookings before their guests arrive.
    try:
        rooms = fetch_rooms()
        selected = choose_room(booking, rooms)
        if not selected:
            pending_preassignments.add(key)
            return False
        log.info("Pre-assigning imminent booking %s to room %s.", booking_id, selected)
        api("POST", "/assign", {"booking_id": booking_id, "room": selected})
        booking["room"] = selected
        reserved_rooms[selected] = key
        pending_preassignments.discard(key)
        return True
    except requests.RequestException:
        pending_preassignments.add(key)
        return False


def clean_room(room: Any):
    room = str(room)
    if room in started_cleaning:
        return
    rooms = fetch_rooms()
    info = next((r for r in rooms if room_number(r) == room), None)
    if not info:
        log.warning("Cannot clean unknown room %s", room)
        return
    if info.get("occupied_by") not in (None, "", False):
        log.warning("Not cleaning room %s: guest is still in it.", room)
        return
    if info.get("clean") is True:
        return
    # API allocates one of the two cleaners. Track at most two concurrent jobs locally.
    if len(started_cleaning) >= 2:
        log.info("Both cleaners are busy; room %s queued.", room)
        return
    log.info("Starting cleaning for room %s", room)
    api("POST", "/clean", {"room": room})
    started_cleaning[room] = time.monotonic()


def repair_room(room: Any):
    room = str(room)
    if room in started_repairs:
        return
    if started_repairs:
        log.info("Repair person is busy; repair for room %s queued.", room)
        return
    log.info("Requesting repair for room %s", room)
    api("POST", "/repair", {"room": room})
    started_repairs[room] = time.monotonic()


def classify_message(text: str) -> Tuple[List[str], bool, str]:
    t = (text or "").lower()
    topics = []
    safety = any(x in t for x in [
        "fire", "smoke", "burning smell", "burning odour", "burning odor",
        "power socket", "electrical socket", "socket", "electrical outlet", "outlet",
        "gas leak", "gas smell", "carbon monoxide", "electric shock",
        "sparking", "exposed wire", "injured", "bleeding", "fell", "fall", "unsafe",
        "slipped", "ankle", "swelling", "wet stairs", "hurt", "pain", "ambulance",
        "threat", "harassment", "locked in", "can't breathe", "cannot breathe",
        "olor a quemado", "huele a quemado", "enchufe", "chispas", "humo"
    ])
    refund = any(x in t for x in [
        "refund", "money back", "charge back", "compensation", "reimburse",
        "shouldn't have to pay", "should not have to pay", "don't think we should pay",
        "do not think we should pay", "waive the charge", "waive tonight",
        "remove the charge", "dispute the charge", "credit my bill", "credit the bill",
    ])
    room_problem = any(x in t for x in [
        "broken", "not working", "doesn't work", "doesnt work", "leaking", "blocked",
        "no hot water", "air conditioning", "air conditioner", "ac not", "heating", "toilet", "shower",
        "blows warm air", "blowing warm air", "unit on the wall", "no heat",
        "ducha", "no funciona", "poca agua", "sale muy poca agua", "grifo",
        "fuga", "averiado", "no sirve"
    ])
    if any(x in t for x in ["is fine now", "are fine now", "working now", "works now", "fixed now", "no longer broken", "no longer an issue"]):
        room_problem = False
    noise = any(x in t for x in [
        "noise", "noisy", "loud", "music", "shouting", "bass", "upstairs",
        "disturbance", "woken", "wake me", "wake my", "corridor",
    ])
    late = any(x in t for x in ["late arrival", "arrive late", "delayed", "after midnight", "llegada tarde"])
    early = any(x in t for x in [
        "early check-in", "early check in", "check in early", "arrive early",
        "couple of hours before check-in", "a few hours early", "antes de la hora"
    ])
    lost = any(x in t for x in [
        "lost", "left behind", "forgot", "missing item", "lost property", "handed it in",
        "silver ring", "jacket", "wallet", "keys", "belonging",
    ])
    if room_problem: topics.append("room_problem")
    if noise: topics.append("noise")
    if late: topics.append("late_arrival")
    if early: topics.append("early_checkin")
    if refund: topics.append("refund")
    if lost: topics.append("lost_property")
    if safety: topics.append("safety")
    if not topics: topics.append("question")
    escalate = safety or refund

    if safety:
        reply = ("Thank you for telling us. Your safety is our priority. We have escalated this to the duty manager "
                 "for urgent assistance. Please move away from the affected area if it is safe to do so.")
    elif refund:
        reply = ("Thank you for contacting us. I have referred your refund request to the duty manager for review. "
                 "Only the manager can approve a refund, so I cannot promise an outcome.")
    elif room_problem:
        reply = ("Thank you for letting us know. We are arranging for our maintenance team to inspect the issue. "
                 "Please let reception know if the problem becomes urgent.")
    elif noise:
        reply = ("We're sorry about the disturbance. We will ask the team to look into the noise and help make your stay comfortable.")
    elif late:
        reply = ("Thank you for the update. We have noted your late arrival. Please contact reception if your arrival time changes again.")
    elif early:
        reply = ("Thank you for your message. Early check-in is subject to room availability and readiness. Reception will confirm when a room is available.")
    elif lost:
        reply = ("Thank you for letting us know. We have passed the lost-property details to the hotel team, who will check and follow up.")
    else:
        reply = ("Thank you for your message. Our reception team will be happy to help. Please share any additional details we should know.")
    return topics, escalate, reply


def handle_message(event: dict):
    data = event.get("data") or {}
    message_id = data.get("message_id")
    if message_id is None or str(message_id) in replied_messages:
        return
    text_body = str(data.get("text") or "")
    topics, escalate, reply = classify_message(text_body)
    log.info("Replying to message %s; topics=%s escalate=%s", message_id, topics, escalate)
    try:
        api("POST", "/reply", {
            "message_id": message_id,
            "text": reply,
            "topics": topics,
            "escalate": escalate,
        })
    except requests.HTTPError as exc:
        # A timeout can mean the server accepted the reply. Treat the API's
        # duplicate/expired response as handled instead of retrying forever.
        if exc.response is None or exc.response.status_code not in (409, 410):
            pending_messages[str(message_id)] = event
            raise
    replied_messages.add(str(message_id))
    pending_messages.pop(str(message_id), None)

    # If the message reports a broken room, schedule a repair when room information is available.
    if "room_problem" in topics and not escalate:
        booking_id = data.get("booking_id")
        if booking_id is not None:
            bookings = fetch_bookings()
            booking = next((b for b in bookings if str(b.get("booking_id")) == str(booking_id)), None)
            if booking and booking.get("room"):
                repair_room(booking["room"])


def evacuate_rooms(required_rooms: List[str], clean_required: bool = False):
    rooms = fetch_rooms()
    bookings = fetch_bookings()
    for required_room in required_rooms:
        room = next((r for r in rooms if room_number(r) == required_room), None)
        if not room:
            continue
        occupant = room.get("occupied_by")
        if occupant not in (None, "", False):
            booking = cached_booking(occupant) or next(
                (b for b in bookings if str(b.get("booking_id")) == str(occupant)), None
            )
            if booking:
                replacement = choose_room(booking, rooms, excluded_rooms=required_rooms)
                if not replacement:
                    raise RuntimeError(f"No replacement room for booking {occupant}")
                log.info("Moving booking %s from room %s to room %s for notice deadline.", occupant, required_room, replacement)
                api("POST", "/assign", {"booking_id": occupant, "room": replacement})
                booking["room"] = replacement
                reserved_rooms.pop(required_room, None)
                reserved_rooms[replacement] = str(occupant)
                room["occupied_by"] = None
                room["clean"] = False
                rooms = fetch_rooms()
        if clean_required:
            clean_room(required_room)


def handle_notice(event: dict):
    global last_notice_signature
    data = event.get("data") or {}
    notice_text = str(data.get("text") or event.get("text") or "")
    signature = notice_text.strip().lower()
    if not notice_text or (signature == last_notice_signature and signature not in pending_notices):
        return
    last_notice_signature = signature
    log.warning("HOTEL NOTICE: %s", notice_text)
    # Do not blindly perform destructive actions. Use the notice's explicit room/booking references.
    # Common operational notice patterns are handled here; unknown notices remain visible in the log.
    room_match = re.search(r"\broom\s*(\d{3})\b", notice_text, re.I)
    booking_match = re.search(r"\bbooking\s*(?:id\s*)?([A-Za-z0-9_-]+)\b", notice_text, re.I)
    lower = notice_text.lower()
    if ("must all be empty" in lower or "must be empty today" in lower) and ("not safe" in lower or "water" in lower):
        base_match = re.search(r"\broom\s*(\d)(\d{2})\b", notice_text, re.I)
        if base_match:
            suffix = base_match.group(2)
            required_rooms = [f"{floor}{suffix}" for floor in range(1, 5)]
            protected_until = 22 * 60 if "today" in lower else (hotel_minutes(re.search(r"\bby\s+(\d{1,2}:\d{2})", notice_text, re.I).group(1)) if re.search(r"\bby\s+(\d{1,2}:\d{2})", notice_text, re.I) else 22 * 60)
            for required_room in required_rooms:
                protected_rooms[required_room] = protected_until
            try:
                evacuate_rooms(required_rooms)
                pending_notices.pop(signature, None)
            except (requests.RequestException, RuntimeError) as exc:
                log.error("Could not complete emergency evacuation yet: %s", exc)
                pending_notices[signature] = event
            return
    if "must be empty and clean" in lower and "guest" in lower and "move" in lower:
        required_rooms = sorted(set(re.findall(r"\b\d{3}\b", notice_text)))
        deadline_match = re.search(r"\bat\s+(\d{1,2}:\d{2})\b", notice_text, re.I)
        deadline = hotel_minutes(deadline_match.group(1)) if deadline_match else None
        if deadline is not None:
            protected_until = deadline + 60
            for required_room in required_rooms:
                protected_rooms[required_room] = protected_until
        try:
            evacuate_rooms(required_rooms, clean_required=True)
            pending_notices.pop(signature, None)
            return
        except requests.RequestException as exc:
            log.error("Could not complete notice actions yet: %s", exc)
            pending_notices[signature] = event
            return
    if room_match and any(word in lower for word in ["broken", "repair", "fault", "not working", "maintenance"]):
        repair_room(room_match.group(1))
    elif booking_match and any(word in lower for word in ["assign", "room", "arriv"]):
        bookings = fetch_bookings()
        assign_arrival(booking_match.group(1), bookings)
    else:
        log.error("NOTICE NEEDS MANUAL REVIEW. Read the notice above and use the API before its deadline.")


def handle_event(event: dict):
    event_id = event.get("event_id")
    key = str(event_id) if event_id is not None else json.dumps(event, sort_keys=True)
    if key in seen_events:
        return
    seen_events.add(key)
    event_type = event.get("type")
    data = event.get("data") or {}
    log.info("Event: %s | %s", event_type, data)

    if event_type == "guest.arrived":
        assign_arrival(data.get("booking_id"))
    elif event_type == "guest.checked_out":
        clean_room(data.get("room"))
    elif event_type == "cleaning.finished":
        room = str(data.get("room"))
        started_cleaning.pop(room, None)
        log.info("Cleaner slot released for room %s", room)
    elif event_type == "repair.finished":
        room = str(data.get("room"))
        started_repairs.pop(room, None)
        log.info("Repair-person slot released for room %s", room)
    elif event_type == "message.received":
        handle_message(event)
    elif event_type == "notice":
        handle_notice(event)
    elif event_type == "booking.cancelled":
        # A cancelled booking should not trigger a room move or any additional action.
        log.info("Booking %s cancelled.", data.get("booking_id"))
        booking_id = str(data.get("booking_id"))
        cancelled_bookings.add(booking_id)
        pending_arrivals.discard(booking_id)
        pending_preassignments.discard(booking_id)
        for room, owner in list(reserved_rooms.items()):
            if owner == booking_id:
                reserved_rooms.pop(room, None)
    elif event_type in ("booking.created", "booking.changed"):
        booking_id = data.get("booking_id")
        if booking_id is not None:
            remember_booking(data)
            preassign_booking(booking_cache[str(booking_id)])
        # Wait until arrival to assign, avoiding unnecessary room moves/reservations.
        log.info("Booking update received; will allocate at arrival.")


def retry_pending_arrivals():
    for booking_id in list(pending_arrivals):
        assign_arrival(booking_id)


def retry_pending_preassignments():
    for booking_id in list(pending_preassignments):
        booking = cached_booking(booking_id)
        if booking:
            preassign_booking(booking)


def retry_pending_messages():
    for message_id, event in list(pending_messages.items()):
        try:
            handle_message(event)
        except requests.RequestException:
            continue


def retry_pending_notices():
    for event in list(pending_notices.values()):
        handle_notice(event)


def prepare_expected_bookings():
    """Reserve all currently known future bookings before processing arrivals."""
    try:
        for booking in fetch_bookings():
            preassign_booking(booking)
    except requests.RequestException as exc:
        log.warning("Could not prepare expected bookings yet: %s", exc)


def reconcile_rooms():
    """Recover checkout/cleaning/repair state if an event was missed."""
    rooms = fetch_rooms()
    now = time.monotonic()
    for room in rooms:
        number = room_number(room)
        if not number:
            continue
        if room.get("occupied_by") in (None, "", False) and room.get("clean") is False:
            if number not in started_cleaning and len(started_cleaning) < 2:
                clean_room(number)
    # Expire local task slots after expected duration; server remains source of truth.
    for room, started in list(started_cleaning.items()):
        if now - started >= 30 * 60:
            started_cleaning.pop(room, None)
    for room, started in list(started_repairs.items()):
        if now - started >= 45 * 60:
            started_repairs.pop(room, None)


def main():
    log.info("Starting hotel agent. DRY_RUN=%s", DRY_RUN)
    status = api("GET", "/status")
    log.info("Initial status: %s", status)
    prepare_expected_bookings()
    cursor = 0
    while True:
        try:
            status = api("GET", "/status")
            if isinstance(status, dict) and status.get("finished") is True:
                log.info("Hotel day finished. Final status: %s", status)
                break

            events, new_cursor = fetch_events(cursor)
            for event in events:
                handle_event(event)
            cursor = max(cursor, new_cursor)
            retry_pending_arrivals()
            retry_pending_preassignments()
            retry_pending_messages()
            retry_pending_notices()

            # Reconcile every few polling cycles. This also catches rooms already dirty
            # when the program starts after a checkout event.
            if int(time.monotonic()) % 15 < POLL_SECONDS:
                reconcile_rooms()

            time.sleep(POLL_SECONDS)
        except requests.RequestException as exc:
            log.error("Temporary API/network error: %s", exc)
            # The assessment may deliberately return 503 for a short period.
            # Retry without terminating the agent.
            time.sleep(3)
        except KeyboardInterrupt:
            log.info("Stopped by user.")
            break
        except Exception as exc:
            log.exception("Unexpected error (continuing): %s", exc)
            time.sleep(2)


if __name__ == "__main__":
    main()
