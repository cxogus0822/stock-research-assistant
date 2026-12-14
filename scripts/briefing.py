"""Run from the project root: .venv/Scripts/python.exe -m scripts.briefing"""
import asyncio
import os
from pathlib import Path

from backend.app.briefing import collect


def main():
    root = Path(__file__).resolve().parents[1]
    os.chdir(root)
    run = asyncio.run(collect(root))
    # Only a path, never account/credential values, goes to terminal output.
    print(run.relative_to(root).as_posix())


if __name__ == "__main__":
    main()
