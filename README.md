# Gym tracker for Hermes

A personal exercise log for each person in the household, kept by
[Hermes Agent](https://github.com/NousResearch/hermes-agent). Say what you did, in your own words, from
any agent you talk to. It's filed under the right exercise, and you can ask how you're going.

> "I just did 75 kg on chest flys." → *Logged chest fly, 75 kg. Up 5 kg on last time (70 kg).*
>
> "3 sets of 10 at 80 on the leg press, then 20 minutes on the rower." → *Logged leg press, 3 × 10 at 80 kg; rowing, 20 min.*
>
> "Rode 22 km yesterday." · "Went to the gym this morning." · "I weighed 82 kilos today."
>
> "Actually that was 80, not 75." · "Scratch that." · "Call that workout B." · "Name Tuesday's workout leg day."
>
> "The pec deck is the same as chest fly." · "Call it incline press from now on." · "Undo that."
>
> "What was my last workout?" · "What was the workout 2 times ago?" · "When did I last do workout B?" ·
> "Can I have last week's workouts?" · "What did I do on Tuesday?" · "How are my chest flys going?" · "How many days did I train this month?" · "How far did I ride this week?"

## What you get

- **One log per person, wherever they talk.** The same person on a speaker, on Telegram and in their own
  profile has one log. Data for every profile sits in one SQLite file.
- **Nothing is required except that you exercised.** Weight, reps, sets, distance and time are recorded
  when you give them, and never guessed. "Went to the gym" counts as a day exercised.
- **Names sort themselves out.** "Chest flys", "chest fly" and "chest flies" are one exercise. A new name
  for a known movement is filed under that movement and remembered, so it's instant next time. A
  different movement gets its own exercise, with a category (chest, legs, cardio…). There's no starter
  list: the exercises grow from what you say.
- **It tells you when something changed:** a new best, up or down on last time, more reps at the same
  weight, or a first time.
- **Careful with your history.** Renames keep the old name working. A merge that might combine two
  different movements is checked with you first. Every rename, merge, split and deletion can be undone.
- **Private by default.** Each person can choose to let the household see their log, and then compare.
- **Units:** weights in kg, distances in km, times in minutes. Pounds and miles are converted when you
  use them.
- **Any day:** today unless you say otherwise ("yesterday", "last Tuesday", "on the 3rd"). Never a
  future day.

## Install

```sh
hermes plugins install https://github.com/JesseCake/hermes_gym_tracker   # or link a checkout into ~/.hermes/plugins
hermes plugins enable gym-tracker                                         # once per profile: hermes -p <profile> plugins enable gym-tracker
```

Enabling also adds the `gym_tracker` toolset to the profile's platforms. Restart the gateway, or start
a new session, for the tools to appear. Nothing else is needed: the database is created on first use.

**Who's who** comes from the household's people registry,
`~/.hermes/supernova_memory/people.yaml`, kept by the
[supernova-memory](https://github.com/JesseCake/hermes_supernova_memory) plugin
(`hermes supernova-memory people add Jesse --profile default --account telegram:123456789`). It lists
each person's own profiles and chat accounts. Without that registry, each profile is one person.

## How it works

### Who is talking

At the start of every turn the plugin notes who sent the message (the `pre_llm_call` hook). In order:

1. **On the household speakers** (`supernova_satellite`): the `[Identified by voice: Name]` tag that the
   speakers' voice ID adds. The tag is trusted there only.
2. **A chat account** listed for someone (`telegram:123456789`).
3. **The profile's owner** (their own profile on the desktop, the web UI or the command line).
4. **Nobody**, for an unrecognised voice on a speaker. Then the tool refuses until the person says who
   they are. "It's Dean" or "Dean here" is picked up from their words even if the agent doesn't pass it
   on.

When the agent names someone itself (logging for someone else, or for an unrecognised voice), that
name must have been said in the conversation. An agent can't log for a person by guessing.

### Logging

The agent calls `gym_log` with the person's words (`said`) and, if it can, what it understood
(exercise, weight, reps…). Then:

1. **A known exercise** (an exact name, another name for it, or a close spelling) is stored straight
   away, with no model call.
2. **Anything else goes to the filing helper:** one short call to the model that gets the words, today's
   date and the person's exercise list. It returns plain JSON:
   - which exercise each thing is: an existing one, or a new one with a category and kind;
   - the numbers and units as said;
   - the day;
   - any body measurements.

   It splits "10 at 80, then 8 at 85" into one entry per set. When two exercises fit equally, it
   picks one and the reply mentions the other.
3. **The code checks the helper's answer before storing:**
   - every number must appear in what was said, in digits or words ("twenty five", "a hundred and ten");
   - units are converted by the code, never the model;
   - days can't be in the future;
   - impossible values are dropped.

   Anything that fails is left out and listed in the reply. If the helper is down or answers
   nonsense, the entry is still stored, with the words as a note, so nothing is lost.
4. **The reply has a `say` line** for the agent: what was logged, any change against earlier days, and
   how a new name was filed ("filed pec deck as chest fly").

The helper runs as its own background task, `auxiliary.gym_tracker` in config.yaml, so it never touches
the conversation and can have its own model. If the profile's other background tasks are pinned to a
llama-server slot (`extra_body.id_slot`), the helper uses the same slot unless you give it its own
setting. A helper call takes a few seconds; a known exercise adds nothing.

### Fixing things

- **"Actually that was 80":** `gym_log` with `action: fix_last` changes the most recent entry.
- **"Scratch that":** `action: delete_last` removes it. Undo brings it back.
- **Names:** `gym_exercises` passes the request to the helper, which sees each exercise with a summary
  of its log (entries, weight range, last day). Then it acts or asks:
  - **renames, extra names, categories and undo** are done when the request is clear;
  - **merges are checked.** The helper asks instead of merging when the names suggest different
    variations (incline or flat, dumbbell or cable or machine, seated or standing…), when the categories
    differ, or when the weights are clearly different. The code checks again before any merge: even if
    the helper says merge, a risky one comes back as a question first.

    > *Just checking before I merge incline bench press into bench press: the names sound like different
    > variations; Incline bench press has been 60 kg and bench press 90 kg. Merging combines their
    > histories. Are they the same exercise?*

    The agent asks the question word for word and passes the answer back with the question.
  - **"No, pec deck is its own thing"** splits it: entries logged under that name move back to their
    own exercise.

### Workouts

A workout is a day: everything logged that day, grouped by exercise. You can name it at the end ("call
that workout B", through `gym_log`) or later ("name Tuesday's workout leg day, and the one before B",
through `gym_exercises`, whose helper sees your recent workouts by day). A workout only gets a name you
gave: one the agent makes up is refused. "Workout B", "workout b" and "B" are one name. Renaming a day is fine, and "undo that"
reverts it. Named workouts can then be found by name ("when did I last do B?"), with the B before it
alongside to compare.

### Questions

`gym_query` answers from the log; the model only puts it into words.

| `what` | Gives |
| --- | --- |
| `summary` (default) | One exercise: times done, first and last, best ever, trend. Everything: days exercised, exercises done, streak |
| `workout` | One workout: everything done that day, grouped by exercise with each set, its name, what changed against earlier days, and the workout before. The last one by default; `ago: 2` for the one before; `workout: "B"` for the latest one with that name (and the B before it, to compare); a period (`yesterday`, `tuesday`, `2026-12-03`) for a day |
| `workouts` | Every workout in a period (default the last 7 days; `last week`, `this month`…), one block per day: name, and each exercise's sets. `workout` narrows it to one name |
| `history` | Entries in a period |
| `best` | Personal bests (weight, distance, time, reps) and when |
| `days` | Days exercised in a period, the current streak, the last day |
| `totals` | Sessions, km, time, reps and kg lifted, per exercise or per week for one exercise |
| `measurements` | Body weight and other measurements |
| `exercises` | The person's exercises, with categories and other names |

Periods: `week`, `month`, `year`, `all`, `this week`, `last month`, `last 3 months`, `since 2026-11-01`,
`2026-11-01..2026-11-30`.

### Privacy

Each person's log is private unless they share it:

```sh
hermes gym sharing                  # who shares
hermes gym sharing jesse household  # let the household see Jesse's log (and compare: "who rode further?")
hermes gym sharing jesse private
```

The setting is stored in `~/.hermes/gym_tracker/settings.yaml`, shared by every profile. Only the
command line changes it, not the agents. Only the person can rename or merge their own exercises.

**This privacy is enforced in the tools.** An agent that also has file or code tools runs as the same
system user and can open the database directly, as it can any other file in `~/.hermes`. The tools tell
the agent not to. For a real barrier, leave the terminal and code tools off the profiles that others use.

## Storage

`~/.hermes/gym_tracker/gym.db` (SQLite). Everything belongs to one person:

| Table | Holds |
| --- | --- |
| `exercises` | Name, category (chest, back, legs, shoulders, arms, core, full body, cardio, flexibility, sport, other), kind (strength, bodyweight, cardio, timed, other). A merged one stays, pointing at the exercise it went into, so the merge can be undone |
| `aliases` | Every name that leads to an exercise, its own included, compared lowercase and singular |
| `entries` | Day, exercise (none for "I exercised"), weight kg, reps, sets, distance km, duration s, the words said, where they were said, and the name used, so a split knows what to move |
| `measurements` | Day, kind (body weight, waist…), value, unit |
| `workouts` | A name for a day's workout, if given |
| `changes` | Each rename, merge, split, deletion and workout name, with what's needed to undo it |

Set `GYM_TRACKER_DIR` to keep the data somewhere else. Set it in the gateway's environment if the
agents run in the gateway.

## Command line

```sh
hermes gym exercises [person]                          # exercises, categories, other names, counts
hermes gym history [person] [exercise] [--period all]  # the log
hermes gym export [person] [-o log.csv]                # everything as CSV
hermes gym sharing [person private|household]
```

`person` defaults to the owner of the profile the command runs in.

## Files

| File | What it does |
| --- | --- |
| `__init__.py` | Registers the tools, the turn hook, the helper's background task and the command |
| `tools.py` | Tool definitions, who is talking, the helper's model call |
| `tracker.py` | Logging, corrections, names (with the merge check), questions, sharing |
| `helper.py` | The helper's instructions and reading its JSON |
| `store.py` | The database, name matching, undo |
| `people.py` | The people registry and who's behind each conversation |
| `units.py` | kg, km, seconds, and the numbers in what was said |
| `cli.py` | `hermes gym` |

Tests: `python -m pytest tests` (they use a stand-in for the helper, not a model).

## Troubleshooting

| Symptom | Why, and what to do |
| --- | --- |
| "Nobody has been recognised" on a speaker | Voice ID didn't know the voice. The person says who they are and it's logged for them |
| Logged under the wrong exercise | "No, that's its own exercise" splits it; "pec deck is chest fly" merges; "undo that" reverts |
| A number wasn't logged | It wasn't in what was said (`left_out` in the result says so); fix with "actually it was 80" |
| Others can't see a log | It's private: `hermes gym sharing <person> household` |
| The tools don't appear | `hermes -p <profile> plugins enable gym-tracker`, then a new session or a gateway restart |
