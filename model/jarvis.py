"""Jarvis monitoring data: the events and the inventory the Mac Mini's object monitor reports.

The Mini keeps the capture, the vision models and the image files; it phones home with one event at a time
(JarvisEvent) and a snapshot of what it currently sees (JarvisState). Timestamps are stored as naive UTC, as in
model/presence.py, and sent with a trailing Z.

The JSON shape of to_dict() keeps the keys the Jarvis dashboard already reads (time, event, message, data and
sequence for an event), so the page can move from local files to this API without a rewrite.
"""
from __init__ import db
from model.presence import to_iso_z, utc_now


class JarvisEvent(db.Model):
    """One monitor event. event_id comes from the Mini, so a retry of the same event is stored once."""
    __tablename__ = 'jarvis_events'

    id = db.Column(db.Integer, primary_key=True)  # the pagination cursor: it only grows
    _event_id = db.Column(db.String(64), unique=True, nullable=False)
    _event_type = db.Column(db.String(32), nullable=False, index=True)
    _message = db.Column(db.String(1000), nullable=False, default='')
    _occurred_at = db.Column(db.DateTime, nullable=False, index=True)
    _received_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    _run_id = db.Column(db.String(120), nullable=True)
    _device_id = db.Column(db.String(64), nullable=True)
    _data = db.Column(db.JSON, nullable=False, default=dict)

    def __init__(self, event_id, event_type, message, occurred_at, data=None, run_id=None, device_id=None,
                 received_at=None):
        self._event_id = event_id
        self._event_type = event_type
        self._message = message or ''
        self._occurred_at = occurred_at
        self._received_at = received_at or utc_now()
        self._run_id = run_id
        self._device_id = device_id
        self._data = data or {}

    @property
    def event_id(self): return self._event_id

    @property
    def event_type(self): return self._event_type

    @property
    def occurred_at(self): return self._occurred_at

    @property
    def data(self): return self._data or {}

    @property
    def run_id(self): return self._run_id

    def to_dict(self):
        return {
            'id': self.id,
            'sequence': self.id,
            'event_id': self._event_id,
            'event': self._event_type,
            'message': self._message,
            'time': to_iso_z(self._occurred_at),
            'received_at': to_iso_z(self._received_at),
            'run_id': self._run_id,
            'device_id': self._device_id,
            'data': self.data,
        }


class JarvisState(db.Model):
    """What the monitor sees now. One row, replaced by each PUT /api/jarvis/state."""
    __tablename__ = 'jarvis_state'

    id = db.Column(db.Integer, primary_key=True)
    _person_count = db.Column(db.Integer, nullable=True)
    _objects = db.Column(db.JSON, nullable=False, default=dict)
    _last_run_id = db.Column(db.String(120), nullable=True)
    _updated_at = db.Column(db.DateTime, nullable=False, default=utc_now)

    @classmethod
    def current(cls):
        return cls.query.order_by(cls.id).first()

    @classmethod
    def replace(cls, person_count, objects, last_run_id):
        """Make the given snapshot the state (the caller commits)."""
        row = cls.current()
        if row is None:
            row = cls()
            db.session.add(row)
        row._person_count = person_count
        row._objects = objects
        row._last_run_id = last_run_id
        row._updated_at = utc_now()
        return row

    def to_dict(self):
        return {
            'last_run_id': self._last_run_id,
            'person_count': self._person_count,
            'objects': self._objects or {},
            'state_available': True,
            'updated_at': to_iso_z(self._updated_at),
        }


def empty_state():
    """The answer before the Mini has reported: unavailable, not zero people."""
    return {'last_run_id': None, 'person_count': None, 'objects': {}, 'state_available': False, 'updated_at': None}
