"""Stable process entry point for existing job supervisors."""

from cmipget.jobs.supervisor import main

if __name__ == "__main__":
    raise SystemExit(main())
