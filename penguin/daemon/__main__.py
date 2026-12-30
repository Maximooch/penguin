"""Foreground daemon entry point, including service-manager launches."""

import argparse
import logging

from penguin.daemon.control import DaemonError
from penguin.daemon.supervisor import serve

__all__ = ["main"]


def main() -> int:
    """Start the supervisor with console logging, keeping secrets out of argv."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", type=int)
    parser.add_argument("identifier", nargs="?")
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    try:
        serve(args.port, args.identifier)
    except (OSError, ValueError, DaemonError) as exc:
        logging.getLogger(__name__).error("Cannot start Penguin: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
