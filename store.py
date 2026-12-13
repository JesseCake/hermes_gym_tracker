"""The gym log: one SQLite file shared by every profile (``<hermes root>/gym_tracker/gym.db``).

Tables
- ``exercises``: each person's own exercises: a name, a category (chest, legs, cardio...) and a kind
  (strength, bodyweight, cardio, timed, other). A merged exercise stays, pointing at the one it was
  merged into, so the merge can be undone.
- ``aliases``: every name that leads to an exercise, its own name included, by a normalised key
  ("Chest flys" and "chest fly" share the key ``chest fly``). A key leads to one exercise per person.
- ``entries``: one row per thing done: who, which exercise (none for a plain "I exercised"), the day,
  and any of weight (kg), reps, sets, distance (km), duration (s). Each keeps the exercise it was first
  filed under and the name that was used, so merges and splits can be put right later.
- ``measurements``: body weight and the like, if someone gives them.
- ``workouts``: a name for a day's workout ("Workout B", "Leg day"), if the person gives one.
- ``changes``: renames, merges, splits, deletions and workout names, each with what's needed to undo it.

Everything is per person: one person's exercises, merges and log never touch another's.
"""

from __future__ import annotations

import difflib
import json
import re
import sqlite3
import threading
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable, Optional

CATEGORIES = ("chest", "back", "legs", "shoulders", "arms", "core", "full body", "cardio", "flexibility",
              "sport", "other")
KINDS = ("strength", "bodyweight", "cardio", "timed", "other")
MEASURES = ("weight_kg", "reps", "sets", "distance_km", "duration_s")

SCHEMA = """
CREATE TABLE IF NOT EXISTS exercises (
    id INTEGER PRIMARY KEY, person TEXT NOT NULL, name TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'other', kind TEXT NOT NULL DEFAULT 'other',
    merged_into INTEGER, created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS aliases (
    person TEXT NOT NULL, key TEXT NOT NULL, exercise INTEGER NOT NULL, name TEXT NOT NULL,
    PRIMARY KEY (person, key));
CREATE TABLE IF NOT EXISTS entries (
    id INTEGER PRIMARY KEY, person TEXT NOT NULL, exercise INTEGER, filed_as INTEGER, name_used TEXT,
    day TEXT NOT NULL, logged TEXT NOT NULL,
    weight_kg REAL, reps INTEGER, sets INTEGER, distance_km REAL, duration_s INTEGER,
    note TEXT, said TEXT, source TEXT, logged_by TEXT, session TEXT,
    deleted INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS measurements (
    id INTEGER PRIMARY KEY, person TEXT NOT NULL, day TEXT NOT NULL, logged TEXT NOT NULL,
    kind TEXT NOT NULL, value REAL NOT NULL, unit TEXT NOT NULL, said TEXT, source TEXT,
    deleted INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS changes (
    id INTEGER PRIMARY KEY, person TEXT NOT NULL, at TEXT NOT NULL, action TEXT NOT NULL,
    summary TEXT NOT NULL, undo TEXT NOT NULL, undone INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS workouts (
    person TEXT NOT NULL, day TEXT NOT NULL, name TEXT NOT NULL, key TEXT NOT NULL,
    PRIMARY KEY (person, day));
CREATE INDEX IF NOT EXISTS entries_by_exercise ON entries (person, exercise, day);
CREATE INDEX IF NOT EXISTS entries_by_day ON entries (person, day);
CREATE INDEX IF NOT EXISTS measurements_by_kind ON measurements (person, kind, day);
"""


class GymError(Exception):
    """Something the person or the agent should hear about (an unknown name, a clash...)."""


# ── names ───────────────────────────────────────────────────────────────────

_FILLER = {"the", "a", "an", "my", "some", "on", "of", "doing", "did"}


def _singular(word: str) -> str:
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"                       # flies -> fly
    if word.endswith(("sses", "ches", "shes", "xes")):
        return word[:-2]                             # presses -> press, lunges stays below
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]                             # flys -> fly, curls -> curl
    return word


def name_key(name: str) -> str:
    """How names are compared: lowercase, singular, no punctuation or filler words.
    ``"Chest Flys"`` and ``"chest-fly"`` both give ``"chest fly"``."""
    words = re.findall(r"[a-z0-9]+", (name or "").lower().replace("&", " and "))
    return " ".join(_singular(w) for w in words if w not in _FILLER)


def workout_key(name: str) -> str:
    """How workout names are compared: "Workout B", "workout b" and "B" are one name."""
    key = name_key(name)
    short = " ".join(w for w in key.split() if w not in ("workout", "session"))
    return short or key


def tidy_name(name: str) -> str:
    """A new exercise's display name: single spaces, first letter capitalised ("leg press" -> "Leg press")."""
    name = re.sub(r"\s+", " ", (name or "").strip())
    return name[:1].upper() + name[1:]


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def today() -> date:
    return datetime.now().astimezone().date()


# ── the store ───────────────────────────────────────────────────────────────

class Store:
    """The database. Thread-safe; every profile's copy of the plugin shares one per file."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.db = sqlite3.connect(str(self.path), check_same_thread=False, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self.db.close()

    def _q(self, sql: str, args: Iterable = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self.db.execute(sql, tuple(args)).fetchall()

    def _x(self, sql: str, args: Iterable = ()) -> int:
        """Run a change (the caller commits); returns the new row's id."""
        return self.db.execute(sql, tuple(args)).lastrowid

    # ── exercises and their names ───────────────────────────────────────

    def exercise(self, person: str, exercise_id: int) -> Optional[dict]:
        rows = self._q("SELECT * FROM exercises WHERE person=? AND id=?", (person, exercise_id))
        return dict(rows[0]) if rows else None

    def exercises(self, person: str) -> list[dict]:
        """The person's exercises (merged ones left out), each with its other names and a summary of
        its log: how many entries, the last day, and the range of each measure."""
        out = []
        for row in self._q("SELECT * FROM exercises WHERE person=? AND merged_into IS NULL ORDER BY name",
                           (person,)):
            ex = dict(row)
            ex["aliases"] = [r["name"] for r in self._q(
                "SELECT name FROM aliases WHERE person=? AND exercise=? ORDER BY name", (person, ex["id"]))
                if name_key(r["name"]) != name_key(ex["name"])]
            stats = self._q(
                "SELECT COUNT(*) n, MAX(day) last, MIN(weight_kg) wmin, MAX(weight_kg) wmax, "
                "MAX(distance_km) dmax, MAX(duration_s) tmax, MAX(reps) rmax FROM entries "
                "WHERE person=? AND exercise=? AND deleted=0", (person, ex["id"]))[0]
            ex.update(entries=stats["n"], last=stats["last"], weight_min=stats["wmin"], weight_max=stats["wmax"],
                      distance_max=stats["dmax"], duration_max=stats["tmax"], reps_max=stats["rmax"])
            out.append(ex)
        return out

    def find(self, person: str, name: str, near: bool = True) -> Optional[dict]:
        """The exercise a name leads to: an exact name or alias, or (``near``) a close spelling
        ("chestfly", "chest flies"). None if nothing matches, or two match equally well."""
        key = name_key(name)
        if not key:
            return None
        rows = self._q("SELECT exercise FROM aliases WHERE person=? AND key=?", (person, key))
        if rows:
            return self.exercise(person, rows[0]["exercise"])
        if not near:
            return None
        squashed = key.replace(" ", "")
        scored = []
        for row in self._q("SELECT key, exercise FROM aliases WHERE person=?", (person,)):
            if row["key"].replace(" ", "") == squashed:
                return self.exercise(person, row["exercise"])
            ratio = difflib.SequenceMatcher(None, key, row["key"]).ratio()
            if ratio >= 0.88:
                scored.append((ratio, row["exercise"]))
        scored.sort(reverse=True)
        if scored and (len(scored) == 1 or scored[0][1] == scored[1][1] or scored[0][0] - scored[1][0] > 0.04):
            return self.exercise(person, scored[0][1])
        return None

    def owner_of_name(self, person: str, name: str) -> Optional[int]:
        """The exercise this exact name (by key) belongs to, if any."""
        rows = self._q("SELECT exercise FROM aliases WHERE person=? AND key=?", (person, name_key(name)))
        return rows[0]["exercise"] if rows else None

    def create(self, person: str, name: str, category: str = "other", kind: str = "other") -> dict:
        """A new exercise. Raises GymError if the name already leads to one."""
        name = tidy_name(name)
        if not name_key(name):
            raise GymError("an exercise needs a name")
        if self.owner_of_name(person, name):
            raise GymError(f"there's already an exercise called {name}")
        with self._lock, self.db:
            eid = self._x("INSERT INTO exercises (person, name, category, kind, created) VALUES (?,?,?,?,?)",
                          (person, name, _pick(category, CATEGORIES), _pick(kind, KINDS), now_iso()))
            self._x("INSERT INTO aliases (person, key, exercise, name) VALUES (?,?,?,?)",
                    (person, name_key(name), eid, name))
        return self.exercise(person, eid)

    def add_alias(self, person: str, exercise_id: int, name: str) -> bool:
        """Let ``name`` lead to the exercise. False if it already did; GymError if it leads elsewhere."""
        owner = self.owner_of_name(person, name)
        if owner == exercise_id:
            return False
        if owner is not None:
            other = self.exercise(person, owner)
            raise GymError(f"{name} already means {other['name'] if other else 'another exercise'}")
        if not name_key(name):
            return False
        with self._lock, self.db:
            self._x("INSERT INTO aliases (person, key, exercise, name) VALUES (?,?,?,?)",
                    (person, name_key(name), exercise_id, name.strip()))
        return True

    # ── entries ─────────────────────────────────────────────────────────

    def log(self, person: str, exercise_id: Optional[int], day: date, *, name_used: str = "",
            weight_kg: Optional[float] = None, reps: Optional[int] = None, sets: Optional[int] = None,
            distance_km: Optional[float] = None, duration_s: Optional[int] = None, note: str = "",
            said: str = "", source: str = "", logged_by: str = "", session: str = "") -> int:
        with self._lock, self.db:
            return self._x(
                "INSERT INTO entries (person, exercise, filed_as, name_used, day, logged, weight_kg, reps, sets, "
                "distance_km, duration_s, note, said, source, logged_by, session) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (person, exercise_id, exercise_id, name_used or None, day.isoformat(), now_iso(), weight_kg, reps,
                 sets, distance_km, duration_s, note or None, said or None, source or None, logged_by or None,
                 session or None))

    def entry(self, person: str, entry_id: int) -> Optional[dict]:
        rows = self._q("SELECT * FROM entries WHERE person=? AND id=?", (person, entry_id))
        return dict(rows[0]) if rows else None

    def last_entry(self, person: str) -> Optional[dict]:
        """The most recently logged entry still in the log."""
        rows = self._q("SELECT * FROM entries WHERE person=? AND deleted=0 ORDER BY id DESC LIMIT 1", (person,))
        return dict(rows[0]) if rows else None

    def update_entry(self, person: str, entry_id: int, **fields: Any) -> None:
        allowed = {"exercise", "day", "note", *MEASURES}
        sets_sql = [(k, v.isoformat() if isinstance(v, date) else v) for k, v in fields.items() if k in allowed]
        if not sets_sql:
            return
        with self._lock, self.db:
            self._x(f"UPDATE entries SET {', '.join(f'{k}=?' for k, _ in sets_sql)} WHERE person=? AND id=?",
                    [v for _, v in sets_sql] + [person, entry_id])

    def delete_entry(self, person: str, entry_id: int) -> None:
        with self._lock, self.db:
            self._x("UPDATE entries SET deleted=1 WHERE person=? AND id=?", (person, entry_id))
            self._record(person, "delete", f"deleted an entry from {self._entry_label(person, entry_id)}",
                         {"entry": entry_id})

    def entries(self, person: str, exercise_id: Optional[int] = None, since: Optional[date] = None,
                until: Optional[date] = None, any_exercise: bool = True) -> list[dict]:
        """Entries oldest first, optionally for one exercise and between two days (inclusive)."""
        sql, args = "SELECT * FROM entries WHERE person=? AND deleted=0", [person]
        if exercise_id is not None:
            sql, args = sql + " AND exercise=?", args + [exercise_id]
        elif not any_exercise:
            sql += " AND exercise IS NOT NULL"
        if since:
            sql, args = sql + " AND day>=?", args + [since.isoformat()]
        if until:
            sql, args = sql + " AND day<=?", args + [until.isoformat()]
        return [dict(r) for r in self._q(sql + " ORDER BY day, id", args)]

    def days(self, person: str, since: Optional[date] = None, until: Optional[date] = None) -> list[str]:
        """The days with anything logged (an exercise, or just "I exercised"), oldest first."""
        return sorted({e["day"] for e in self.entries(person, since=since, until=until)})

    # ── workout names ───────────────────────────────────────────────────

    def workout_name(self, person: str, day: str) -> Optional[str]:
        rows = self._q("SELECT name FROM workouts WHERE person=? AND day=?", (person, day))
        return rows[0]["name"] if rows else None

    def name_workout(self, person: str, day: date, name: str) -> Optional[str]:
        """Name a day's workout; returns the name it had before, if any."""
        name = " ".join(w.upper() if len(w) == 1 else w for w in tidy_name(name).split(" "))   # "Workout B"
        if not workout_key(name):
            raise GymError("a workout needs a name")
        # A name used before keeps its first spelling ("workout b" and "B" both become "Workout B").
        earlier = self._q("SELECT name FROM workouts WHERE person=? AND key=? ORDER BY day LIMIT 1",
                          (person, workout_key(name)))
        name = earlier[0]["name"] if earlier else name
        old = self.workout_name(person, day.isoformat())
        with self._lock, self.db:
            self.db.execute("INSERT OR REPLACE INTO workouts (person, day, name, key) VALUES (?,?,?,?)",
                            (person, day.isoformat(), name, workout_key(name)))
            self._record(person, "workout", f"named the workout on {day.isoformat()} {name}",
                         {"day": day.isoformat(), "old": old})
        return old

    def days_named(self, person: str, name: str) -> list[str]:
        """The days whose workout has this name, oldest first."""
        return [r["day"] for r in self._q("SELECT day FROM workouts WHERE person=? AND key=? ORDER BY day",
                                          (person, workout_key(name)))]

    def workout_names(self, person: str) -> list[str]:
        return [r["name"] for r in self._q("SELECT name, MAX(day) d FROM workouts WHERE person=? GROUP BY key "
                                           "ORDER BY d DESC", (person,))]

    # ── measurements ────────────────────────────────────────────────────

    def measure(self, person: str, kind: str, value: float, unit: str, day: date, said: str = "",
                source: str = "") -> int:
        with self._lock, self.db:
            return self._x("INSERT INTO measurements (person, day, logged, kind, value, unit, said, source) "
                           "VALUES (?,?,?,?,?,?,?,?)", (person, day.isoformat(), now_iso(), kind.strip().lower(),
                                                        value, unit, said or None, source or None))

    def measurements(self, person: str, kind: Optional[str] = None, since: Optional[date] = None) -> list[dict]:
        sql, args = "SELECT * FROM measurements WHERE person=? AND deleted=0", [person]
        if kind:
            sql, args = sql + " AND kind=?", args + [kind.strip().lower()]
        if since:
            sql, args = sql + " AND day>=?", args + [since.isoformat()]
        return [dict(r) for r in self._q(sql + " ORDER BY day, id", args)]

    # ── renames, merges, splits, with undo ──────────────────────────────

    def rename(self, person: str, exercise_id: int, new_name: str) -> str:
        """Give an exercise a new name; the old one stays as an alias so it keeps working."""
        ex = self._need(person, exercise_id)
        new_name = tidy_name(new_name)
        owner = self.owner_of_name(person, new_name)
        if owner not in (None, exercise_id):
            raise GymError(f"{new_name} is already an exercise of its own: that would be a merge")
        with self._lock, self.db:
            self.db.execute("UPDATE exercises SET name=? WHERE id=?", (new_name, exercise_id))
            added = owner is None
            if added:
                self._x("INSERT INTO aliases (person, key, exercise, name) VALUES (?,?,?,?)",
                        (person, name_key(new_name), exercise_id, new_name))
            summary = f"renamed {ex['name']} to {new_name} ({ex['name']} still works)"
            self._record(person, "rename", summary,
                         {"exercise": exercise_id, "old": ex["name"], "alias_added": name_key(new_name) if added else None})
        return summary

    def merge(self, person: str, source_id: int, target_id: int) -> str:
        """Fold one exercise into another: its entries and names move over."""
        src, dst = self._need(person, source_id), self._need(person, target_id)
        if source_id == target_id:
            raise GymError("that's the same exercise")
        with self._lock, self.db:
            moved = [r["id"] for r in self.db.execute(
                "SELECT id FROM entries WHERE person=? AND exercise=?", (person, source_id))]
            keys = [r["key"] for r in self.db.execute(
                "SELECT key FROM aliases WHERE person=? AND exercise=?", (person, source_id))]
            self.db.execute("UPDATE entries SET exercise=? WHERE person=? AND exercise=?",
                            (target_id, person, source_id))
            self.db.execute("UPDATE aliases SET exercise=? WHERE person=? AND exercise=?",
                            (target_id, person, source_id))
            self.db.execute("UPDATE exercises SET merged_into=? WHERE id=?", (target_id, source_id))
            n = len([e for e in moved if self.db.execute("SELECT deleted FROM entries WHERE id=?", (e,)).fetchone()[0] == 0])
            summary = f"merged {src['name']} into {dst['name']} ({n} {'entry' if n == 1 else 'entries'} moved)"
            self._record(person, "merge", summary,
                         {"source": source_id, "target": target_id, "entries": moved, "keys": keys})
        return summary

    def split(self, person: str, exercise_id: int, name: str, category: str = "", kind: str = "") -> str:
        """Make ``name`` its own exercise again: entries logged under that name move to it."""
        ex = self._need(person, exercise_id)
        key = name_key(name)
        if key == name_key(ex["name"]):
            raise GymError(f"{name} is that exercise's own name")
        with self._lock, self.db:
            new_name = tidy_name(name)
            new_id = self._x("INSERT INTO exercises (person, name, category, kind, created) VALUES (?,?,?,?,?)",
                             (person, new_name, _pick(category or ex["category"], CATEGORIES),
                              _pick(kind or ex["kind"], KINDS), now_iso()))
            self.db.execute("DELETE FROM aliases WHERE person=? AND key=?", (person, key))
            self._x("INSERT INTO aliases (person, key, exercise, name) VALUES (?,?,?,?)",
                    (person, key, new_id, new_name))
            moved = [r["id"] for r in self.db.execute(
                "SELECT id, name_used FROM entries WHERE person=? AND exercise=?", (person, exercise_id))
                if name_key(r["name_used"] or "") == key]
            self.db.executemany("UPDATE entries SET exercise=? WHERE id=?", [(new_id, e) for e in moved])
            summary = (f"made {new_name} its own exercise, apart from {ex['name']} "
                       f"({len(moved)} {'entry' if len(moved) == 1 else 'entries'} moved)")
            self._record(person, "split", summary, {"from": exercise_id, "new": new_id, "key": key, "entries": moved})
        return summary

    def unalias(self, person: str, exercise_id: int, name: str) -> str:
        ex = self._need(person, exercise_id)
        key = name_key(name)
        if key == name_key(ex["name"]):
            raise GymError(f"{name} is that exercise's own name; rename it instead")
        with self._lock, self.db:
            gone = self.db.execute("DELETE FROM aliases WHERE person=? AND key=? AND exercise=?",
                                   (person, key, exercise_id)).rowcount
            if not gone:
                raise GymError(f"{name} isn't another name for {ex['name']}")
            summary = f"{name} no longer means {ex['name']}"
            self._record(person, "unalias", summary, {"exercise": exercise_id, "key": key, "name": name})
        return summary

    def recategorise(self, person: str, exercise_id: int, category: str = "", kind: str = "") -> str:
        ex = self._need(person, exercise_id)
        cat, knd = _pick(category or ex["category"], CATEGORIES), _pick(kind or ex["kind"], KINDS)
        with self._lock, self.db:
            self.db.execute("UPDATE exercises SET category=?, kind=? WHERE id=?", (cat, knd, exercise_id))
            summary = f"{ex['name']} is now {cat}, {knd}"
            self._record(person, "category", summary,
                         {"exercise": exercise_id, "category": ex["category"], "kind": ex["kind"]})
        return summary

    def undo(self, person: str) -> str:
        """Undo the person's most recent change still in effect."""
        rows = self._q("SELECT * FROM changes WHERE person=? AND undone=0 ORDER BY id DESC LIMIT 1", (person,))
        if not rows:
            raise GymError("there's nothing to undo")
        change, data = rows[0], json.loads(rows[0]["undo"])
        with self._lock, self.db:
            action = change["action"]
            if action == "rename":
                self.db.execute("UPDATE exercises SET name=? WHERE id=?", (data["old"], data["exercise"]))
                if data.get("alias_added"):
                    self.db.execute("DELETE FROM aliases WHERE person=? AND key=?", (person, data["alias_added"]))
            elif action == "merge":
                self.db.executemany("UPDATE entries SET exercise=? WHERE id=?",
                                    [(data["source"], e) for e in data["entries"]])
                self.db.executemany("UPDATE aliases SET exercise=? WHERE person=? AND key=?",
                                    [(data["source"], person, k) for k in data["keys"]])
                self.db.execute("UPDATE exercises SET merged_into=NULL WHERE id=?", (data["source"],))
            elif action == "split":
                self.db.executemany("UPDATE entries SET exercise=? WHERE id=?",
                                    [(data["from"], e) for e in data["entries"]])
                self.db.execute("UPDATE aliases SET exercise=? WHERE person=? AND key=?",
                                (data["from"], person, data["key"]))
                self.db.execute("UPDATE exercises SET merged_into=? WHERE id=?", (data["from"], data["new"]))
            elif action == "unalias":
                self.db.execute("INSERT OR IGNORE INTO aliases (person, key, exercise, name) VALUES (?,?,?,?)",
                                (person, data["key"], data["exercise"], data["name"]))
            elif action == "category":
                self.db.execute("UPDATE exercises SET category=?, kind=? WHERE id=?",
                                (data["category"], data["kind"], data["exercise"]))
            elif action == "workout":
                if data["old"]:
                    self.db.execute("UPDATE workouts SET name=?, key=? WHERE person=? AND day=?",
                                    (data["old"], workout_key(data["old"]), person, data["day"]))
                else:
                    self.db.execute("DELETE FROM workouts WHERE person=? AND day=?", (person, data["day"]))
            elif action == "delete":
                self.db.execute("UPDATE entries SET deleted=0 WHERE person=? AND id=?", (person, data["entry"]))
            self.db.execute("UPDATE changes SET undone=1 WHERE id=?", (change["id"],))
        return f"undid: {change['summary']}"

    # ── helpers ─────────────────────────────────────────────────────────

    def _need(self, person: str, exercise_id: int) -> dict:
        ex = self.exercise(person, exercise_id)
        if ex is None or ex["merged_into"] is not None:
            raise GymError("that exercise isn't in the log")
        return ex

    def _entry_label(self, person: str, entry_id: int) -> str:
        e = self.entry(person, entry_id)
        ex = self.exercise(person, e["exercise"]) if e and e["exercise"] else None
        return f"{ex['name'] if ex else 'exercise'} on {e['day'] if e else '?'}"

    def _record(self, person: str, action: str, summary: str, undo: dict) -> None:
        """Note a change (inside the caller's transaction)."""
        self.db.execute("INSERT INTO changes (person, at, action, summary, undo) VALUES (?,?,?,?,?)",
                        (person, now_iso(), action, summary, json.dumps(undo)))


def _pick(value: str, allowed: tuple[str, ...]) -> str:
    value = (value or "").strip().lower()
    return value if value in allowed else "other"
