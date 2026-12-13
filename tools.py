"""The three tools, the hook that notes who is talking, and the helper's model call: the Hermes side.

Data lives in ``<hermes root>/gym_tracker`` (``GYM_TRACKER_DIR`` overrides it), shared by every profile.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
from collections import Counter
from pathlib import Path
from typing import Any, Optional

import yaml

from .people import REGISTRY, People, Person, shared_sessions
from .store import GymError
from .tracker import Tracker

logger = logging.getLogger(__name__)

AUX_TASK = "gym_tracker"

TOOLS = [
    {
        "name": "gym_log",
        "description": (
            "Log exercise whenever the person you're talking with mentions exercise they've done, even in "
            "passing: a lift (\"75 kg on chest flys\", \"3 sets of 10 at "
            "80 on leg press\"), cardio (\"rode 22 km\", \"20 minutes on the rower\"), body weight, or just that "
            "they exercised (\"went to the gym\"). Pass their words in said; the exercise is matched to the ones "
            "they already have (or made new) for you. Weights are kg unless they say pounds; today unless they "
            "give a day. Also fixes the last entry (action fix_last, with the corrected fields), deletes it "
            "(action delete_last, \"scratch that\"), or names the workout they just did when they ask "
            "(action name_workout with their workout_name, \"call that workout B\"; for other days use "
            "gym_exercises). Reply with the result's say line."),
        "parameters": {
            "type": "object",
            "properties": {
                "said": {"type": "string", "description": "What they said about it, in their words."},
                "exercise": {"type": "string", "description": "The exercise, if you know it (e.g. 'chest fly')."},
                "weight": {"type": "number"},
                "weight_unit": {"type": "string", "enum": ["kg", "lb"]},
                "reps": {"type": "integer"},
                "sets": {"type": "integer"},
                "distance": {"type": "number"},
                "distance_unit": {"type": "string", "enum": ["km", "m", "mi"]},
                "minutes": {"type": "number"},
                "when": {"type": "string", "description": "Only if not today: 'yesterday', 'tuesday' or YYYY-MM-DD."},
                "action": {"type": "string", "enum": ["log", "fix_last", "delete_last", "name_workout"],
                           "description": "log (default), fix_last, delete_last or name_workout."},
                "workout_name": {"type": "string", "description": "For name_workout: e.g. 'Workout B', 'Leg day'."},
                "person": {"type": "string",
                           "description": "Only when logging for someone else, or when you don't know who's "
                                          "speaking: their name."},
            },
            "required": ["said"],
        },
    },
    {
        "name": "gym_query",
        "description": (
            "Answer questions about someone's exercise log: one workout (workout: a day's exercises grouped, "
            "with its name; ago 2 for the one before last, workout to find a named one like 'B', period for a "
            "day like 'tuesday'), several (workouts: e.g. last week's, each grouped by day), how an "
            "exercise is going (summary: last, best, trend), history, personal bests, days exercised and streak, totals (km, time, sessions, kg lifted), "
            "body measurements, or their list of exercises. Their own log unless person names someone who "
            "shares theirs, or 'everyone' to compare."),
        "parameters": {
            "type": "object",
            "properties": {
                "what": {"type": "string",
                         "enum": ["summary", "workout", "workouts", "history", "best", "days", "totals", "measurements", "exercises"]},
                "exercise": {"type": "string",
                             "description": "One exercise (any name they use for it), or for measurements the "
                                            "kind ('body weight'). Leave out for everything."},
                "period": {"type": "string",
                           "description": "week, month, year, all, this week, last month, 'last 3 months', "
                                          "'since 2026-11-01'..."},
                "ago": {"type": "integer", "description": "For workout: 1 the last (default), 2 the one before..."},
                "workout": {"type": "string", "description": "A workout's name, e.g. 'B' or 'Leg day'."},
                "person": {"type": "string", "description": "Someone else's name, or 'everyone'. Leave out for theirs."},
            },
        },
    },
    {
        "name": "gym_exercises",
        "description": (
            "Sort out names in someone's log when they ask: name workouts (\"call Tuesday's workout B\", "
            "\"name the one from two days ago leg day\"), rename an exercise, merge two that are the same "
            "(\"pec deck is just chest fly\"), split one apart, add another name for one, change a category, or "
            "undo the last change. Pass their words as request. If the result has a question, ask them it word "
            "for word, then call again with their answer as request and the question as asked. With no request "
            "it lists their exercises."),
        "parameters": {
            "type": "object",
            "properties": {
                "request": {"type": "string", "description": "What they asked, in their words."},
                "asked": {"type": "string", "description": "The question you asked them, when request is their answer."},
                "person": {"type": "string", "description": "Only when you don't know who's speaking: their name."},
            },
        },
    },
]


# ── where things are ───────────────────────────────────────────────────────

def hermes_root() -> Path:
    try:
        from hermes_constants import get_default_hermes_root
        return Path(get_default_hermes_root())
    except Exception:
        return Path.home() / ".hermes"


def data_dir() -> Path:
    return Path(os.environ.get("GYM_TRACKER_DIR") or hermes_root() / "gym_tracker")


def profile() -> str:
    try:
        from hermes_constants import get_hermes_home
        home = get_hermes_home()
        return "default" if home.name == ".hermes" else home.name
    except Exception:
        return "default"


def session_env(name: str) -> str:
    try:
        from gateway.session_context import get_session_env
        return get_session_env(name, "") or ""
    except Exception:
        return os.environ.get(name, "")


_LOCK = threading.Lock()


def tracker() -> Tracker:
    """One tracker per data folder for the whole process, shared by every profile's copy of the plugin."""
    key = "_hermes_gym_tracker_trackers"
    with _LOCK:
        holder = sys.modules.get(key)
        if holder is None:
            import types
            holder = types.ModuleType(key)
            holder.trackers = {}
            sys.modules[key] = holder
        folder = data_dir()
        if str(folder) not in holder.trackers:
            holder.trackers[str(folder)] = Tracker(folder, People(hermes_root() / REGISTRY), ask=ask_helper)
        return holder.trackers[str(folder)]


# ── the helper's model call ────────────────────────────────────────────────

def _profile_config() -> dict:
    try:
        from hermes_constants import get_hermes_home
        return yaml.safe_load((get_hermes_home() / "config.yaml").read_text(encoding="utf-8")) or {}
    except Exception:
        return {}


def background_slot(config: dict) -> Optional[int]:
    """The llama-server slot the profile's other background tasks are pinned to, if they are, so the
    helper doesn't evict the conversation's cache from the main slot. None if unpinned."""
    slots = Counter()
    for block in (config.get("auxiliary") or {}).values():
        if isinstance(block, dict):
            slot = (block.get("extra_body") or {}).get("id_slot")
            if isinstance(slot, int):
                slots[slot] += 1
    return slots.most_common(1)[0][0] if slots else None


def ask_helper(messages: list[dict]) -> str:
    """Run the filing helper as Hermes' ``gym_tracker`` background task."""
    from agent.auxiliary_client import call_llm

    config = _profile_config()
    own = ((config.get("auxiliary") or {}).get(AUX_TASK) or {})
    extra = None
    if "id_slot" not in (own.get("extra_body") or {}):
        slot = background_slot(config)
        extra = {"id_slot": slot} if slot is not None else None
    response = call_llm(task=AUX_TASK, messages=messages, temperature=0, max_tokens=1500, timeout=120,
                        extra_body=extra)
    try:
        return response.choices[0].message.content or ""
    except (AttributeError, IndexError, TypeError):
        return str(response or "")


# ── who is talking ─────────────────────────────────────────────────────────

def on_turn(session_id: str = "", user_message: str = "", platform: str = "", sender_id: str = "", **_: Any) -> None:
    """``pre_llm_call``: note who is behind this conversation's turn, for the tools. Adds nothing to the prompt."""
    try:
        t = tracker()
        person = t.people.resolve(str(sender_id or ""), platform or "", profile(), user_message or "")
        shared_sessions().note(session_id, person, platform or "", user_message or "")
    except Exception:
        logger.debug("gym-tracker: couldn't note the turn's person", exc_info=True)


def current(session_id: str) -> tuple[Optional[Person], str]:
    """``(person or None, platform)`` for a tool call."""
    t = tracker()
    hit = shared_sessions().lookup(session_id)
    if hit is not None:
        pid, platform = hit
        return t.people.get(pid) if pid else None, platform
    platform = session_env("HERMES_SESSION_PLATFORM") or session_env("HERMES_SESSION_SOURCE") or "cli"
    author = session_env("HERMES_SESSION_ACTOR_ID") or session_env("HERMES_SESSION_USER_ID")
    return t.people.resolve(author, platform, profile()), platform


def _for(t: Tracker, speaker: Optional[Person], name: str, session_id: str = "") -> Person:
    """Whose log a change goes to: the speaker's, or the named person's. A name must have been said in
    the conversation (\"it's Dean\", \"log this for Dean\"), so the agent can't fill one in by guessing."""
    if name and not (speaker and t.people.find(name) and t.people.find(name).id == speaker.id):
        person = t.people.find(name)
        if person is None:
            known = ", ".join(p.name for p in t.people.all())
            raise GymError(f"don't know anyone called {name}" + (f" (the household: {known})" if known else ""))
        if shared_sessions().lookup(session_id) is not None and not shared_sessions().mentioned(session_id, person):
            raise GymError(f"{person.name} hasn't been named in this conversation: ask who this is for, in "
                           "your own words, and don't assume")
        return person
    if name:
        return speaker
    if speaker is None:
        introduced = shared_sessions().introduced(session_id, t.people.all())
        if introduced is not None:
            return introduced
        raise GymError("nobody has been recognised: ask them who they are before logging (don't assume), "
                       "then call again with person set to the name they give")
    return speaker


# ── handlers ───────────────────────────────────────────────────────────────

def _reply(fn, failed: str = ""):
    """Wrap a tool: JSON out, and errors as ``{"success": false, "error": failed + message}``."""
    def handle(args: dict, session_id: str = "", **_: Any) -> str:
        try:
            return json.dumps({"success": True, **fn(args or {}, session_id or session_env("HERMES_SESSION_ID"))},
                              ensure_ascii=False)
        except Exception as exc:
            # Hermes imports the plugin once per profile, and every copy shares one tracker: an error
            # raised by another copy's code is that copy's GymError class, so match it by name.
            if type(exc).__name__ == "GymError":
                return json.dumps({"success": False, "error": failed + str(exc)}, ensure_ascii=False)
            logger.warning("gym-tracker: tool failed", exc_info=True)
            return json.dumps({"success": False, "error": f"gym tracker error: {exc}"}, ensure_ascii=False)
    return handle


def _num(value: Any) -> Optional[float]:
    try:
        return None if value in (None, "") else float(value)
    except (TypeError, ValueError):
        return None


def gym_log(args: dict, session_id: str) -> dict:
    t = tracker()
    speaker, platform = current(session_id)
    person = _for(t, speaker, str(args.get("person") or ""), session_id)
    action = (args.get("action") or "log").strip().lower()
    if action == "delete_last":
        return t.delete_last(person)
    if action == "name_workout":
        name = str(args.get("workout_name") or "")
        from .tracker import said_name
        if shared_sessions().lookup(session_id) is not None and not said_name(name, shared_sessions().words(session_id)):
            raise GymError(f"they didn't call it {name or 'anything'}: only name a workout when they ask, with "
                           "the name they give")
        return t.name_workout(person, name, str(args.get("when") or ""))
    fields = dict(exercise=str(args.get("exercise") or ""), weight=_num(args.get("weight")),
                  weight_unit=str(args.get("weight_unit") or ""), reps=_num(args.get("reps")),
                  sets=_num(args.get("sets")), distance=_num(args.get("distance")),
                  distance_unit=str(args.get("distance_unit") or ""), minutes=_num(args.get("minutes")),
                  when=str(args.get("when") or ""))
    if action == "fix_last":
        return t.fix_last(person, str(args.get("said") or ""), **fields)
    return t.log(person, str(args.get("said") or ""), source=f"{profile()}/{platform}",
                 logged_by=speaker.id if speaker and speaker.id != person.id else "", session=session_id, **fields)


@_reply
def gym_query(args: dict, session_id: str) -> dict:
    t = tracker()
    speaker, _ = current(session_id)
    return t.query(speaker, person=str(args.get("person") or ""), exercise=str(args.get("exercise") or ""),
                   what=str(args.get("what") or "summary"), period=str(args.get("period") or ""),
                   ago=int(_num(args.get("ago")) or 1), workout=str(args.get("workout") or ""))


@_reply
def gym_exercises(args: dict, session_id: str) -> dict:
    t = tracker()
    speaker, _ = current(session_id)
    # Only the person themselves can rearrange their names; an unknown voice may name itself.
    named = str(args.get("person") or "")
    if speaker is not None and named and t.people.find(named) and t.people.find(named).id != speaker.id:
        raise GymError("only they can change their own exercise names")
    person = _for(t, speaker, named if speaker is None else "", session_id)
    return t.manage(person, str(args.get("request") or ""), asked=str(args.get("asked") or ""))


# A small model can read a refusal as done; the first words of the error say plainly that it wasn't.
gym_log = _reply(gym_log, failed="NOT LOGGED: ")

HANDLERS = {"gym_log": gym_log, "gym_query": gym_query, "gym_exercises": gym_exercises}
