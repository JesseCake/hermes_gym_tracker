"""``hermes gym``: look at someone's log, export it, and set who shares theirs.

    hermes gym exercises [person]
    hermes gym history [person] [exercise] [--period month]
    hermes gym export [person] [-o file.csv]
    hermes gym sharing [person private|household]

``person`` defaults to the owner of the profile the command runs in.
"""

from __future__ import annotations

import argparse
import sys

from .store import GymError
from .tracker import SHARING_LEVELS


def register_cli(parser: argparse.ArgumentParser) -> None:
    subs = parser.add_subparsers(dest="gym_command")
    p = subs.add_parser("exercises", help="List someone's exercises")
    p.add_argument("person", nargs="?", default="")
    p = subs.add_parser("history", help="Show someone's log")
    p.add_argument("person", nargs="?", default="")
    p.add_argument("exercise", nargs="?", default="")
    p.add_argument("--period", default="", help="week, month, all, 'last 3 months'... (default: a month)")
    p = subs.add_parser("export", help="Write someone's whole log as CSV")
    p.add_argument("person", nargs="?", default="")
    p.add_argument("-o", "--out", default="", help="File to write (default: print it)")
    p = subs.add_parser("sharing", help="Show or set who lets the household see their log")
    p.add_argument("person", nargs="?", default="")
    p.add_argument("level", nargs="?", choices=SHARING_LEVELS)
    parser.set_defaults(func=dispatch)


def _person(t, name: str):
    from .tools import profile
    person = t.people.find(name) if name else t.people.owner_of(profile())
    if person is None:
        raise GymError(f"don't know {name!r}" if name else "this profile has no owner: name the person")
    return person


def dispatch(args: argparse.Namespace) -> int:
    from .tools import tracker
    t = tracker()
    try:
        command = getattr(args, "gym_command", None)
        if command == "exercises":
            person = _person(t, args.person)
            rows = t.store.exercises(person.id)
            print(f"{person.name}: {len(rows)} exercises")
            for e in rows:
                aliases = f"  (also {', '.join(e['aliases'])})" if e["aliases"] else ""
                print(f"  {e['name']:<28} {e['category']:<11} {e['kind']:<10} {e['entries']:>4} entries"
                      f"{'  last ' + e['last'] if e['last'] else ''}{aliases}")
        elif command == "history":
            person = _person(t, args.person)
            result = t.query(person, exercise=args.exercise, what="history", period=args.period)
            print(f"{person.name}, {result['period']}: {result['count']} entries")
            for e in result["entries"]:
                print(f"  {e['day']}  {e.get('exercise') or result['exercise']:<28} {e['did']}")
        elif command == "export":
            person = _person(t, args.person)
            text = t.export_csv(person)
            if args.out:
                with open(args.out, "w", encoding="utf-8", newline="") as f:
                    f.write(text)
                print(f"Wrote {person.name}'s log to {args.out}")
            else:
                sys.stdout.write(text)
        elif command == "sharing":
            if args.level:
                person = _person(t, args.person)
                t.sharing.set(person.id, args.level)
                print(f"{person.name}'s log is now {args.level}")
            else:
                for p in t.people.all() or [_person(t, args.person)]:
                    print(f"  {p.name:<16} {t.sharing.level(p.id)}")
        else:
            print(__doc__)
        return 0
    except GymError as exc:
        print(f"gym: {exc}", file=sys.stderr)
        return 1
