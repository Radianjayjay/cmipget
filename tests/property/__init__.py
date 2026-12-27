"""Property-based tests turning historical bugs, soak findings, and formal CEs into invariants."""

from __future__ import annotations

from hypothesis import HealthCheck, settings

settings.register_profile(
    "cmipget_fast",
    max_examples=40,
    deadline=None,
    derandomize=True,
    database=None,
)
settings.load_profile("cmipget_fast")

PURE_SETTINGS = settings(
    max_examples=40,
    deadline=None,
    derandomize=True,
    database=None,
)

FS_SETTINGS = settings(
    max_examples=20,
    deadline=None,
    derandomize=True,
    database=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
)
