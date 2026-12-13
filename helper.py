"""The filing helper: a small background model call that files what someone said, or sorts out names.

The main agent passes on the person's words; the helper sees their exercise list and decides what it
means. It runs as its own Hermes background task (``auxiliary.gym_tracker`` in config.yaml), so it can
have its own model or llama-server slot and never touches the conversation.

The helper only reads and decides. Its answer is plain JSON that the code checks before anything is
stored: names must exist (or be new), numbers must appear in what was said, units are converted by
the code, and dates can't be in the future.
"""

from __future__ import annotations

import json
import re
from datetime import date
from typing import Callable, Optional

from .store import CATEGORIES, KINDS

Ask = Callable[[list[dict]], str]

LOG_RULES = f"""You file exercise logs for a household gym tracker. You get what one person said, today's date,
and their existing exercises. Answer with JSON only, no other text:

{{"entries": [{{"exercise": "Chest fly", "new": false, "category": "chest", "kind": "strength",
               "name_used": "chest flys", "weight": 75, "weight_unit": "kg", "reps": 10, "sets": 3,
               "distance": null, "distance_unit": "km", "hours": null, "minutes": null, "seconds": null,
               "date": null, "note": ""}}],
 "measurements": [{{"kind": "body weight", "value": 82, "unit": "kg", "date": null}}],
 "also_possible": null}}

Exercises:
- Use an existing exercise when it is clearly the same movement said another way: plural or singular,
  different word order, a common nickname. Then set "new": false and give its exact name.
- Make a new exercise for a different movement or variation: incline/decline/flat, dumbbell/barbell/
  cable/machine/smith, seated/standing and single-arm are different exercises unless their list
  already treats them as one. Name it short and singular with the first word capitalised
  ("Chest fly", "Leg press", "Cycling", "Swimming").
- "name_used": the words they used for the exercise, as said.
- category: one of {", ".join(CATEGORIES)}.
- kind: strength (weights), bodyweight (reps, no weight), cardio (distance or time), timed (time only),
  or other.
- If two existing exercises fit equally well, pick one and put the other's name in "also_possible".
- If they only said they exercised or went to the gym, give one entry with "exercise": null.

Numbers:
- Use only numbers they actually said; leave anything else null. Never guess a weight.
- Weights are kg unless they said pounds ("weight_unit": "lb"). Distances: "km", "m" or "mi".
- "3 sets of 10 at 80" is sets 3, reps 10, weight 80. "20 minutes" is minutes 20.
- Sets with different numbers ("10 at 80, then 8 at 85") are separate entries, one per set.

Dates: null for today. For yesterday, last Tuesday or the 3rd, give the date as YYYY-MM-DD, never later
than today.

Body weight, waist and the like go in "measurements" (unit kg, lb, cm, in or %), not "entries"."""

MANAGE_RULES = f"""You look after the names in a household gym tracker, for one person. They asked to
rename an exercise, merge two, split one apart, add or remove another name for one, change a
category, name a workout, or undo the last change. You get their exercises with a summary of each one's log. Answer
with JSON only, no other text:

{{"actions": [ ... ], "question": null}}

Actions (use the exercises' exact names):
  {{"do": "rename", "exercise": "Pec deck", "to": "Chest fly machine"}}
  {{"do": "merge", "from": "Pec deck", "into": "Chest fly"}}       entries and names of "from" move to "into"
  {{"do": "split", "exercise": "Chest fly", "name": "pec deck"}}    entries logged as "pec deck" become their own exercise
  {{"do": "alias", "exercise": "Chest fly", "alias": "flys"}}       another name that means this exercise
  {{"do": "unalias", "exercise": "Chest fly", "alias": "flys"}}
  {{"do": "category", "exercise": "Rowing", "category": "cardio", "kind": "cardio"}}
  {{"do": "name_workout", "day": "2026-12-10", "name": "Workout B"}} name the workout on that day
  {{"do": "undo"}}                                                  undo their last change

A workout is everything done on one day; their recent workouts are listed by day. Use the name they gave,
as they said it, and work out the day from what they said (today, two days ago, Tuesday...). Never
make up a workout name.

Categories: {", ".join(CATEGORIES)}. Kinds: {", ".join(KINDS)}.

Be careful with merges. A merge combines two histories, so only merge when they clearly said the two
are the same and nothing suggests they're different. Ask instead, with no actions, when:
- the names suggest different variations: incline/decline/flat, dumbbell/barbell/cable/machine/smith,
  seated/standing, single-arm, or a different muscle group or category;
- their numbers look clearly different (compare the weight ranges);
- it isn't clear which exercises they mean.
A rename to a name another exercise already has is a merge: the same care applies.
Renames, other names, categories and undo are safe: just do them when the request is clear.

If the conversation shows a question you asked and their answer, act on the answer.

A question is one or two short sentences that can be spoken aloud: say what differs and ask for a
yes or no, or which one."""


def _extract_json(text: str) -> Optional[dict]:
    """The JSON object in the helper's answer, ignoring any reasoning or code fences around it."""
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.DOTALL)
    start = text.find("{")
    while start != -1:
        depth, in_str, esc = 0, False, False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        value = json.loads(text[start:i + 1])
                        return value if isinstance(value, dict) else None
                    except ValueError:
                        break
        start = text.find("{", start + 1)
    return None


def catalogue(exercises: list[dict], detailed: bool = False) -> str:
    """The person's exercises, one per line, for the helper."""
    if not exercises:
        return "(none yet)"
    lines = []
    for ex in exercises:
        line = f"- {ex['name']} ({ex['category']}, {ex['kind']}"
        if ex.get("aliases"):
            line += "; also called " + ", ".join(ex["aliases"])
        line += ")"
        if detailed:
            bits = [f"{ex['entries']} entries"]
            if ex.get("weight_max") is not None:
                bits.append(f"{ex['weight_min']:g}-{ex['weight_max']:g} kg")
            if ex.get("distance_max") is not None:
                bits.append(f"up to {ex['distance_max']:g} km")
            if ex.get("last"):
                bits.append(f"last {ex['last']}")
            line += ": " + ", ".join(bits)
        lines.append(line)
    return "\n".join(lines)


def _today_line(day: date) -> str:
    return f"Today is {day.strftime('%A')} {day.isoformat()}."


def file_log(ask: Ask, said: str, day: date, exercises: list[dict], hint: Optional[dict] = None) -> Optional[dict]:
    """Ask the helper to file ``said``. Returns its parsed answer, or None if it gave nothing usable."""
    user = [_today_line(day), "Their exercises:", catalogue(exercises)]
    if hint:
        user.append("The assistant's reading of it (may be incomplete): " + json.dumps(hint, ensure_ascii=False))
    user.append(f"They said: {said!r}")
    answer = _extract_json(ask([{"role": "system", "content": LOG_RULES},
                                {"role": "user", "content": "\n".join(user)}]))
    if not answer or not isinstance(answer.get("entries", []), list):
        return None
    return answer


def manage(ask: Ask, request: str, exercises: list[dict], asked: str = "", day: Optional[date] = None,
           workouts: str = "") -> Optional[dict]:
    """Ask the helper what a naming request means. Returns ``{"actions": [...], "question": ...}`` or None."""
    user = [_today_line(day or date.today()), "Their exercises:", catalogue(exercises, detailed=True)]
    if workouts:
        user += ["Their recent workouts:", workouts]
    if asked:
        user.append(f"You asked them: {asked!r}")
        user.append(f"They answered: {request!r}")
    else:
        user.append(f"They said: {request!r}")
    answer = _extract_json(ask([{"role": "system", "content": MANAGE_RULES},
                                {"role": "user", "content": "\n".join(user)}]))
    if not answer or not isinstance(answer.get("actions", []), list):
        return None
    return answer
