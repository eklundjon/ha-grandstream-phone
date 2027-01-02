"""Home Assistant test helpers from whichever test package this job installed.

CI's "HA latest" job installs pytest-homeassistant, which Home Assistant core
publishes from 2026.11 onwards. The 2025.4 minimum job installs
pytest-homeassistant-custom-component, which stopped at Home Assistant 2026.10.
Both supply the same fixtures; only the import path differs.

find_spec rather than try/except ImportError, so that a genuine import error in
the new package fails loudly instead of falling back to the old one. Neither
package may be listed in requirements_test.txt (see the comment there).
"""

from importlib.util import find_spec

if find_spec("pytest_homeassistant") is not None:
    from pytest_homeassistant.common import (
        MockConfigEntry,
        async_fire_time_changed,
        async_mock_service,
        mock_restore_cache,
        mock_restore_cache_with_extra_data,
    )
else:
    from pytest_homeassistant_custom_component.common import (
        MockConfigEntry,
        async_fire_time_changed,
        async_mock_service,
        mock_restore_cache,
        mock_restore_cache_with_extra_data,
    )

__all__ = [
    "MockConfigEntry",
    "async_fire_time_changed",
    "async_mock_service",
    "mock_restore_cache",
    "mock_restore_cache_with_extra_data",
]
