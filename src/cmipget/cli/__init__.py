"""Register command groups on the shared Typer application."""

from cmipget.cli import search, download, verify, cloud, jobs, integrations, catalog  # noqa: F401, I001
from cmipget.cli.common import app as app
