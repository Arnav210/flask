"""The Jarvis service's rules, read from dataconfigs/jarvis.json so a fork changes data, not code.

  event_types  the event kinds the Mac Mini's object monitor may report. Anything else is refused.
  timezone     the room's zone, which decides where a day starts and ends in the occupancy summary.
  limits       the longest event_id, device_id, run_id and message (characters), the largest event data and
               state objects (bytes of JSON), the highest person count believed, how far ahead of the server a
               device clock may run (seconds) before the receive time is used, and the default and largest page.

The file is read once, at startup, and bad data stops the app there with a message naming the key.
"""
import json
import os

from model.presence_schedule import ScheduleError, check_timezone

PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dataconfigs", "jarvis.json")
LIMITS = ("event_id", "device_id", "run_id", "message", "event_data_bytes", "state_objects_bytes",
          "max_person_count", "max_future_skew_seconds", "page_default", "page_max")


def _fail(key, problem):
    raise ValueError(f"jarvis.json: {key} {problem}")


def load(path=PATH):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        _fail("the file", "must be a JSON object")
    types = data.get("event_types")
    if (not isinstance(types, list) or not types
            or not all(isinstance(t, str) and t.replace("_", "").isalpha() and t.islower() and len(t) <= 32 for t in types)
            or len(set(types)) != len(types)):
        _fail("event_types", "must be a list of distinct lowercase words (letters and underscores, up to 32)")
    try:
        check_timezone(data.get("timezone"))
    except ScheduleError as e:
        _fail("timezone", str(e))
    if not data.get("timezone"):
        _fail("timezone", "is required")
    limits = data.get("limits")
    if not isinstance(limits, dict) or set(limits) != set(LIMITS):
        _fail("limits", f"must have exactly {', '.join(LIMITS)}")
    for key, value in limits.items():
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            _fail(f"limits.{key}", "must be a whole number of at least 1")
    if limits["event_id"] > 64 or limits["device_id"] > 64 or limits["run_id"] > 120 or limits["message"] > 1000:
        _fail("limits", "exceeds what the columns hold (event_id 64, device_id 64, run_id 120, message 1000)")
    if limits["page_default"] > limits["page_max"]:
        _fail("limits.page_default", "must not exceed page_max")
    return data


RULES = load()
EVENT_TYPES = tuple(RULES["event_types"])
TIMEZONE = RULES["timezone"]
LIMIT = RULES["limits"]
