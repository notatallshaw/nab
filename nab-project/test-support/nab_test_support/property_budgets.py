"""Per-test case budgets derived from the active Hypothesis profile."""

from hypothesis import HealthCheck, settings

DEEP_EXAMPLES = 2000


def property_settings(
    minimum: int = 100,
    *,
    deep: int = 1000,
    allow_slow: bool = True,
) -> settings:
    """Scale each suite's budget with the profile while keeping a local floor."""
    profile = settings()
    health_checks = profile.suppress_health_check
    if allow_slow and HealthCheck.too_slow not in health_checks:
        health_checks = (*health_checks, HealthCheck.too_slow)

    return settings(
        profile,
        max_examples=max(minimum, profile.max_examples * deep // DEEP_EXAMPLES),
        deadline=None,
        suppress_health_check=health_checks,
    )
