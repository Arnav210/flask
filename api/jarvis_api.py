"""
Jarvis API: the Mac Mini's object monitor reports to Flask, and the Jarvis dashboard reads from it. Under /api/jarvis.

The Mini keeps the capture, the vision models and the image files. It phones home over HTTP with the shared
X-API-Key (JARVIS_API_KEY), the same device-to-server pattern as /api/rfid/scan and /api/presence/event, but with its
own key so a Jarvis device cannot post RFID taps. The dashboard uses the normal OCS login.

    POST /api/jarvis/event       the Mini     one monitor event; 201 when new, 200 when its event_id was already stored
    PUT  /api/jarvis/state       the Mini     replace the current inventory snapshot
    GET  /api/jarvis/state       signed in    the current snapshot (state_available false until the Mini reports)
    GET  /api/jarvis/events      signed in    newest first by row id, paged with limit, before and type
    GET  /api/jarvis/occupancy   signed in    the day's observed person counts, from person_count_changed events

Event body (time and event are what the Mini's event log already calls them; occurred_at and event_type also work):
    {
      "event_id": "<unique id from the Mini>",   # a retry with the same id is stored once
      "event": "person_count_changed",           # one of event_types in model/dataconfigs/jarvis.json
      "time": "2026-10-22T19:03:11.250Z",        # ISO 8601 with Z or an offset
      "message": "People in room: 2 -> 3",       # optional
      "data": {"previous": 2, "current": 3},     # optional object; person_count_changed needs data.current
      "run_id": "2026-10-22_12-03-00",           # optional: the capture it came from
      "device_id": "mini-1"                      # optional
    }

State body: {"person_count": 3 | null, "objects": {...}, "last_run_id": "..."}.

Paging: events come back oldest first within the page, as the dashboard draws them. next_before is the id to send as
`before` for the next older page, or null when there is none. Every response is JSON, errors included ({"message": ...}).
Requests and expected results: api/jarvis.http.
"""
import hmac
import json
import os
from datetime import date, datetime, time, timedelta, timezone
from functools import wraps
from zoneinfo import ZoneInfo

from flask import Blueprint, current_app, jsonify, request
from flask_restful import Api, Resource
from sqlalchemy.exc import IntegrityError
from werkzeug.exceptions import HTTPException

from __init__ import db
from api.authorize import token_required
from api.request_body import json_object
from model.jarvis import JarvisEvent, JarvisState, empty_state
from model.jarvis_rules import EVENT_TYPES, LIMIT, TIMEZONE
from model.presence import utc_now

jarvis_api = Blueprint('jarvis_api', __name__, url_prefix='/api/jarvis')
api = Api(jarvis_api)

COUNT_EVENT = "person_count_changed"


class JarvisError(Exception):
    def __init__(self, message, status_code=400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def json_errors(func):
    """Every failure inside a Jarvis endpoint becomes a JSON body, never an HTML error page. Flask's own answers
    (json_object's 400 for a body that is not a JSON object) keep their status, so they are raised on."""
    @wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except JarvisError as e:
            db.session.rollback()
            return {"message": e.message}, e.status_code
        except HTTPException:
            db.session.rollback()
            raise
        except Exception as e:  # noqa: BLE001 - last resort, logged with the traceback
            db.session.rollback()
            current_app.logger.exception("jarvis API error")
            return {"message": "Server error in the Jarvis API", "error": type(e).__name__}, 500
    return wrapper


class JarvisResource(Resource):
    method_decorators = [json_errors]


def require_device_api_key(func):
    """The key is read when the request arrives, so the server can be given it without a code change."""
    @wraps(func)
    def wrapper(*args, **kwargs):
        key = os.environ.get("JARVIS_API_KEY", "")
        if not key:  # no key set means no device may report: refused like a wrong key, never a 500
            current_app.logger.warning("JARVIS_API_KEY is not set, so a Jarvis device request was refused")
            return {"message": "Invalid or missing API key"}, 401
        sent = request.headers.get("X-API-Key", "")
        if not hmac.compare_digest(sent.encode(), key.encode()):
            return {"message": "Invalid or missing API key"}, 401
        return func(*args, **kwargs)
    return wrapper


# ---------------------------------------------------------------- validation

def text_field(data, key, limit, required=False):
    value = data.get(key)
    if value is None or value == "":
        if required:
            raise JarvisError(f"{key} required (max {limit} characters)")
        return None
    if not isinstance(value, str) or len(value.strip()) == 0 or len(value) > limit:
        raise JarvisError(f"{key} must be text of at most {limit} characters")
    return value.strip()


def json_size(value):
    return len(json.dumps(value, separators=(",", ":")).encode("utf-8"))


def count_value(value, key):
    """A person count: a whole number from 0 up to the limit (a bool is not a number here)."""
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= LIMIT["max_person_count"]:
        raise JarvisError(f"{key} must be a whole number from 0 to {LIMIT['max_person_count']}")
    return value


def parse_time(value, now):
    """ISO 8601 with a timezone -> naive UTC. A naive time is refused (no way to know the zone). A device clock
    running ahead of the server by more than the limit is wrong, so the server's receive time is used."""
    if not isinstance(value, str) or not value:
        raise JarvisError("time required (ISO 8601 with Z or an offset)")
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise JarvisError(f"time is not ISO 8601: {value!r}")
    if stamp.tzinfo is None:
        raise JarvisError("time must include a timezone (Z or an offset)")
    stamp = stamp.astimezone(timezone.utc).replace(tzinfo=None)
    if stamp > now + timedelta(seconds=LIMIT["max_future_skew_seconds"]):
        return now
    return stamp


def int_arg(name, default=None, low=1, high=None):
    raw = request.args.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        raise JarvisError(f"{name} must be a whole number")
    if value < low or (high is not None and value > high):
        raise JarvisError(f"{name} must be between {low} and {high}" if high else f"{name} must be at least {low}")
    return value


def event_from_body(data):
    now = utc_now()
    event_id = text_field(data, "event_id", LIMIT["event_id"], required=True)
    event_type = data.get("event", data.get("event_type"))
    if event_type not in EVENT_TYPES:
        raise JarvisError(f"event must be one of: {', '.join(EVENT_TYPES)}")
    occurred_at = parse_time(data.get("time", data.get("occurred_at")), now)
    payload = data.get("data", {})
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise JarvisError("data must be an object")
    if json_size(payload) > LIMIT["event_data_bytes"]:
        raise JarvisError(f"data is over {LIMIT['event_data_bytes']} bytes")
    if event_type == COUNT_EVENT:
        count_value(payload.get("current"), "data.current")
    return JarvisEvent(
        event_id=event_id, event_type=event_type,
        message=text_field(data, "message", LIMIT["message"]) or "",
        occurred_at=occurred_at, data=payload,
        run_id=text_field(data, "run_id", LIMIT["run_id"]),
        device_id=text_field(data, "device_id", LIMIT["device_id"]),
        received_at=now)


# ---------------------------------------------------------------- occupancy

def room_day(value):
    zone = ZoneInfo(TIMEZONE)
    today = datetime.now(zone).date()
    if not value:
        return zone, today, today
    try:
        day = date.fromisoformat(value)
        if day.isoformat() != value:
            raise ValueError
    except ValueError:
        raise JarvisError("Choose a valid date in YYYY-MM-DD format")
    return zone, day, today


def observation(event, zone):
    """One person_count_changed event as a point on the day's chart, or None when its count is unusable."""
    current = event.data.get("current")
    if not isinstance(current, int) or isinstance(current, bool) or current < 0:
        return None
    local = event.occurred_at.replace(tzinfo=timezone.utc).astimezone(zone)
    return {"time": local.isoformat(), "count": current,
            "hour": local.hour + local.minute / 60 + local.second / 3600,
            "source": "monitor event", "run_id": event.run_id}


class JarvisAPI:
    class _Event(JarvisResource):
        @require_device_api_key
        def post(self):
            """The Mini reports one event. A repeated event_id is not stored twice: 200 with the stored event."""
            data = json_object()
            event_id = text_field(data, "event_id", LIMIT["event_id"], required=True)
            existing = JarvisEvent.query.filter_by(_event_id=event_id).first()
            if existing:
                return existing.to_dict(), 200
            event = event_from_body(data)
            db.session.add(event)
            try:
                db.session.commit()
            except IntegrityError:  # the same event_id arrived on another request at the same moment
                db.session.rollback()
                existing = JarvisEvent.query.filter_by(_event_id=event_id).first()
                if existing:
                    return existing.to_dict(), 200
                raise
            return event.to_dict(), 201

    class _Events(JarvisResource):
        @token_required()
        def get(self):
            """The newest page of events before the cursor: limit, before (an event id), type."""
            limit = int_arg("limit", LIMIT["page_default"], 1, LIMIT["page_max"])
            before = int_arg("before")
            event_type = request.args.get("type") or None
            if event_type is not None and event_type not in EVENT_TYPES:
                raise JarvisError(f"type must be one of: {', '.join(EVENT_TYPES)}")
            query = JarvisEvent.query
            if event_type:
                query = query.filter(JarvisEvent._event_type == event_type)
            total = query.count()
            if before is not None:
                query = query.filter(JarvisEvent.id < before)
            rows = query.order_by(JarvisEvent.id.desc()).limit(limit + 1).all()
            has_more = len(rows) > limit
            events = [row.to_dict() for row in reversed(rows[:limit])]
            return {"recent_events": events, "total_events": total, "has_more": has_more,
                    "next_before": events[0]["id"] if events and has_more else None}

    class _State(JarvisResource):
        @token_required()
        def get(self):
            row = JarvisState.current()
            return row.to_dict() if row else empty_state()

        @require_device_api_key
        def put(self):
            """The Mini replaces the snapshot: {person_count, objects, last_run_id}."""
            data = json_object()
            count = data.get("person_count")
            if count is not None:
                count = count_value(count, "person_count")
            objects = data.get("objects", {})
            if not isinstance(objects, dict):
                raise JarvisError("objects must be an object")
            if json_size(objects) > LIMIT["state_objects_bytes"]:
                raise JarvisError(f"objects is over {LIMIT['state_objects_bytes']} bytes")
            row = JarvisState.replace(count, objects, text_field(data, "last_run_id", LIMIT["run_id"]))
            db.session.commit()
            return row.to_dict()

    class _Occupancy(JarvisResource):
        @token_required()
        def get(self):
            """The day's observed counts (?day=YYYY-MM-DD, default today in the room's timezone). Hours with no
            event have no point: an old count is not carried across them."""
            zone, day, today = room_day(request.args.get("day"))
            start = datetime.combine(day, time.min, zone)
            end = datetime.combine(day + timedelta(days=1), time.min, zone)
            start_utc = start.astimezone(timezone.utc).replace(tzinfo=None)
            end_utc = end.astimezone(timezone.utc).replace(tzinfo=None)
            rows = (JarvisEvent.query.filter(JarvisEvent._event_type == COUNT_EVENT)
                    .order_by(JarvisEvent._occurred_at, JarvisEvent.id).all())
            warnings = []
            points, latest = [], None
            for row in rows:
                point = observation(row, zone)
                if point is None:
                    continue
                latest = point
                if start_utc <= row.occurred_at < end_utc:
                    points.append(point)
            if not rows:
                warnings.append("No count events have been reported yet.")
            return {"day": day.isoformat(), "today": today.isoformat(), "timezone": TIMEZONE,
                    "start": start.isoformat(), "end": end.isoformat(), "observations": points,
                    "peak": max((p["count"] for p in points), default=None),
                    "latest_observation": latest, "warnings": warnings}

    api.add_resource(_Event, '/event')
    api.add_resource(_Events, '/events')
    api.add_resource(_State, '/state')
    api.add_resource(_Occupancy, '/occupancy')
