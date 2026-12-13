"""Who is talking: the household's people registry, and the person behind each conversation.

The registry is the one the supernova-memory plugin keeps (``<hermes root>/supernova_memory/people.yaml``),
so a person is the same whether they talk through a speaker, Telegram or their own profile:

```yaml
people:
  jesse:
    name: Jesse
    profiles: [default]                 # chats in this profile are Jesse's unless someone else is identified
    accounts: ["telegram:123456789"]    # <platform>:<id> as Hermes reports the message author
```

This plugin only reads it. Without it (supernova-memory not installed), each profile is one person,
named after the profile.

Who wrote a message, in order:
1. on the speakers, the ``[Identified by voice: Name]`` tag their voice ID adds (trusted there only);
2. an account listed for someone (``telegram:123456789``, or the bare id);
3. the profile's owner (a personal profile on the desktop, the web UI or the command line);
4. nobody: an unrecognised voice on a shared speaker.
"""

from __future__ import annotations

import re
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import yaml

REGISTRY = Path("supernova_memory") / "people.yaml"
# Platforms whose messages carry a trusted voice ID tag. Anywhere else the tag is just text someone typed.
TAGGED_PLATFORMS = frozenset({"supernova_satellite"})
_SPEAKER_TAG = re.compile(r"^\s*\[\s*(?:Identified by voice|Speaker)\s*:\s*([^\]\n]{0,60}?)\s*\]", re.IGNORECASE)
_MEMORY_BLOCK = re.compile(r"<memory-context>.*?</memory-context>\s*", re.DOTALL | re.IGNORECASE)


def person_id_for(name: str) -> str:
    """``"Jesse"`` -> ``"jesse"``, ``"Mary Jane"`` -> ``"mary-jane"`` (the registry's rule)."""
    return re.sub(r"[^a-z0-9]+", "-", (name or "").strip().lower()).strip("-")


def speaker_name(text: str) -> Optional[str]:
    """The name in a leading ``[Identified by voice: Name]`` tag, if any."""
    match = _SPEAKER_TAG.match(_MEMORY_BLOCK.sub("", text or ""))
    return (match.group(1).strip() or None) if match else None


@dataclass
class Person:
    id: str
    name: str
    profiles: list[str] = field(default_factory=list)
    accounts: list[str] = field(default_factory=list)


class People:
    """The registry file, re-read whenever it changes on disk."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._mtime: Optional[float] = None
        self._people: dict[str, Person] = {}

    @property
    def exists(self) -> bool:
        return self.path.exists()

    def _load(self) -> dict[str, Person]:
        with self._lock:
            try:
                mtime = self.path.stat().st_mtime
            except FileNotFoundError:
                self._mtime, self._people = None, {}
                return self._people
            if mtime != self._mtime:
                data = yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}
                self._people = {
                    str(pid): Person(str(pid), str((e or {}).get("name") or pid),
                                     [str(p) for p in (e or {}).get("profiles") or []],
                                     [str(a) for a in (e or {}).get("accounts") or []])
                    for pid, e in (data.get("people") or {}).items()}
                self._mtime = mtime
            return self._people

    def all(self) -> list[Person]:
        return list(self._load().values())

    def get(self, pid: Optional[str]) -> Optional[Person]:
        """The person with this id. Without a registry every id is a person (one per profile)."""
        if not pid:
            return None
        if not self.exists:
            return Person(pid, pid.replace("-", " ").title())
        return self._load().get(pid)

    def find(self, name_or_id: str) -> Optional[Person]:
        """Someone by name or id ("Dean", "dean"); None if the registry doesn't know them."""
        key = (name_or_id or "").strip()
        if not key:
            return None
        return self.get(key) if self.exists and key in self._load() else self.get(person_id_for(key))

    def name(self, pid: Optional[str]) -> str:
        person = self.get(pid)
        return person.name if person else (pid or "someone")

    def owner_of(self, profile: str) -> Optional[Person]:
        """Whose profile this is. Without a registry, the profile is its own person."""
        if not self.exists:
            return self.get(person_id_for(profile or "default"))
        return next((p for p in self._load().values() if profile in p.profiles), None)

    def resolve(self, author_id: str, platform: str, profile: str, text: str = "") -> Optional[Person]:
        """Who wrote a message (see the module docstring for the order)."""
        if platform in TAGGED_PLATFORMS:
            name = speaker_name(text)
            person = self.find(name) if name else None
            if person is not None:
                return person
        if author_id and self.exists:
            qualified = f"{platform}:{author_id}" if platform else author_id
            for person in self._load().values():
                if qualified in person.accounts or author_id in person.accounts:
                    return person
        # A shared speaker isn't anyone's own device: an unrecognised voice there is nobody in particular.
        if platform in TAGGED_PLATFORMS:
            return None
        return self.owner_of(profile)


class Sessions:
    """The person behind each conversation, noted at the start of every turn (``pre_llm_call``) and
    read by the tools, which only get the session id.

    Hermes imports a plugin once per profile that enables it; every copy shares one ``Sessions``
    (see ``shared``) so a turn noted by one copy is visible to the tools of another."""

    KEEP = 2000

    def __init__(self):
        self._lock = threading.Lock()
        self._by_session: dict[str, tuple[Optional[str], str, float]] = {}
        self._words: dict[str, list[str]] = {}

    def note(self, session_id: str, person: Optional[Person], platform: str, text: str = "") -> None:
        if not session_id:
            return
        with self._lock:
            self._by_session[session_id] = (person.id if person else None, platform, time.time())
            if text:
                self._words[session_id] = (self._words.get(session_id, []) + [text])[-20:]
            if len(self._by_session) > self.KEEP:
                oldest = sorted(self._by_session.items(), key=lambda kv: kv[1][2])[: self.KEEP // 2]
                for sid, _ in oldest:
                    self._by_session.pop(sid, None)
                    self._words.pop(sid, None)

    def mentioned(self, session_id: str, person: Person) -> bool:
        """Whether the people in this conversation have said this person's name (or id): the check that
        a name the agent passes came from them, not from the agent's guess."""
        with self._lock:
            said = " ".join(self._words.get(session_id or "", [])).lower()
        names = {person.name.lower(), person.id.replace("-", " "), person.name.split()[0].lower()}
        return any(re.search(rf"\b{re.escape(n)}\b", said) for n in names if n)

    def words(self, session_id: str) -> str:
        """Everything the people in this conversation have said (the last 20 messages)."""
        with self._lock:
            return " ".join(self._words.get(session_id or "", []))

    def introduced(self, session_id: str, people: list[Person]) -> Optional[Person]:
        """The one person who said who they are in this conversation ("it's Dean", "this is Dean",
        "I'm Dean", "Dean here"), latest first. None if nobody did, or it's unclear."""
        with self._lock:
            texts = list(self._words.get(session_id or "", []))
        for text in reversed(texts):
            text = text.lower()
            found = [p for p in people if any(
                re.search(rf"\b(?:it'?s|this is|i'?m|i am|me,?)\s+{re.escape(n)}\b|\b{re.escape(n)} here\b", text)
                for n in {p.name.lower(), p.name.split()[0].lower()})]
            if len(found) == 1:
                return found[0]
            if found:
                return None
        return None

    def lookup(self, session_id: str) -> Optional[tuple[Optional[str], str]]:
        """``(person id or None, platform)`` for a noted session, or None if it was never noted."""
        with self._lock:
            hit = self._by_session.get(session_id or "")
        return (hit[0], hit[1]) if hit else None


def shared_sessions() -> Sessions:
    key = "_hermes_gym_tracker_sessions"
    if key not in sys.modules:
        import types
        holder = types.ModuleType(key)
        holder.sessions = Sessions()
        sys.modules[key] = holder
    return sys.modules[key].sessions
