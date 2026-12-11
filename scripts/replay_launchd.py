"""Сформировать LaunchAgent для ежедневного replay в текущем клоне."""

import argparse
from pathlib import Path
import plistlib
import sys


LABEL = "local.prime-monitor.replay"
PROJECT = Path(__file__).resolve().parents[1]


def launch_agent(project: Path, hour: int, minute: int) -> dict:
    logs = project / "logs"
    return {
        "Label": LABEL,
        "ProgramArguments": [str(project / ".venv" / "bin" / "prime"), "replay", "--telegram"],
        "WorkingDirectory": str(project),
        "StartCalendarInterval": {"Hour": hour, "Minute": minute},
        "StandardOutPath": str(logs / "launchd.log"),
        "StandardErrorPath": str(logs / "launchd-error.log"),
        "EnvironmentVariables": {"PYTHONUNBUFFERED": "1", "PRIME_LAUNCH_SOURCE": "launchd"},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Сформировать plist для ежедневного replay по времени Mac")
    parser.add_argument("--hour", type=int, default=9, help="Час от 0 до 23, по умолчанию 9")
    parser.add_argument("--minute", type=int, default=0, help="Минута от 0 до 59, по умолчанию 0")
    args = parser.parse_args()
    if not (0 <= args.hour < 24 and 0 <= args.minute < 60):
        parser.error("Час должен быть от 0 до 23, минута — от 0 до 59")
    sys.stdout.buffer.write(plistlib.dumps(launch_agent(PROJECT, args.hour, args.minute)))


if __name__ == "__main__":
    main()
