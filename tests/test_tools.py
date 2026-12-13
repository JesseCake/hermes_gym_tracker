"""The Hermes side: who the tools act for."""

from __future__ import annotations

import json

from conftest import plugin

tools = plugin("tools")


def test_tools_act_for_whoever_the_turn_hook_saw(gym, helper, monkeypatch):
    monkeypatch.setattr(tools, "tracker", lambda: gym)
    monkeypatch.setattr(tools, "profile", lambda: "voice")
    tools.on_turn(session_id="s1", user_message="[Identified by voice: Dean] 40 on flys", platform="supernova_satellite")
    helper.answers.append({"entries": [{"exercise": "Chest fly", "weight": 40}]})
    out = json.loads(tools.gym_log({"said": "40 on flys"}, session_id="s1"))
    assert out["success"] and out["person"] == "Dean"

    tools.on_turn(session_id="s2", user_message="40 on flys", platform="supernova_satellite")
    out = json.loads(tools.gym_log({"said": "40 on flys"}, session_id="s2"))
    assert not out["success"] and "ask them who they are" in out["error"]
    out = json.loads(tools.gym_log({"said": "40 on flys", "person": "Jesse"}, session_id="s2"))
    assert not out["success"] and "hasn't been named" in out["error"]      # the agent guessed
    tools.on_turn(session_id="s2", user_message="It's Jesse", platform="supernova_satellite")
    helper.answers.append({"entries": [{"exercise": "Chest fly", "weight": 40}]})
    out = json.loads(tools.gym_log({"said": "40 on flys", "person": "Jesse"}, session_id="s2"))
    assert out["person"] == "Jesse"


def test_only_the_person_can_rearrange_their_names(gym, monkeypatch):
    monkeypatch.setattr(tools, "tracker", lambda: gym)
    monkeypatch.setattr(tools, "profile", lambda: "supernova---dean")
    tools.on_turn(session_id="s3", user_message="merge Jesse's flys", platform="cli")
    out = json.loads(tools.gym_exercises({"request": "merge flys", "person": "Jesse"}, session_id="s3"))
    assert not out["success"] and "only they" in out["error"]


def test_the_helper_uses_the_background_slot():
    config = {"auxiliary": {"title_generation": {"extra_body": {"id_slot": 1}},
                            "vision": {"extra_body": {"id_slot": 1}}, "compression": {}}}
    assert tools.background_slot(config) == 1
    assert tools.background_slot({}) is None


def test_an_error_from_another_copy_of_the_plugin_is_passed_on(monkeypatch):
    class GymError(Exception):                     # another profile's copy of the class
        pass

    def boom(args, session_id):
        raise GymError("Jesse keeps their log private")

    out = json.loads(tools._reply(boom)({}, session_id="s"))
    assert out == {"success": False, "error": "Jesse keeps their log private"}



def test_someone_who_says_who_they_are_is_logged_for(gym, helper, monkeypatch):
    monkeypatch.setattr(tools, "tracker", lambda: gym)
    monkeypatch.setattr(tools, "profile", lambda: "voice")
    tools.on_turn(session_id="s4", user_message="It's Dean here. Did 40 minutes of yoga", platform="supernova_satellite")
    helper.answers.append({"entries": [{"exercise": "Yoga", "minutes": 40}]})
    out = json.loads(tools.gym_log({"said": "Did 40 minutes of yoga"}, session_id="s4"))
    assert out["person"] == "Dean"
    tools.on_turn(session_id="s5", user_message="Dean and I did yoga", platform="supernova_satellite")
    out = json.loads(tools.gym_log({"said": "did yoga"}, session_id="s5"))
    assert out["error"].startswith("NOT LOGGED: nobody has been recognised")



def test_a_workout_name_must_come_from_them(gym, helper, monkeypatch):
    monkeypatch.setattr(tools, "tracker", lambda: gym)
    monkeypatch.setattr(tools, "profile", lambda: "default")
    tools.on_turn(session_id="s6", user_message="did 100 on squats", platform="cli")
    helper.answers.append({"entries": [{"exercise": "Squat", "weight": 100}]})
    tools.gym_log({"said": "did 100 on squats"}, session_id="s6")
    out = json.loads(tools.gym_log({"said": "", "action": "name_workout", "workout_name": "Leg day"}, session_id="s6"))
    assert out["error"].startswith("NOT LOGGED: they didn't call it Leg day")
    tools.on_turn(session_id="s6", user_message="call that workout B", platform="cli")
    out = json.loads(tools.gym_log({"said": "", "action": "name_workout", "workout_name": "Workout B"}, session_id="s6"))
    assert out["say"] == "Named today's workout Workout B."
