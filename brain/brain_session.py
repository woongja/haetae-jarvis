"""Identity of the persistent Claude process, shared by the daemon and heal."""

from pathlib import Path

BRAIN_SETTINGS = Path.home() / ".openjarvis" / "brain" / "brain.settings.json"


def matches_brain_session(args: str) -> bool:
    """Match ps args by complete arguments. A task has its own settings file."""
    argv = args.split()
    if not argv or Path(argv[0]).name != "claude":
        return False
    for option, value in (("--input-format", "stream-json"), ("--settings", str(BRAIN_SETTINGS))):
        if argv.count(option) != 1:
            return False
        i = argv.index(option) + 1
        if i >= len(argv) or argv[i] != value:
            return False
    return True
