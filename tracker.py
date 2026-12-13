"""What the tools do: log, correct, look after names, and answer questions. No Hermes code here, so
it can be tested on its own; tools.py connects it to Hermes.

Logging
1. If the agent named an exercise the person already has (exactly, or a close spelling), it's stored
   straight away: no model call.
2. Otherwise the filing helper reads what was said next to the person's exercise list and says what
   it means; new names become aliases, new movements become new exercises.
3. Every number is checked against what was said, units are converted here, and dates can't be in
   the future. Anything that fails is left out and mentioned, never guessed.
4. The reply says what was logged and what changed against the person's history (a new best, up or
   down on last time), ready for the agent to say.
"""

from __future__ import annotations

import csv
import io
import re
import threading
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Optional

import yaml

from . import helper
from .people import People, Person
from .store import CATEGORIES, KINDS, GymError, Store, name_key, tidy_name, today
from .units import duration_text, kg_text, km_text, numbers_in, said as was_said, to_kg, to_km

SHARING_LEVELS = ("private", "household")
# Words that mark a variation of a movement: two names that differ in these are different exercises
# unless the person says otherwise.
VARIATION_WORDS = {"incline", "decline", "flat", "dumbbell", "db", "barbell", "bb", "cable", "machine", "smith",
                   "seated", "standing", "single", "one", "kettlebell", "ez", "close", "wide", "reverse", "front",
                   "rear", "overhead", "hammer", "sumo", "romanian", "bulgarian", "assisted", "weighted"}
MAX = {"weight_kg": 1000, "reps": 1000, "sets": 100, "distance_km": 1000, "duration_s": 24 * 3600}


class Sharing:
    """Who lets others in the household see their log: ``settings.yaml`` beside the database.

    ```yaml
    sharing:
      default: private     # anyone not listed
      jesse: household     # everyone in the household can see Jesse's log
    ```"""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()

    def _read(self) -> dict:
        try:
            return yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}
        except FileNotFoundError:
            return {}

    def level(self, pid: str) -> str:
        sharing = self._read().get("sharing") or {}
        value = str(sharing.get(pid) or sharing.get("default") or "private").lower()
        return value if value in SHARING_LEVELS else "private"

    def set(self, pid: str, level: str) -> None:
        if level not in SHARING_LEVELS:
            raise GymError(f"sharing is one of {', '.join(SHARING_LEVELS)}")
        with self._lock:
            data = self._read()
            data.setdefault("sharing", {})[pid] = level
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text("# gym-tracker settings, shared by every Hermes profile. "
                                 "Edit with `hermes gym sharing`.\n" + yaml.safe_dump(data, sort_keys=False))

    def can_see(self, viewer: Optional[Person], owner: Person) -> bool:
        return (viewer is not None and viewer.id == owner.id) or self.level(owner.id) == "household"


# ── words for replies ───────────────────────────────────────────────────────

def _lower_name(name: str) -> str:
    """"Chest fly" -> "chest fly" for the middle of a sentence; "EZ curl" stays."""
    return name[:1].lower() + name[1:] if len(name) > 1 and not name[1].isupper() else name


def describe(e: dict) -> str:
    """An entry's numbers in words: "3 × 10 at 80 kg", "22 km in 1 h 5 min", "10 reps"."""
    parts = []
    w, r, s = e.get("weight_kg"), e.get("reps"), e.get("sets")
    if r and s:
        parts.append(f"{s} × {r}")
    elif r:
        parts.append(f"{r} reps")
    elif s:
        parts.append(f"{s} sets")
    if w is not None:
        parts.append(("at " if parts else "") + kg_text(w))
    if e.get("distance_km") is not None:
        parts.append(km_text(e["distance_km"]))
    if e.get("duration_s") is not None:
        parts.append(("in " if e.get("distance_km") is not None else "") + duration_text(e["duration_s"]))
    return " ".join(parts)


def day_words(day: str, ref: date) -> str:
    d = date.fromisoformat(day)
    if d == ref:
        return "today"
    if d == ref - timedelta(days=1):
        return "yesterday"
    return d.strftime("%a %-d %b") if (ref - d).days < 300 else d.strftime("%-d %b %Y")


_COUNT_WORDS = {"a": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
                "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14}
_WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def parse_day(text: Any, ref: date) -> Optional[date]:
    """A day from what the agent or helper gave: ``2026-12-03``, today, yesterday, (last) Tuesday,
    N days ago. None if it can't be read."""
    if text is None or text == "":
        return None
    t = str(text).strip().lower()
    try:
        return date.fromisoformat(t[:10])
    except ValueError:
        pass
    if t in ("today", "now", "this morning", "tonight", "this evening", "this afternoon"):
        return ref
    if t in ("yesterday", "last night"):
        return ref - timedelta(days=1)
    m = re.fullmatch(r"(\d+|[a-z]+) (day|week)s? ago", t)
    if m and (m.group(1).isdigit() or m.group(1) in _COUNT_WORDS):
        n = int(m.group(1)) if m.group(1).isdigit() else _COUNT_WORDS[m.group(1)]
        return ref - timedelta(days=n * (7 if m.group(2) == "week" else 1))
    m = re.fullmatch(r"(?:last |on )?(\w+day)", t)
    if m and m.group(1) in _WEEKDAYS:
        back = (ref.weekday() - _WEEKDAYS.index(m.group(1))) % 7 or 7
        return ref - timedelta(days=back)
    return None


def parse_period(text: Optional[str], ref: date, default: Optional[int] = None) -> tuple[Optional[date], date, str]:
    """``(since, until, words)`` for a period: today, week, month, year, all, this/last week or month,
    last N days, since YYYY-MM-DD, or YYYY-MM-DD..YYYY-MM-DD. ``default`` days when none given."""
    t = (text or "").strip().lower()
    if not t:
        return ((ref - timedelta(days=default - 1)) if default else None, ref,
                f"the last {default} days" if default else "all time")
    if t in ("all", "all time", "ever", "always"):
        return None, ref, "all time"
    if t == "today":
        return ref, ref, "today"
    if t == "yesterday":
        y = ref - timedelta(days=1)
        return y, y, "yesterday"
    if t == "this week":
        return ref - timedelta(days=ref.weekday()), ref, "this week"
    if t == "last week":
        start = ref - timedelta(days=ref.weekday() + 7)
        return start, start + timedelta(days=6), "last week"
    if t == "this month":
        return ref.replace(day=1), ref, "this month"
    if t == "last month":
        end = ref.replace(day=1) - timedelta(days=1)
        return end.replace(day=1), end, "last month"
    if t == "this year":
        return ref.replace(month=1, day=1), ref, "this year"
    named = {"week": 7, "fortnight": 14, "month": 30, "year": 365}
    if t in named:
        return ref - timedelta(days=named[t] - 1), ref, f"the last {named[t]} days"
    m = re.fullmatch(r"(?:last |past )?(\d+) (day|week|month)s?", t)
    if m:
        n = int(m.group(1)) * {"day": 1, "week": 7, "month": 30}[m.group(2)]
        return ref - timedelta(days=n - 1), ref, f"the last {n} days"
    m = re.fullmatch(r"since (\S+)", t)
    if m and parse_day(m.group(1), ref):
        return parse_day(m.group(1), ref), ref, t
    m = re.fullmatch(r"(\d{4}-\d\d-\d\d)\s*(?:\.\.|to|-)\s*(\d{4}-\d\d-\d\d)", t)
    if m:
        return date.fromisoformat(m.group(1)), date.fromisoformat(m.group(2)), f"{m.group(1)} to {m.group(2)}"
    one = parse_day(t, ref)                            # a single day: "2026-12-03", "tuesday"
    if one is not None:
        return one, one, one.isoformat()
    raise GymError(f"couldn't read the period {text!r}: try week, month, this month, last 3 months or all")


# ── the tracker ─────────────────────────────────────────────────────────────

class Tracker:
    def __init__(self, data_dir: Path, people: People, ask: Optional[helper.Ask] = None):
        self.dir = Path(data_dir)
        self.store = Store(self.dir / "gym.db")
        self.sharing = Sharing(self.dir / "settings.yaml")
        self.people = people
        self.ask = ask

    # ── logging ─────────────────────────────────────────────────────────

    def log(self, person: Person, said: str, *, exercise: str = "", weight: Optional[float] = None,
            weight_unit: str = "", reps: Optional[int] = None, sets: Optional[int] = None,
            distance: Optional[float] = None, distance_unit: str = "", minutes: Optional[float] = None,
            when: str = "", source: str = "", logged_by: str = "", session: str = "") -> dict:
        """Log what ``person`` did, from their words (``said``) and the agent's reading of them."""
        ref = today()
        said = (said or "").strip()
        allowed = numbers_in(said) if said else None   # no words to check against: trust the agent
        agent = {"exercise": exercise or None, "weight": weight, "weight_unit": weight_unit or None, "reps": reps,
                 "sets": sets, "distance": distance, "distance_unit": distance_unit or None, "minutes": minutes,
                 "date": when or None}
        agent = {k: v for k, v in agent.items() if v not in (None, "")}
        ctx = dict(person=person, said=said, ref=ref, allowed=allowed, source=source,
                   logged_by=logged_by, session=session, left_out=[], filed=[], stored=[])

        known = self.store.find(person.id, exercise) if exercise else None
        plan = None
        if known is None and (said or exercise) and self.ask is not None:
            try:
                plan = helper.file_log(self.ask, said or exercise, ref, self.store.exercises(person.id),
                                       hint=agent or None)
            except Exception as exc:                     # the helper is down or timed out: still log
                ctx["left_out"].append(f"(the filing helper failed: {exc})")
        if plan is None:
            # The agent's reading alone: the exercise it named (new if need be), or "exercised" if none.
            plan = {"entries": [{"exercise": known["name"] if known else (exercise or None), "name_used": exercise,
                                 "weight": weight, "weight_unit": weight_unit, "reps": reps, "sets": sets,
                                 "distance": distance, "distance_unit": distance_unit, "minutes": minutes,
                                 "date": when, "note": "" if (known or exercise) else said}]}
        for item in plan.get("entries") or []:
            if isinstance(item, dict):
                self._store_entry(ctx, item, default_day=parse_day(when, ref))
        for item in plan.get("measurements") or []:
            if isinstance(item, dict):
                self._store_measurement(ctx, item, default_day=parse_day(when, ref))
        if not ctx["stored"]:
            # Nothing usable came back: the fact that they exercised is never lost.
            eid = self.store.log(person.id, None, min(parse_day(when, ref) or ref, ref), note=said, said=said, source=source,
                                 logged_by=logged_by, session=session)
            ctx["stored"].append(("entry", self.store.entry(person.id, eid)))
        return self._log_reply(ctx, plan.get("also_possible"))

    def _number(self, ctx: dict, value: Any, what: str, integer: bool = False) -> Optional[float]:
        """A number the helper or agent gave, if it was said; otherwise noted in ``left_out``."""
        if value in (None, ""):
            return None
        try:
            value = float(value)
        except (TypeError, ValueError):
            ctx["left_out"].append(f"{what} {value!r} (not a number)")
            return None
        if value <= 0:
            return None
        if ctx["allowed"] is not None and not was_said(value, ctx["allowed"]):
            ctx["left_out"].append(f"{what} {value:g} (not in what was said)")
            return None
        return float(int(value)) if integer and value == int(value) else value

    def _store_entry(self, ctx: dict, item: dict, default_day: Optional[date]) -> None:
        person, ref = ctx["person"], ctx["ref"]
        values: dict[str, Any] = {}
        w = self._number(ctx, item.get("weight"), "weight")
        if w is not None:
            try:
                values["weight_kg"] = to_kg(w, item.get("weight_unit"))
            except ValueError as exc:
                ctx["left_out"].append(f"weight ({exc})")
        for field in ("reps", "sets"):
            n = self._number(ctx, item.get(field), field, integer=True)
            if n is not None:
                values[field] = int(n)
        d = self._number(ctx, item.get("distance"), "distance")
        if d is not None:
            try:
                values["distance_km"] = to_km(d, item.get("distance_unit"))
            except ValueError as exc:
                ctx["left_out"].append(f"distance ({exc})")
        seconds = 0.0
        for field, scale in (("hours", 3600), ("minutes", 60), ("seconds", 1)):
            n = self._number(ctx, item.get(field), field)
            seconds += (n or 0) * scale
        if seconds:
            values["duration_s"] = int(round(seconds))
        for field, top in MAX.items():
            if field in values and values[field] > top:
                ctx["left_out"].append(f"{field} {values.pop(field)} (too big to be right)")

        day = parse_day(item.get("date"), ref) or default_day or ref
        if day > ref:
            ctx["left_out"].append(f"the date {day.isoformat()} (in the future; logged for today)")
            day = ref

        ex, name_used = None, (item.get("name_used") or item.get("exercise") or "").strip()
        name = (item.get("exercise") or "").strip()
        if name:
            ex = self.store.find(person.id, name)
            if ex is None:
                ex = self.store.create(person.id, name, item.get("category") or "other", item.get("kind") or "other")
                ctx["filed"].append(f"new exercise: {ex['name']} ({ex['category']})")
            if name_used and self.store.owner_of_name(person.id, name_used) is None and name_key(name_used):
                try:
                    if self.store.add_alias(person.id, ex["id"], name_used):
                        ctx["filed"].append(f"filed {name_used} as {_lower_name(ex['name'])}")
                except GymError:
                    pass
        eid = self.store.log(person.id, ex["id"] if ex else None, day, name_used=name_used,
                             note=str(item.get("note") or ""), said=ctx["said"], source=ctx["source"],
                             logged_by=ctx["logged_by"], session=ctx["session"], **values)
        ctx["stored"].append(("entry", self.store.entry(person.id, eid)))

    def _store_measurement(self, ctx: dict, item: dict, default_day: Optional[date]) -> None:
        kind = str(item.get("kind") or "").strip().lower()
        value = self._number(ctx, item.get("value"), kind or "measurement")
        if not kind or value is None:
            return
        unit = str(item.get("unit") or "").strip().lower()
        if unit in ("lb", "lbs", "pound", "pounds", "kg", "kgs", "kilo", "kilos", ""):
            value, unit = to_kg(value, unit or "kg"), "kg"
        elif unit in ("in", "inch", "inches"):
            value, unit = round(value * 2.54, 1), "cm"
        day = parse_day(item.get("date"), ctx["ref"]) or default_day or ctx["ref"]
        day = min(day, ctx["ref"])
        mid = self.store.measure(ctx["person"].id, kind, value, unit, day, said=ctx["said"], source=ctx["source"])
        ctx["stored"].append(("measurement", {"id": mid, "kind": kind, "value": value, "unit": unit,
                                              "day": day.isoformat()}))

    def progress(self, person: Person, exercise_id: int, day: str, entries: list[dict]) -> list[str]:
        """What these entries (one exercise, one day) change against earlier days: a new best, or up or
        down on last time. "First time logged" if there's no history at all."""
        history = [e for e in self.store.entries(person.id, exercise_id) if e["id"] not in {x["id"] for x in entries}]
        earlier = [e for e in history if e["day"] < day]
        if not earlier:
            return [] if history else ["first time logged"]
        last_day = earlier[-1]["day"]
        notes = []
        for field, fmt, word in (("weight_kg", kg_text, "weight"), ("distance_km", km_text, "distance"),
                                 ("duration_s", duration_text, "time")):
            now = [e[field] for e in entries if e[field] is not None]
            before = [e[field] for e in earlier if e[field] is not None]
            if not now or not before:
                continue
            value, best = max(now), max(before)
            last = max(e[field] for e in earlier if e["day"] == last_day and e[field] is not None) \
                if any(e["day"] == last_day and e[field] is not None for e in earlier) else before[-1]
            if value > best:
                notes.append(f"new best {word}: {fmt(value)}, beating {fmt(best)}")
            elif value != last:
                diff = value - last
                notes.append(f"{'up' if diff > 0 else 'down'} {fmt(abs(diff))} on last time ({fmt(last)})")
            break
        if not notes:
            # Same weight as last time: more (or fewer) reps is the change worth hearing.
            top = max(entries, key=lambda e: e.get("weight_kg") or 0)
            prev = [e for e in earlier if e["day"] == last_day and e.get("weight_kg") == top.get("weight_kg")]
            if top.get("reps") and prev and prev[-1].get("reps") and top["reps"] != prev[-1]["reps"]:
                diff = top["reps"] - prev[-1]["reps"]
                notes.append(f"{abs(diff)} {'more' if diff > 0 else 'fewer'} reps than last time")
        return notes

    def _log_reply(self, ctx: dict, also_possible: Any) -> dict:
        person, ref = ctx["person"], ctx["ref"]
        entries = [e for kind, e in ctx["stored"] if kind == "entry"]
        measures = [m for kind, m in ctx["stored"] if kind == "measurement"]
        groups: dict[tuple, list[dict]] = {}
        for e in entries:
            groups.setdefault((e["exercise"], e["day"]), []).append(e)
        phrases, changes, logged = [], [], []
        for (exercise_id, day), group in groups.items():
            ex = self.store.exercise(person.id, exercise_id) if exercise_id else None
            name = ex["name"] if ex else "exercise"
            numbers = "; ".join(filter(None, (describe(e) for e in group)))
            when = "" if day == ref.isoformat() else f" for {day_words(day, ref)}"
            phrases.append((f"{_lower_name(name)}, {numbers}" if numbers else _lower_name(name)) + when
                           if ex else f"that you exercised{when}")
            if ex:
                notes = self.progress(person, exercise_id, day, group)
                changes += [f"{_lower_name(name)}: {n}" if len(groups) > 1 else n for n in notes]
            for e in group:
                logged.append({"id": e["id"], "exercise": name if ex else None, "day": e["day"],
                               **{k: e[k] for k in ("weight_kg", "reps", "sets", "distance_km", "duration_s")
                                  if e[k] is not None}})
        for m in measures:
            phrases.append(f"{m['kind']} {m['value']:g} {m['unit']}"
                           + ("" if m["day"] == ref.isoformat() else f" for {day_words(m['day'], ref)}"))
        say = "Logged " + "; ".join(phrases) + "."
        if changes:
            say += " " + "; ".join(c[:1].upper() + c[1:] for c in changes) + "."
        out: dict[str, Any] = {"person": person.name, "logged": logged, "say": say}
        if measures:
            out["measurements"] = measures
        if changes:
            out["changes"] = changes
        if ctx["filed"]:
            out["filed"] = ctx["filed"]
        if also_possible and isinstance(also_possible, str):
            out["also_possible"] = also_possible
            out["say"] += f" (Filed as {phrases[0].split(',')[0]}; say if you meant {also_possible}.)"
        if ctx["left_out"]:
            out["left_out"] = ctx["left_out"]
        return out

    # ── corrections ─────────────────────────────────────────────────────

    def fix_last(self, person: Person, said: str, *, exercise: str = "", weight: Optional[float] = None,
                 weight_unit: str = "", reps: Optional[int] = None, sets: Optional[int] = None,
                 distance: Optional[float] = None, distance_unit: str = "", minutes: Optional[float] = None,
                 when: str = "") -> dict:
        """Change the person's most recent entry ("actually that was 80")."""
        last = self.store.last_entry(person.id)
        if last is None:
            raise GymError("there's nothing logged to fix")
        ref = today()
        ctx = {"allowed": numbers_in(said) if said else None, "left_out": []}
        fields: dict[str, Any] = {}
        w = self._number(ctx, weight, "weight")
        if w is not None:
            fields["weight_kg"] = to_kg(w, weight_unit or None)
        for name, value in (("reps", reps), ("sets", sets)):
            n = self._number(ctx, value, name, integer=True)
            if n is not None:
                fields[name] = int(n)
        d = self._number(ctx, distance, "distance")
        if d is not None:
            fields["distance_km"] = to_km(d, distance_unit or None)
        m = self._number(ctx, minutes, "minutes")
        if m is not None:
            fields["duration_s"] = int(round(m * 60))
        if when:
            day = parse_day(when, ref)
            if day is None or day > ref:
                raise GymError(f"couldn't use the date {when!r}")
            fields["day"] = day
        if exercise:
            ex = self.store.find(person.id, exercise) or self.store.create(person.id, exercise)
            fields["exercise"] = ex["id"]
        if not fields:
            raise GymError("nothing to change: give the corrected numbers, exercise or date"
                           + (f" ({'; '.join(ctx['left_out'])})" if ctx["left_out"] else ""))
        self.store.update_entry(person.id, last["id"], **fields)
        e = self.store.entry(person.id, last["id"])
        ex = self.store.exercise(person.id, e["exercise"]) if e["exercise"] else None
        say = f"Changed that to {_lower_name(ex['name']) if ex else 'exercise'}, {describe(e)}".rstrip(", ")
        say += ("" if e["day"] == ref.isoformat() else f" for {day_words(e['day'], ref)}") + "."
        out = {"fixed": {"id": e["id"], "day": e["day"]}, "say": say}
        if ctx["left_out"]:
            out["left_out"] = ctx["left_out"]
        return out

    def name_workout(self, person: Person, name: str, when: str = "") -> dict:
        """Name a day's workout ("call that workout B"): the given day, or the latest one."""
        ref = today()
        if when:
            day = parse_day(when, ref)
            if day is None or day > ref:
                raise GymError(f"couldn't use the day {when!r}")
            if not self.store.days(person.id, day, day):
                raise GymError(f"nothing is logged for {day_words(day.isoformat(), ref)}, so there's no workout to name")
        else:
            days = self.store.days(person.id, until=ref)
            if not days:
                raise GymError("nothing is logged yet, so there's no workout to name")
            day = date.fromisoformat(days[-1])
        old = self.store.name_workout(person.id, day, name)
        new = self.store.workout_name(person.id, day.isoformat())
        say = f"Named {day_words(day.isoformat(), ref)}'s workout {new}" + (f" (it was {old})" if old and old != new else "") + "."
        return {"named": {"day": day.isoformat(), "name": new}, "say": say[:1].upper() + say[1:]}

    def delete_last(self, person: Person) -> dict:
        """Take the person's most recent entry out of the log ("scratch that"); undo brings it back."""
        last = self.store.last_entry(person.id)
        if last is None:
            raise GymError("there's nothing logged to delete")
        self.store.delete_entry(person.id, last["id"])
        ex = self.store.exercise(person.id, last["exercise"]) if last["exercise"] else None
        what = (f"{_lower_name(ex['name'])} {describe(last)}".strip() if ex else "that you exercised")
        return {"deleted": last["id"], "say": f"Deleted {what} from {day_words(last['day'], today())}."}

    # ── names: rename, merge, split, with care ─────────────────────────

    def exercise_list(self, person: Person) -> dict:
        exercises = self.store.exercises(person.id)
        return {"person": person.name, "exercises": [
            {"name": e["name"], "category": e["category"], "kind": e["kind"], "entries": e["entries"],
             **({"also_called": e["aliases"]} if e["aliases"] else {}), **({"last": e["last"]} if e["last"] else {})}
            for e in exercises]}

    def manage(self, person: Person, request: str, asked: str = "") -> dict:
        """Rename, merge, split... as the person asked, through the helper. Returns ``{"say": ...}``
        when done, or ``{"question": ...}`` for the agent to put to the person."""
        if not (request or "").strip():
            return self.exercise_list(person)
        if self.ask is None:
            raise GymError("the filing helper isn't available")
        exercises = self.store.exercises(person.id)
        ref = today()
        recent = []
        for d in self.store.days(person.id, ref - timedelta(days=27), ref):
            done = self._day(person, d, ref, brief=True)
            recent.append(f"- {d} ({date.fromisoformat(d).strftime('%a')}, {day_words(d, ref)}): "
                          + ", ".join(e["exercise"] for e in done["exercises"])
                          + (f" [named {done['name']}]" if done.get("name") else ""))
        answer = helper.manage(self.ask, request, exercises, asked=asked, day=ref, workouts="\n".join(recent))
        if answer is None:
            raise GymError("couldn't work out what to change; ask them to say it another way")
        actions = [a for a in answer.get("actions") or [] if isinstance(a, dict)]
        question = answer.get("question")
        if question and not actions:
            return _question(question)
        if not asked:
            # A second check on the helper: merges the names or numbers argue against need a yes first.
            for action in actions:
                worry = self._merge_worry(person, action)
                if worry:
                    return _question(worry)
        done, problems = [], []
        for action in actions:
            try:
                if action.get("do") == "name_workout":
                    name = str(action.get("name") or "")
                    if not said_name(name, f"{request} {asked}"):
                        raise GymError(f"{name or 'that name'} isn't a name they gave")
                    done.append(self.name_workout(person, name, str(action.get("day") or ""))["say"].rstrip("."))
                    continue
                done.append(self._apply(person, action))
            except GymError as exc:
                problems.append(str(exc))
        if not done and problems:
            raise GymError("; ".join(problems))
        say = "; ".join(d[:1].upper() + d[1:] for d in done) + "."
        out: dict[str, Any] = {"done": done, "say": say}
        if problems:
            out["problems"] = problems
        return out

    def _resolve(self, person: Person, name: Any) -> dict:
        ex = self.store.find(person.id, str(name or "")) if name else None
        if ex is None:
            raise GymError(f"there's no exercise called {name}")
        return ex

    def _merge_worry(self, person: Person, action: dict) -> Optional[str]:
        """A question to ask before a merge (or a rename onto another exercise) that looks risky."""
        try:
            if action.get("do") == "merge":
                a, b = self._resolve(person, action.get("from")), self._resolve(person, action.get("into"))
            elif action.get("do") == "rename":
                a = self._resolve(person, action.get("exercise"))
                b = self.store.find(person.id, str(action.get("to") or ""), near=False)
                if b is None or b["id"] == a["id"]:
                    return None
            else:
                return None
        except GymError:
            return None
        stats = {e["id"]: e for e in self.store.exercises(person.id)}
        a, b = stats.get(a["id"], a), stats.get(b["id"], b)
        reasons = []
        va, vb = set(name_key(a["name"]).split()) & VARIATION_WORDS, set(name_key(b["name"]).split()) & VARIATION_WORDS
        if va != vb:
            reasons.append("the names sound like different variations")
        if a["category"] != b["category"] and "other" not in (a["category"], b["category"]):
            reasons.append(f"one is {a['category']} and the other {b['category']}")
        if a.get("weight_max") is not None and b.get("weight_max") is not None and (
                a["weight_max"] < 0.75 * b["weight_min"] or b["weight_max"] < 0.75 * a["weight_min"]):
            reasons.append(f"{a['name']} has been {_range(a)} and {_lower_name(b['name'])} {_range(b)}")
        if not reasons:
            return None
        return (f"Just checking before I merge {_lower_name(a['name'])} into {_lower_name(b['name'])}: "
                f"{'; '.join(reasons)}. Merging combines their histories. Are they the same exercise?")

    def _apply(self, person: Person, action: dict) -> str:
        do = action.get("do")
        if do == "undo":
            return self.store.undo(person.id)
        if do == "merge":
            return self.store.merge(person.id, self._resolve(person, action.get("from"))["id"],
                                    self._resolve(person, action.get("into"))["id"])
        ex = self._resolve(person, action.get("exercise"))
        if do == "rename":
            to = str(action.get("to") or "").strip()
            other = self.store.find(person.id, to, near=False)
            if other and other["id"] != ex["id"]:
                return self.store.merge(person.id, ex["id"], other["id"])
            return self.store.rename(person.id, ex["id"], to)
        if do == "split":
            return self.store.split(person.id, ex["id"], str(action.get("name") or ""),
                                    str(action.get("category") or ""), str(action.get("kind") or ""))
        if do == "alias":
            alias = str(action.get("alias") or "").strip()
            added = self.store.add_alias(person.id, ex["id"], alias)
            return f"{alias} now means {_lower_name(ex['name'])}" if added else f"{alias} already meant {_lower_name(ex['name'])}"
        if do == "unalias":
            return self.store.unalias(person.id, ex["id"], str(action.get("alias") or ""))
        if do == "category":
            category, kind = str(action.get("category") or ""), str(action.get("kind") or "")
            if category and category.lower() not in CATEGORIES or kind and kind.lower() not in KINDS:
                raise GymError(f"categories are {', '.join(CATEGORIES)}; kinds are {', '.join(KINDS)}")
            return self.store.recategorise(person.id, ex["id"], category, kind)
        raise GymError(f"don't know how to {do!r}")

    # ── questions ───────────────────────────────────────────────────────

    def query(self, viewer: Optional[Person], *, person: str = "", exercise: str = "", what: str = "summary",
              period: str = "", ago: int = 1, workout: str = "") -> dict:
        """Answer a question about someone's log (their own unless ``person`` names another, or
        "everyone" to compare). Others' logs only if they share them."""
        targets = self._targets(viewer, person)
        what = (what or "summary").strip().lower()
        if len(targets) == 1:
            return {"person": targets[0].name, **self._query_one(targets[0], exercise, what, period, ago, workout)}
        return {"compare": {p.name: self._query_one(p, exercise, what, period, ago, workout) for p in targets}}

    def _targets(self, viewer: Optional[Person], person: str) -> list[Person]:
        if (person or "").strip().lower() in ("everyone", "all", "everybody", "household", "us"):
            visible = [p for p in self.people.all() if self.sharing.can_see(viewer, p)]
            if viewer and viewer not in visible:
                visible.insert(0, viewer)
            if len(visible) < 2:
                raise GymError("nobody else shares their log, so there's nothing to compare")
            return visible
        if person and (viewer is None or self.people.find(person) is None or self.people.find(person).id != viewer.id):
            target = self.people.find(person)
            if target is None:
                raise GymError(f"don't know anyone called {person}")
            if not self.sharing.can_see(viewer, target):
                raise GymError(f"{target.name} keeps their log private: nothing of it can be seen from here. "
                               "Say so. Don't guess what's in it, and don't look for it any other way (files, code).")
            return [target]
        if viewer is None:
            raise GymError("don't know who's asking: ask their name, then ask again with person set to it")
        return [viewer]

    def _query_one(self, person: Person, exercise: str, what: str, period: str, ago: int = 1,
                   workout: str = "") -> dict:
        ref = today()
        ex = None
        if exercise and what != "measurements":
            ex = self.store.find(person.id, exercise)
            if ex is None:
                names = [e["name"] for e in self.store.exercises(person.id)]
                raise GymError(f"{person.name} has no exercise called {exercise}"
                               + (f"; they have: {', '.join(names)}" if names else "; nothing is logged yet"))
        if what == "exercises":
            return self.exercise_list(person)
        if what in ("workout", "last", "session"):
            return self._workout(person, period, ref, ago=ago, name=workout)
        if what == "workouts":
            return self._workouts(person, period, ref, name=workout)
        if what == "measurements":
            since, until, words = parse_period(period, ref)
            rows = self.store.measurements(person.id, exercise or None, since=since)
            return {"period": words, "measurements": [
                {"kind": m["kind"], "day": m["day"], "value": m["value"], "unit": m["unit"]} for m in rows][-40:]}
        if what == "days":
            since, until, words = parse_period(period, ref, default=30)
            days = self.store.days(person.id, since, until)
            return {"period": words, "days_exercised": len(days), "days": days[-60:],
                    "streak_days": _streak(self.store.days(person.id), ref),
                    "last": self.store.days(person.id)[-1] if self.store.days(person.id) else None}
        if what == "history":
            since, until, words = parse_period(period, ref, default=None if ex else 30)
            rows = self.store.entries(person.id, ex["id"] if ex else None, since, until)
            names = {e["id"]: e["name"] for e in self.store.exercises(person.id)} if not ex else {}
            return {"period": words, "exercise": ex["name"] if ex else None, "count": len(rows), "entries": [
                {"day": e["day"], **({} if ex else {"exercise": names.get(e["exercise"], "exercised")}),
                 "did": describe(e) or "done"} for e in rows][-40:]}
        if what == "best":
            exercises = [ex] if ex else [e for e in self.store.exercises(person.id)]
            return {"best": [b for b in (self._best(person, e) for e in exercises) if b]}
        if what == "totals":
            since, until, words = parse_period(period, ref, default=30)
            return {"period": words, **self._totals(person, ex, since, until)}
        if what != "summary":
            raise GymError("what is one of summary, workout, workouts, history, best, days, totals, measurements, exercises")
        since, until, words = parse_period(period, ref, default=None if ex else 30)
        if ex:
            return self._summary(person, ex, since, until, words)
        # Everything: the last workout in full (the usual question), then the period at a glance.
        rows = self.store.entries(person.id, since=since, until=until)
        names = {e["id"]: e["name"] for e in self.store.exercises(person.id)}
        days_each: dict[str, set] = {}
        for e in rows:
            if e["exercise"]:
                days_each.setdefault(names.get(e["exercise"], "?"), set()).add(e["day"])
        days = sorted({e["day"] for e in rows})
        return {"last_workout": self._workout(person, "", ref), "period": words, "days_exercised": len(days),
                "days_each_exercise_was_done": {k: len(v) for k, v in days_each.items()},
                "streak_days": _streak(self.store.days(person.id), ref)}

    def _workout(self, person: Person, period: str, ref: date, ago: int = 1, name: str = "") -> dict:
        """One workout: the latest day with anything logged (``ago`` 2 for the one before, and so on; in
        ``period`` or with the workout ``name``, if given), everything done that day grouped by exercise
        in the order it was logged, with what changed against earlier days."""
        since, until = (parse_period(period, ref)[:2] if period else (None, ref))
        days = self.store.days(person.id, since, until)
        if name:
            named = set(self.store.days_named(person.id, name))
            days = [d for d in days if d in named]
            if not days:
                known = self.store.workout_names(person.id)
                return {"workout": None, "note": f"no workout called {name}"
                        + (f"; their workouts are called: {', '.join(known)}" if known else "; no workouts are named yet")}
        ago = max(1, int(ago or 1))
        if len(days) < ago:
            return {"workout": None, "note": "nothing logged" + (f" for {period}" if period else "")
                    + (f" (only {len(days)} workouts)" if days and ago > 1 else "")}
        day = days[-ago]
        out = self._day(person, day, ref)
        if out.get("name"):
            same = [d for d in self.store.days_named(person.id, out["name"]) if d < day]
            if same:
                out[f"{out['name']} before that"] = {"day": same[-1], "when": day_words(same[-1], ref),
                                                     "exercises": self._day(person, same[-1], ref, brief=True)["exercises"]}
        return out

    def _workouts(self, person: Person, period: str, ref: date, name: str = "") -> dict:
        """Every workout in a period (default the last 7 days), oldest first, each grouped by exercise."""
        since, until, words = parse_period(period, ref, default=7)
        days = self.store.days(person.id, since, until)
        if name:
            named = set(self.store.days_named(person.id, name))
            days = [d for d in days if d in named]
        return {"period": words, "count": len(days),
                "workouts": [self._day(person, d, ref, brief=True) for d in days[-14:]]}

    def _day(self, person: Person, day: str, ref: date, brief: bool = False) -> dict:
        """A day's workout: its name, and each exercise with its sets (and, unless ``brief``, what changed)."""
        rows = self.store.entries(person.id, since=date.fromisoformat(day), until=date.fromisoformat(day))
        groups: dict[Optional[int], list[dict]] = {}
        for e in rows:
            groups.setdefault(e["exercise"], []).append(e)
        exercises = []
        for exercise_id, group in groups.items():
            if exercise_id is None:
                notes = [e["note"] for e in group if e.get("note")]
                exercises.append({"exercise": "exercised", **({"note": "; ".join(notes)} if notes else {})})
                continue
            ex = self.store.exercise(person.id, exercise_id)
            item: dict[str, Any] = {"exercise": ex["name"] if ex else "?",
                                    "did": [d for d in (describe(e) for e in group) if d] or ["done"]}
            if brief:
                exercises.append(item)
                continue
            changes = self.progress(person, exercise_id, day, group)
            if changes:
                item["changes"] = changes
            exercises.append(item)
        out: dict[str, Any] = {"day": day, "when": day_words(day, ref)}
        name = self.store.workout_name(person.id, day)
        if name:
            out["name"] = name
        out["exercises"] = exercises
        if brief:
            return out
        measures = [m for m in self.store.measurements(person.id) if m["day"] == day]
        if measures:
            out["measurements"] = [f"{m['kind']} {m['value']:g} {m['unit']}" for m in measures]
        earlier = self.store.days(person.id, until=date.fromisoformat(day) - timedelta(days=1))
        if earlier:
            out["workout_before"] = earlier[-1]
        return out

    def _best(self, person: Person, ex: dict) -> Optional[dict]:
        rows = self.store.entries(person.id, ex["id"])
        if not rows:
            return None
        out: dict[str, Any] = {"exercise": ex["name"]}
        for field, fmt in (("weight_kg", kg_text), ("distance_km", km_text), ("duration_s", duration_text),
                           ("reps", lambda r: f"{r} reps")):
            have = [e for e in rows if e[field] is not None]
            if have:
                top = max(have, key=lambda e: (e[field], e["day"]))
                out[field.split("_")[0]] = {"value": fmt(top[field]), "day": top["day"]}
        return out

    def _summary(self, person: Person, ex: dict, since: Optional[date], until: date, words: str) -> dict:
        rows = self.store.entries(person.id, ex["id"], since, until)
        out: dict[str, Any] = {"exercise": ex["name"], "category": ex["category"], "period": words,
                               "times": len({e["day"] for e in rows})}
        if not rows:
            return out
        out["last"] = {"day": rows[-1]["day"], "did": describe(rows[-1]) or "done"}
        out["first"] = {"day": rows[0]["day"], "did": describe(rows[0]) or "done"}
        best = self._best(person, ex)
        if best:
            out["best_ever"] = {k: v for k, v in best.items() if k != "exercise"}
        for field, fmt in (("weight_kg", kg_text), ("distance_km", km_text), ("duration_s", duration_text)):
            per_day: dict[str, float] = {}
            for e in rows:
                if e[field] is not None:
                    per_day[e["day"]] = max(per_day.get(e["day"], 0), e[field])
            if len(per_day) >= 2:
                first, last = per_day[min(per_day)], per_day[max(per_day)]
                change = last - first
                out["trend"] = (f"{fmt(first)} to {fmt(last)} over {len(per_day)} sessions "
                                f"({'up' if change > 0 else 'down' if change < 0 else 'no change'}"
                                f"{' ' + fmt(abs(change)) if change else ''})")
                out["recent"] = [f"{d}: {fmt(v)}" for d, v in sorted(per_day.items())[-6:]]
                break
        return out

    def _totals(self, person: Person, ex: Optional[dict], since: Optional[date], until: date) -> dict:
        rows = self.store.entries(person.id, ex["id"] if ex else None, since, until, any_exercise=False)
        names = {e["id"]: e["name"] for e in self.store.exercises(person.id)}
        out: dict[str, dict] = {}
        for e in rows:
            key = (f"week of {(date.fromisoformat(e['day']) - timedelta(days=date.fromisoformat(e['day']).weekday())).isoformat()}"
                   if ex else names.get(e["exercise"], "?"))
            t = out.setdefault(key, {"days": set(), "km": 0.0, "seconds": 0, "volume_kg": 0.0, "reps": 0})
            t["days"].add(e["day"])
            t["km"] += e["distance_km"] or 0
            t["seconds"] += e["duration_s"] or 0
            reps = (e["reps"] or 0) * (e["sets"] or 1)
            t["reps"] += reps
            t["volume_kg"] += (e["weight_kg"] or 0) * reps
        tidy = {}
        for key, t in out.items():
            row: dict[str, Any] = {"sessions": len(t["days"])}
            if t["km"]:
                row["distance"] = km_text(round(t["km"], 2))
            if t["seconds"]:
                row["time"] = duration_text(t["seconds"])
            if t["reps"]:
                row["reps"] = t["reps"]
            if t["volume_kg"]:
                row["volume"] = f"{t['volume_kg']:g} kg lifted"
            tidy[key] = row
        return {"exercise": ex["name"] if ex else None, "totals": tidy}

    # ── export ──────────────────────────────────────────────────────────

    def export_csv(self, person: Person) -> str:
        names = {e["id"]: e["name"] for e in self.store.exercises(person.id)}
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["day", "exercise", "weight_kg", "reps", "sets", "distance_km", "duration_s", "note", "said",
                         "source"])
        for e in self.store.entries(person.id):
            writer.writerow([e["day"], names.get(e["exercise"], "") if e["exercise"] else "(exercised)",
                             e["weight_kg"], e["reps"], e["sets"], e["distance_km"], e["duration_s"], e["note"] or "",
                             e["said"] or "", e["source"] or ""])
        for m in self.store.measurements(person.id):
            writer.writerow([m["day"], f"measurement: {m['kind']} ({m['unit']})", m["value"] if m["unit"] == "kg" else "",
                             "", "", "", "", "" if m["unit"] == "kg" else f"{m['value']:g} {m['unit']}", m["said"] or "",
                             m["source"] or ""])
        return out.getvalue()


def said_name(name: str, text: str) -> bool:
    """Whether a workout name was in what they said: "Workout B" counts if "B" (or "workout b") was said."""
    from .store import workout_key
    key = workout_key(name).split()
    words = name_key(text).split()
    return bool(key) and any(words[i:i + len(key)] == key for i in range(len(words)))


def _question(text: str) -> dict:
    return {"question": text.strip(),
            "next": "Ask them this question, word for word. When they answer, call gym_exercises again with "
                    "their answer as request and this question as asked."}


def _range(ex: dict) -> str:
    return (f"{ex['weight_min']:g} kg" if ex["weight_min"] == ex["weight_max"]
            else f"{ex['weight_min']:g} to {ex['weight_max']:g} kg")


def _streak(days: list[str], ref: date) -> int:
    """Days in a row with something logged, ending today (or yesterday, if today has nothing yet)."""
    have = set(days)
    d = ref if ref.isoformat() in have else ref - timedelta(days=1)
    n = 0
    while d.isoformat() in have:
        n, d = n + 1, d - timedelta(days=1)
    return n
