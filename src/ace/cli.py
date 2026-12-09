"""Command-line entry point. Subcommands are added by the stories that need them."""

import argparse
from collections.abc import Sequence

from ace import __version__


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ace", description=__doc__)
    parser.add_argument("--version", action="version", version=f"ace {__version__}")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    build_parser().parse_args(argv)
    return 0
