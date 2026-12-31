"""Launcher kept so `python cli.py ...` works exactly as before. The code is in rfp_sys/cli.py."""
import sys

from rfp_sys.cli import main

if __name__ == "__main__":
    sys.exit(main())
