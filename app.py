"""Calendar backend. stdlib only: python3 app.py  (serves :8000, db in calendar.db)

POST /meetings  {title, description, start, end, organizer, attendees:[user_id]}
    -> {id, conflicts: {user_id: [overlapping meetings]}}   (meeting is created regardless)
GET  /users/<id>/meetings?date=YYYY-MM-DD -> that user's meetings overlapping the day (UTC)
start/end are epoch seconds.
"""
import json, sqlite3, sys
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

SCHEMA = """
CREATE TABLE IF NOT EXISTS meetings(
  id INTEGER PRIMARY KEY, title TEXT NOT NULL, description TEXT DEFAULT '',
  start INTEGER NOT NULL, end INTEGER NOT NULL, organizer TEXT NOT NULL,
  CHECK (end > start));
CREATE TABLE IF NOT EXISTS meeting_users(
  meeting_id INTEGER NOT NULL REFERENCES meetings(id), user_id TEXT NOT NULL,
  PRIMARY KEY (user_id, meeting_id));  -- user-first: "my meetings" is an index range scan
CREATE INDEX IF NOT EXISTS meetings_start ON meetings(start, end);
"""
# Overlap = a.start < b.end AND a.end > b.start. Checking only "starts at the proposed
# start" misses meetings that began earlier or start mid-slot.
OVERLAP = """SELECT mu.user_id, m.id, m.title, m.start, m.end FROM meetings m
  JOIN meeting_users mu ON mu.meeting_id = m.id
  WHERE m.start < ? AND m.end > ?"""  # params: (new_end, new_start)


def connect(path):
    db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


def create_meeting(db, d):
    users = sorted({d["organizer"], *d.get("attendees", [])})
    if not isinstance(d["start"], int) or not isinstance(d["end"], int) or d["end"] <= d["start"]:
        raise ValueError("start/end must be epoch ints with end > start")
    db.execute("BEGIN IMMEDIATE")  # serialises writers so conflict check + insert is atomic
    try:
        q = OVERLAP + " AND mu.user_id IN (%s)" % ",".join("?" * len(users))
        conflicts = {}
        for r in db.execute(q, [d["end"], d["start"], *users]):
            conflicts.setdefault(r["user_id"], []).append(
                {k: r[k] for k in ("id", "title", "start", "end")})
        mid = db.execute("INSERT INTO meetings(title,description,start,end,organizer) VALUES(?,?,?,?,?)",
                         (d["title"], d.get("description", ""), d["start"], d["end"], d["organizer"])).lastrowid
        db.executemany("INSERT INTO meeting_users VALUES(?,?)", [(mid, u) for u in users])
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise
    return {"id": mid, "conflicts": conflicts}


def day_meetings(db, user, date):
    s = int(datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())
    rows = db.execute("""SELECT m.* FROM meetings m JOIN meeting_users mu ON mu.meeting_id = m.id
        WHERE mu.user_id = ? AND m.start < ? AND m.end > ? ORDER BY m.start""",
                      (user, s + 86400, s))
    return [dict(r) for r in rows]


def handler(db):
    class H(BaseHTTPRequestHandler):
        def send(self, code, body):
            b = json.dumps(body).encode()
            self.send_response(code); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

        def do_POST(self):
            try:
                if urlparse(self.path).path != "/meetings":
                    return self.send(404, {"error": "not found"})
                d = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                self.send(201, create_meeting(db, d))
            except (ValueError, KeyError, TypeError) as e:  # bad input
                self.send(400, {"error": f"{type(e).__name__}: {e}"})

        def do_GET(self):
            u = urlparse(self.path); p = u.path.strip("/").split("/")
            if len(p) == 3 and p[0] == "users" and p[2] == "meetings":
                try:
                    return self.send(200, day_meetings(db, p[1], parse_qs(u.query)["date"][0]))
                except (KeyError, ValueError):
                    return self.send(400, {"error": "date=YYYY-MM-DD required"})
            self.send(404, {"error": "not found"})
    return H


def demo():
    db = connect(":memory:")
    day = int(datetime(2026, 11, 21, tzinfo=timezone.utc).timestamp()); h = 3600
    a = create_meeting(db, {"title": "A", "start": day + 9*h, "end": day + 10*h,
                            "organizer": "alice", "attendees": ["bob"]})
    assert a["conflicts"] == {}
    # starts mid-way through A, not at A's start: the naive check would miss this
    b = create_meeting(db, {"title": "B", "start": day + 9*h + 1800, "end": day + 11*h,
                            "organizer": "carol", "attendees": ["bob"]})
    assert list(b["conflicts"]) == ["bob"], b
    # back-to-back is not a conflict
    assert create_meeting(db, {"title": "C", "start": day + 10*h, "end": day + 11*h,
                               "organizer": "alice"})["conflicts"] == {}
    # meeting spanning midnight shows on both days
    create_meeting(db, {"title": "late", "start": day - h, "end": day + h, "organizer": "dave"})
    assert [m["title"] for m in day_meetings(db, "dave", "2026-11-21")] == ["late"]
    assert [m["title"] for m in day_meetings(db, "dave", "2026-11-20")] == ["late"]
    assert [m["title"] for m in day_meetings(db, "bob", "2026-11-21")] == ["A", "B"]
    assert day_meetings(db, "bob", "2026-11-22") == []
    print("ok")


if __name__ == "__main__":
    if sys.argv[1:] == ["test"]:
        demo()
    else:
        ThreadingHTTPServer(("", 8000), handler(connect("calendar.db"))).serve_forever()
