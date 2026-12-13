"""gym-tracker: a personal exercise log for each person in the household. See README.md.

- tools.py: the gym_log, gym_query and gym_exercises tools, the hook that notes who is talking, and the
  filing helper's model call;
- tracker.py: logging, corrections, names and questions; helper.py: the helper's instructions;
- store.py: the SQLite file; people.py: the household's people registry; units.py: kg, km, seconds;
- cli.py: ``hermes gym ...``.
"""

from __future__ import annotations

import logging

# Said by Supernova speakers while a tool runs (any plugin may define this; nothing else reads it).
SPOKEN_CUES = {
    "gym_log": "Logging that.",
    "gym_query": "Checking your log.",
    "gym_exercises": "Sorting that out.",
}

logger = logging.getLogger(__name__)


def register(ctx) -> None:
    """Hermes plugin entry point: three tools, the turn hook, the helper's background task, the command."""
    from . import tools

    for schema in tools.TOOLS:
        ctx.register_tool(name=schema["name"], toolset="gym_tracker", schema=schema,
                          handler=tools.HANDLERS[schema["name"]], emoji="🏋️")
    ctx.register_hook("pre_llm_call", tools.on_turn)
    try:
        # The filing helper runs as its own background task (auxiliary.gym_tracker in config.yaml), so it
        # can have its own model; by default it uses the llama-server slot the other background tasks use.
        ctx.register_auxiliary_task(tools.AUX_TASK, display_name="Gym tracker",
                                    description="Files exercise logs and sorts out exercise names")
    except Exception as exc:  # older Hermes, or already registered by another profile's copy
        logger.debug("gym-tracker: auxiliary task not registered: %s", exc)
    try:
        from . import cli
        ctx.register_cli_command(name="gym", help="Look at or export the gym log, and set who shares theirs",
                                 setup_fn=cli.register_cli, handler_fn=cli.dispatch)
    except Exception:
        logger.warning("gym-tracker: failed to register its command", exc_info=True)
