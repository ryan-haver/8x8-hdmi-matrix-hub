"""Legacy Web UI launcher. Only the isolated loopback simulator is supported."""

import argparse
import subprocess
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--simulator", required=True, action="store_true", help="start tools.dev_stack on loopback")
    parser.parse_args(argv)
    return subprocess.call([sys.executable, "-m", "tools.dev_stack"], cwd=Path(__file__).resolve().parents[1])


if __name__ == "__main__":
    sys.exit(main())
