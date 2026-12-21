"""Register command groups in help order on the shared Typer application."""

# isort: off
from cmipget.cli.common import app as app
from cmipget.cli import search, download, verify, cloud, jobs, integrations  # noqa: F401
