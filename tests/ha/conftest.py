from importlib.util import find_spec

import pytest

if find_spec("pytest_homeassistant_custom_component") is None:
    collect_ignore_glob = ["test_*.py"]
else:

    @pytest.fixture(autouse=True)
    def auto_enable_custom_integrations(enable_custom_integrations) -> None:
        """Allow Home Assistant to load the integration under custom_components."""
