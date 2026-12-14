"""python -m rfp_sys <command> ... (same as python cli.py <command> ...)"""
import sys

from rfp_sys.cli import main

sys.exit(main())
