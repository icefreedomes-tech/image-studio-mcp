"""Single-volume accounting. External request IDs are metadata, never local keys."""
import json
import math
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .core import MODELS

DEFAULT_LIMIT = 900
WARNING_PERCENT = 80


def estimate(model, usage):
    """Standard USD estimate before cache discounts. Never report missing data as free."""
    from . import provider_grok, provider_flux
    if model in provider_grok.MODELS:
        ticks = usage.get("cost_in_usd_ticks")
        return ticks / 10**10 if type(ticks) is int and 0 <= ticks <= 10**18 else None
    if model in provider_flux.MODELS:
        credits = usage.get("cost_credits")
        if type(credits) in (int, float) and 0 <= credits <= 10**9 and math.isfinite(credits):
            return credits * 0.01
        return None
    details = usage.get("input_tokens_details") or {}
    if model not in MODELS or not isinstance(details, dict) or not {"text_tokens", "image_tokens"} <= details.keys():
        return None
    if any(type(v) is not int or not 0 <= v <= 10**18 for v in (details.get("text_tokens"), details.get("image_tokens"), usage.get("output_tokens"))):
        return None
    if "svg_usage" in usage:
        return None  # separate author model cost is not covered by image-token rates
    inputs = details["text_tokens"] + details["image_tokens"]
    for key, expected in (("input_tokens", inputs), ("total_tokens", inputs + usage["output_tokens"])):
        if key in usage and (type(usage[key]) is not int or usage[key] != expected):
            return None
    if "output_tokens_details" in usage:
        output_details = usage["output_tokens_details"]
        if (not isinstance(output_details, dict) or type(output_details.get("text_tokens")) is not int
                or type(output_details.get("image_tokens")) is not int or output_details["text_tokens"] != 0
                or output_details["image_tokens"] != usage["output_tokens"]):
            return None  # cannot apply the image-output rate to unknown/non-image tokens
    return (5 * details["text_tokens"] + 8 * details["image_tokens"] + 30 * usage["output_tokens"]) / 1e6


def month():
    return datetime.now(timezone.utc).strftime("%Y-%m")


class Ledger:
    def __init__(self, root: Path, limit: int):
        root.mkdir(parents=True, exist_ok=True)
        self.path = root / "activity.sqlite3"
        self.limit = limit
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS projects (
                    name TEXT CONSTRAINT pk_projects PRIMARY KEY NOT NULL);
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER CONSTRAINT pk_events PRIMARY KEY,
                    project TEXT NOT NULL, created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    units INTEGER NOT NULL CONSTRAINT ck_events_units CHECK(units >= 0),
                    status TEXT NOT NULL, settings TEXT NOT NULL,
                    result TEXT NOT NULL DEFAULT '{}', cost REAL,
                    CONSTRAINT fk_events_project FOREIGN KEY(project) REFERENCES projects(name) ON DELETE RESTRICT);
                CREATE INDEX IF NOT EXISTS ix_events_project ON events(project, id);
                CREATE INDEX IF NOT EXISTS ix_events_created ON events(created);
                CREATE TABLE IF NOT EXISTS files (
                    name TEXT CONSTRAINT pk_files PRIMARY KEY NOT NULL, event INTEGER NOT NULL,
                    CONSTRAINT fk_files_event FOREIGN KEY(event) REFERENCES events(id) ON DELETE RESTRICT);
                CREATE INDEX IF NOT EXISTS ix_files_event ON files(event);
            """)

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=10)
        try:
            db.execute("PRAGMA foreign_keys = ON")
            db.row_factory = sqlite3.Row
            with db:
                yield db
        finally:
            db.close()

    def used(self, db):
        return db.execute("SELECT coalesce(sum(units),0) FROM events WHERE created LIKE ?", (month()+"%",)).fetchone()[0]

    def reserve(self, project, units, settings):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            used = self.used(db)
            if units and used + units > self.limit:
                raise ValueError(f"monthly limit reached: {used} of {self.limit}, requested {units}")
            db.execute("INSERT OR IGNORE INTO projects VALUES (?)", (project,))
            row = db.execute("INSERT INTO events(project,units,status,settings) VALUES (?,?,'started',?)",
                             (project, units, json.dumps(settings)))
            return row.lastrowid, used * 100 < self.limit * WARNING_PERCENT <= (used + units) * 100

    def finish(self, event, result, names=(), cost=None, status="done"):
        with self.db() as db:
            db.execute("UPDATE events SET status=?, result=?, cost=? WHERE id=?",
                       (status, json.dumps(result), cost, event))
            db.executemany("INSERT INTO files VALUES (?,?)", [(name, event) for name in names])

    def import_originals(self, folder, pattern):
        """One-time import. Historical failed attempts cannot be reconstructed."""
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("PRAGMA user_version").fetchone()[0]:
                return
            db.execute("INSERT OR IGNORE INTO projects VALUES ('default')")
            for path in folder.glob("*"):
                if not pattern.fullmatch(path.name) or path.suffix == ".jpg" or not path.is_file():
                    continue
                created = datetime.strptime(path.name[:8], "%Y%m%d").isoformat(" ")
                event = db.execute("""INSERT INTO events(project,created,units,status,settings,result)
                    VALUES ('default',?,1,'imported','{}',?)""", (created, json.dumps({"images": [path.name]})))
                db.execute("INSERT INTO files VALUES (?,?)", (path.name, event.lastrowid))
            db.execute("PRAGMA user_version=1")

    def info(self, project, name, preview=False):
        with self.db() as db:
            condition = "name GLOB ?" if preview else "name=?"
            row = db.execute("SELECT settings,result FROM events JOIN files ON event=id WHERE project=? AND " + condition,
                             (project, name + ".*" if preview else name)).fetchone()
            return {k: json.loads(row[k]) for k in row.keys()} if row else None

    def file_project(self, name):
        with self.db() as db:
            if name.endswith(".jpg"):
                condition, value = "name GLOB ?", name[:-4] + ".*"
            else:
                condition, value = "name=?", name
            row = db.execute("SELECT project FROM events JOIN files ON event=id WHERE " + condition, (value,)).fetchone()
            return row[0] if row else None

    def recover(self):
        with self.db() as db:
            db.execute("UPDATE events SET status='interrupted' WHERE status='started'")

    def forget(self, project, name):
        with self.db() as db:
            db.execute("DELETE FROM files WHERE name=? AND event IN (SELECT id FROM events WHERE project=?)",
                       (name, project))

    def budget(self):
        with self.db() as db:
            used = self.used(db)
        return dict(month=month(), used=used, limit=self.limit, remaining=max(0, self.limit-used))

    def usage(self, project):
        # One grouped SELECT gives a single SQLite snapshot. Derive totals from
        # those same rows so concurrent reservation/settlement cannot skew them.
        with self.db() as db:
            grouped = db.execute("""
                SELECT coalesce(json_extract(settings,'$.provider'),'openai') provider,
                       count(*) calls, coalesce(sum(units),0) attempted_images,
                       coalesce(sum(cost),0) estimated_usd, count(*)-count(cost) unpriced_calls
                FROM events WHERE units>0 AND created LIKE ? AND project=? GROUP BY provider
                """, (month()+"%", project)).fetchall()
        by_provider = {record["provider"]: {key: record[key] for key in record.keys() if key != "provider"}
                       for record in grouped}
        totals = {key: sum(group[key] for group in by_provider.values())
                  for key in ("calls", "attempted_images", "estimated_usd", "unpriced_calls")}
        if totals["calls"] and totals["calls"] == totals["unpriced_calls"]:
            totals["estimated_usd"] = None
        for group in by_provider.values():
            if group["calls"] == group["unpriced_calls"]:
                group["estimated_usd"] = None
        totals["by_provider"] = by_provider
        return totals

    def history(self, project, limit, offset):
        with self.db() as db:
            rows = db.execute("""SELECT id,created,settings,status,result,cost FROM events
                WHERE project=? ORDER BY id DESC LIMIT ? OFFSET ?""", (project, min(50,max(1,limit)), max(0,offset)))
            return [dict(id=r[0], created=r[1], settings=json.loads(r[2]), status=r[3],
                         result=json.loads(r[4]), estimated_usd=r[5]) for r in rows]

    def files(self, project):
        with self.db() as db:
            return [r[0] for r in db.execute("SELECT name FROM files JOIN events ON event=id WHERE project=?", (project,))]
