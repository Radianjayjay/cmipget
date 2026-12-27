from __future__ import annotations

import sys


def main() -> None:
    if len(sys.argv) == 2 and sys.argv[1] in ("--version", "-V"):
        from cmipget._version import __version__

        sys.stdout.write(f"{__version__}\n")
        return
    from cmipget.cli import app

    app()


if __name__ == "__main__":
    main()
