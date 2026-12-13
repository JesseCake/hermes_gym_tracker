"""The tracker with a scripted helper: logging, history, names, privacy."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from conftest import plugin

store = plugin("store")
units = plugin("units")
tracker = plugin("tracker")
people_mod = plugin("people")
GymError = store.GymError


def entry(exercise, **numbers):
    return {"entries": [{"exercise": exercise, "new": True, "category": "chest", "kind": "strength",
                         "name_used": exercise.lower() if exercise else None, **numbers}]}


# ── words and numbers ──────────────────────────────────────────────────────

def test_names_compare_without_plurals_or_punctuation():
    assert store.name_key("Chest Flys") == store.name_key("chest-fly") == store.name_key("the chest flies") == "chest fly"
    assert store.name_key("Leg presses") == "leg press"


def test_numbers_said_in_digits_or_words():
    assert {3, 10, 80} <= units.numbers_in("3 sets of 10 at 80kg")
    assert 25 in units.numbers_in("twenty five minutes")
    assert 110 in units.numbers_in("a hundred and ten kilos")
    assert units.to_kg(165, "lb") == 74.84
    assert units.to_km(5, "mi") == 8.047


def test_days_and_periods():
    ref = store.today()
    assert tracker.parse_day("yesterday", ref) == ref - timedelta(days=1)
    tuesday = tracker.parse_day("last tuesday", ref)
    assert tuesday.weekday() == 1 and 1 <= (ref - tuesday).days <= 7
    since, until, words = tracker.parse_period("last 3 months", ref)
    assert (until - since).days == 89


# ── logging ────────────────────────────────────────────────────────────────

def test_first_log_goes_through_the_helper_and_makes_the_exercise(gym, jesse, helper):
    helper.answers.append(entry("Chest fly", weight=75))
    out = gym.log(jesse, "I just did 75kg on chest flys")
    assert out["say"] == "Logged chest fly, 75 kg. First time logged."
    assert [e["name"] for e in gym.store.exercises("jesse")] == ["Chest fly"]
    assert "chest flys" in helper.sent[0][1]["content"]


def test_a_known_exercise_is_logged_without_the_helper_and_progress_is_said(gym, jesse, helper):
    helper.answers.append(entry("Chest fly", weight=70, date=str(store.today() - timedelta(days=3))))
    gym.log(jesse, "70 on chest fly three days ago")
    out = gym.log(jesse, "75 on chest flys", exercise="chest flys", weight=75)
    assert helper.answers == [] and len(helper.sent) == 1          # no second helper call
    assert out["changes"] == ["new best weight: 75 kg, beating 70 kg"]
    out = gym.log(jesse, "72.5 on chest fly", exercise="Chest fly", weight=72.5, when="tomorrow")
    assert out["say"].startswith("Logged chest fly, 72.5 kg")


def test_up_and_down_on_last_time(gym, jesse, helper):
    ref = store.today()
    for days_ago, kg in ((10, 90), (5, 80)):
        gym.log(jesse, f"{kg} on bench", exercise="Bench press", weight=kg, when=str(ref - timedelta(days=days_ago))) \
            if gym.store.find("jesse", "bench press") else (helper.answers.append(entry("Bench press", weight=kg, date=str(ref - timedelta(days=days_ago)))),
                                                             gym.log(jesse, f"{kg} on bench"))
    out = gym.log(jesse, "85 on bench", exercise="bench press", weight=85)
    assert out["changes"] == ["up 5 kg on last time (80 kg)"]


def test_a_number_that_was_not_said_is_left_out(gym, jesse, helper):
    helper.answers.append(entry("Leg press", weight=120, reps=10))
    out = gym.log(jesse, "did leg press, ten reps")
    assert out["logged"][0] == {"id": out["logged"][0]["id"], "exercise": "Leg press", "day": str(store.today()), "reps": 10}
    assert out["left_out"] == ["weight 120 (not in what was said)"]


def test_pounds_are_stored_as_kg(gym, jesse, helper):
    helper.answers.append(entry("Deadlift", weight=225, weight_unit="lb"))
    out = gym.log(jesse, "deadlifted 225 pounds")
    assert out["logged"][0]["weight_kg"] == 102.06


def test_a_new_name_for_an_exercise_becomes_an_alias(gym, jesse, helper):
    helper.answers.append(entry("Chest fly", weight=60))
    gym.log(jesse, "60 on chest fly")
    helper.answers.append({"entries": [{"exercise": "Chest fly", "new": False, "name_used": "pec deck", "weight": 65}]})
    out = gym.log(jesse, "65 on the pec deck")
    assert out["filed"] == ["filed pec deck as chest fly"]
    gym.log(jesse, "70 on the pec deck", exercise="pec deck", weight=70)   # found by alias: no helper
    assert len(helper.sent) == 2
    assert gym.store.exercises("jesse")[0]["entries"] == 3


def test_several_sets_in_one_go(gym, jesse, helper):
    helper.answers.append({"entries": [
        {"exercise": "Squat", "category": "legs", "kind": "strength", "weight": w, "reps": r}
        for w, r in ((80, 10), (85, 8), (90, 6))]})
    out = gym.log(jesse, "squats: 10 at 80, 8 at 85, then 6 at 90")
    assert out["say"] == "Logged squat, 10 reps at 80 kg; 8 reps at 85 kg; 6 reps at 90 kg. First time logged."
    assert len(out["logged"]) == 3


def test_just_exercising_counts(gym, jesse, helper):
    helper.answers.append({"entries": [{"exercise": None}]})
    out = gym.log(jesse, "went to the gym yesterday", when="yesterday")
    assert out["say"] == "Logged that you exercised for yesterday."
    assert gym.store.days("jesse") == [str(store.today() - timedelta(days=1))]


def test_nothing_is_lost_when_the_helper_fails(gym, jesse, helper):
    helper.answers.append("not json at all")
    out = gym.log(jesse, "did some boxing")
    assert out["say"] == "Logged that you exercised."
    assert gym.store.entries("jesse")[0]["note"] == "did some boxing"
    helper.answers.append("still not json")
    out = gym.log(jesse, "rowed 5k", exercise="Rowing", distance=5, distance_unit="km")
    assert out["say"].startswith("Logged rowing, 5 km")


def test_future_dates_become_today(gym, jesse, helper):
    helper.answers.append(entry("Plank", seconds=90, date=str(store.today() + timedelta(days=2))))
    out = gym.log(jesse, "90 second plank")
    assert out["logged"][0]["day"] == str(store.today())
    assert "in the future" in out["left_out"][0]


def test_body_weight(gym, jesse, helper):
    helper.answers.append({"entries": [], "measurements": [{"kind": "Body weight", "value": 180, "unit": "lb"}]})
    out = gym.log(jesse, "I weighed 180 pounds this morning")
    assert out["say"] == "Logged body weight 81.65 kg."
    assert gym.query(jesse, what="measurements", exercise="body weight")["measurements"][0]["value"] == 81.65


def test_fix_and_delete_the_last_entry(gym, jesse, helper):
    helper.answers.append(entry("Chest fly", weight=75))
    gym.log(jesse, "75 on chest fly")
    out = gym.fix_last(jesse, "actually that was 80", weight=80)
    assert out["say"] == "Changed that to chest fly, 80 kg."
    out = gym.delete_last(jesse)
    assert out["say"] == "Deleted chest fly 80 kg from today."
    assert gym.store.entries("jesse") == []
    helper.answers.append({"actions": [{"do": "undo"}]})
    gym.manage(jesse, "undo that")
    assert len(gym.store.entries("jesse")) == 1


# ── names ──────────────────────────────────────────────────────────────────

def _two(gym, jesse, helper, a=("Chest fly", 70), b=("Pec deck", 72.5)):
    for name, kg in (a, b):
        helper.answers.append(entry(name, weight=kg))
        gym.log(jesse, f"{kg} on {name}")


def test_a_clear_merge_happens_and_can_be_undone(gym, jesse, helper):
    _two(gym, jesse, helper)
    helper.answers.append({"actions": [{"do": "merge", "from": "Pec deck", "into": "Chest fly"}], "question": None})
    out = gym.manage(jesse, "pec deck is the same as chest fly")
    assert out["say"] == "Merged Pec deck into Chest fly (1 entry moved)."
    assert gym.store.find("jesse", "pec deck")["name"] == "Chest fly"
    helper.answers.append({"actions": [{"do": "undo"}]})
    gym.manage(jesse, "undo that merge")
    assert gym.store.find("jesse", "pec deck")["name"] == "Pec deck"
    assert [e["entries"] for e in gym.store.exercises("jesse")] == [1, 1]


def test_the_helper_can_ask_instead(gym, jesse, helper):
    _two(gym, jesse, helper)
    helper.answers.append({"actions": [], "question": "Is the pec deck the machine and chest fly the cables?"})
    out = gym.manage(jesse, "merge pec deck and chest fly")
    assert out["question"].startswith("Is the pec deck")
    assert "word for word" in out["next"]


def test_a_risky_merge_gets_a_question_even_if_the_helper_would_merge(gym, jesse, helper):
    _two(gym, jesse, helper, a=("Incline bench press", 60), b=("Bench press", 90))
    merge = {"actions": [{"do": "merge", "from": "Incline bench press", "into": "Bench press"}]}
    helper.answers.append(merge)
    out = gym.manage(jesse, "incline bench is just bench")
    assert "different variations" in out["question"] and "60 kg" in out["question"]
    assert len(gym.store.exercises("jesse")) == 2
    helper.answers.append(merge)                                   # they said yes
    out = gym.manage(jesse, "yes, same thing", asked=out["question"])
    assert out["done"][0].startswith("merged Incline bench press into Bench press")
    assert "You asked them" in helper.sent[-1][1]["content"]


def test_rename_keeps_the_old_name_working(gym, jesse, helper):
    _two(gym, jesse, helper)
    helper.answers.append({"actions": [{"do": "rename", "exercise": "Pec deck", "to": "Pec fly machine"}]})
    gym.manage(jesse, "call pec deck pec fly machine")
    assert gym.store.find("jesse", "pec deck")["name"] == "Pec fly machine"


def test_split_moves_the_entries_logged_under_that_name(gym, jesse, helper):
    helper.answers.append(entry("Chest fly", weight=70))
    gym.log(jesse, "70 on chest fly")
    helper.answers.append({"entries": [{"exercise": "Chest fly", "name_used": "pec deck", "weight": 45}]})
    gym.log(jesse, "45 on pec deck")
    helper.answers.append({"actions": [{"do": "split", "exercise": "Chest fly", "name": "pec deck"}]})
    out = gym.manage(jesse, "no, pec deck is its own thing")
    assert "1 entry moved" in out["say"]
    assert {e["name"]: e["entries"] for e in gym.store.exercises("jesse")} == {"Chest fly": 1, "Pec deck": 1}


def test_no_request_lists_the_exercises(gym, jesse, helper):
    _two(gym, jesse, helper)
    assert [e["name"] for e in gym.manage(jesse, "")["exercises"]] == ["Chest fly", "Pec deck"]


# ── questions and privacy ─────────────────────────────────────────────────

def test_summary_trend_and_streak(gym, jesse, helper):
    ref = store.today()
    helper.answers.append(entry("Cycling", distance=20, date=str(ref - timedelta(days=2))))
    gym.log(jesse, "rode 20 km two days ago")
    gym.log(jesse, "rode 22", exercise="cycling", distance=22, when="yesterday")
    gym.log(jesse, "rode 25", exercise="cycling", distance=25)
    s = gym.query(jesse, exercise="cycling")
    assert s["times"] == 3 and s["trend"] == "20 km to 25 km over 3 sessions (up 5 km)"
    assert gym.query(jesse, what="days")["streak_days"] == 3
    assert gym.query(jesse, what="totals", exercise="cycling")["totals"]


def test_logs_are_private_unless_shared(gym, jesse, dean, helper):
    helper.answers.append(entry("Cycling", distance=20))
    gym.log(jesse, "rode 20 km")
    with pytest.raises(GymError, match="private"):
        gym.query(dean, person="Jesse", exercise="cycling")
    with pytest.raises(GymError, match="private"):
        gym.query(None, person="Jesse")
    gym.sharing.set("jesse", "household")
    assert gym.query(dean, person="Jesse", exercise="cycling")["times"] == 1
    assert set(gym.query(dean, person="everyone")["compare"]) == {"Dean", "Jesse"}
    assert dean.id not in [e["person"] for e in gym.store.entries("jesse")]   # their logs stay apart


def test_each_person_has_their_own_exercises(gym, jesse, dean, helper):
    helper.answers += [entry("Chest fly", weight=75), entry("Chest fly", weight=40)]
    gym.log(jesse, "75 on chest fly")
    out = gym.log(dean, "40 on chest fly")
    assert out["changes"] == ["first time logged"]


# ── who is talking ─────────────────────────────────────────────────────────

def test_who_is_talking(gym):
    p = gym.people
    assert p.resolve("", "supernova_satellite", "voice", "[Identified by voice: Dean] I did 40 on flys").id == "dean"
    assert p.resolve("", "supernova_satellite", "voice", "I did 40 on flys") is None
    assert p.resolve("111", "telegram", "default", "[Identified by voice: Dean] hi").id == "jesse"
    assert p.resolve("", "cli", "supernova---dean").id == "dean"


def test_without_a_registry_the_profile_is_the_person(tmp_path):
    p = people_mod.People(tmp_path / "missing.yaml")
    assert p.resolve("", "cli", "default").id == "default"



def test_last_workout_is_one_day_grouped_by_exercise(gym, jesse, helper):
    ref = store.today()
    two_days = str(ref - timedelta(days=2))
    helper.answers.append(entry("Chest fly", weight=70, date=two_days))
    gym.log(jesse, "70 on chest fly two days ago")
    helper.answers.append({"entries": [
        {"exercise": "Chest fly", "weight": w, "reps": 10, "date": "yesterday"} for w in (72.5, 75)]
        + [{"exercise": "Rowing", "category": "cardio", "kind": "cardio", "minutes": 20, "date": "yesterday"}]})
    gym.log(jesse, "yesterday 10 at 72.5 and 10 at 75 on chest fly, then 20 minutes rowing", when="yesterday")
    w = gym.query(jesse, what="workout")
    assert w["when"] == "yesterday" and w["workout_before"] == two_days
    assert w["exercises"] == [
        {"exercise": "Chest fly", "did": ["10 reps at 72.5 kg", "10 reps at 75 kg"],
         "changes": ["new best weight: 75 kg, beating 70 kg"]},
        {"exercise": "Rowing", "did": ["20 min"], "changes": ["first time logged"]}]
    earlier = gym.query(jesse, what="workout", period=two_days)
    assert earlier["day"] == two_days and earlier["exercises"][0]["did"] == ["70 kg"]
    assert gym.query(jesse, what="workout", period="today")["workout"] is None
    overview = gym.query(jesse)                        # the default answer includes the last workout
    assert overview["last_workout"]["day"] == w["day"]
    assert overview["days_each_exercise_was_done"] == {"Chest fly": 2, "Rowing": 1}



def _three_days(gym, jesse, helper):
    ref = store.today()
    plan = [(4, [("Squat", 100), ("Leg press", 150)]), (2, [("Bench press", 80), ("Chest fly", 70)]),
            (0, [("Squat", 105), ("Leg press", 160)])]
    for days_ago, items in plan:
        day = str(ref - timedelta(days=days_ago))
        helper.answers.append({"entries": [{"exercise": n, "weight": w, "date": day} for n, w in items]})
        gym.log(jesse, " and ".join(f"{w} on {n}" for n, w in items), when=day)
    return ref


def test_naming_workouts_and_finding_them_again(gym, jesse, helper):
    ref = _three_days(gym, jesse, helper)
    assert gym.name_workout(jesse, "Workout A", when="4 days ago")["say"].startswith("Named ")
    gym.name_workout(jesse, "Workout B", when="2 days ago")
    out = gym.name_workout(jesse, "workout a")            # no day: the latest workout, today
    assert out["say"] == "Named today's workout Workout A."
    last = gym.query(jesse, what="workout")
    assert last["name"] == "Workout A" and [e["exercise"] for e in last["exercises"]] == ["Squat", "Leg press"]
    assert last["Workout A before that"]["day"] == str(ref - timedelta(days=4))
    assert gym.query(jesse, what="workout", ago=2)["name"] == "Workout B"
    found = gym.query(jesse, what="workout", workout="B")
    assert found["day"] == str(ref - timedelta(days=2))
    assert gym.query(jesse, what="workout", workout="C")["note"].endswith("Workout A, Workout B")
    week = gym.query(jesse, what="workouts", period="week")
    assert week["count"] == 3
    assert week["workouts"][1] == {"day": str(ref - timedelta(days=2)), "when": tracker.day_words(str(ref - timedelta(days=2)), ref),
                                   "name": "Workout B", "exercises": [{"exercise": "Bench press", "did": ["80 kg"]},
                                                                      {"exercise": "Chest fly", "did": ["70 kg"]}]}


def test_renaming_a_workout_can_be_undone(gym, jesse, helper):
    _three_days(gym, jesse, helper)
    gym.name_workout(jesse, "Leg day")
    assert gym.name_workout(jesse, "Workout A")["say"] == "Named today's workout Workout A (it was Leg day)."
    helper.answers.append({"actions": [{"do": "undo"}]})
    gym.manage(jesse, "undo that")
    assert gym.query(jesse, what="workout")["name"] == "Leg day"
    with pytest.raises(GymError, match="nothing is logged"):
        gym.name_workout(jesse, "Rest", when="yesterday")



def test_naming_earlier_workouts_through_the_helper(gym, jesse, helper):
    ref = _three_days(gym, jesse, helper)
    four, two = str(ref - timedelta(days=4)), str(ref - timedelta(days=2))
    helper.answers.append({"actions": [{"do": "name_workout", "day": four, "name": "Workout A"},
                                       {"do": "name_workout", "day": two, "name": "Workout B"},
                                       {"do": "name_workout", "day": str(ref), "name": "Leg day"}]})
    out = gym.manage(jesse, "name the workout from four days ago workout A, and two days ago workout B")
    assert len(out["done"]) == 2 and out["problems"] == ["Leg day isn't a name they gave"]
    assert "Squat" in helper.sent[-1][1]["content"] and four in helper.sent[-1][1]["content"]
    assert gym.query(jesse, what="workout", workout="b")["day"] == two
    assert tracker.parse_day("four days ago", ref) == ref - timedelta(days=4)
