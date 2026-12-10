from importlib.util import find_spec

import pytest

if find_spec("pytest_homeassistant_custom_component") is None:
    collect_ignore_glob = ["test_*.py"]
else:

    @pytest.fixture(autouse=True)
    def auto_enable_custom_integrations(enable_custom_integrations) -> None:
        """Allow Home Assistant to load the integration under custom_components."""


    @pytest.fixture(autouse=True)
    def firmware_catalogue(aioclient_mock):
        """Keep integration setup independent of the public firmware service."""
        aioclient_mock.get(
            "https://updatefw.s3.eu-west-1.amazonaws.com/POP/64/SM/ota.json",
            json={"fw_type": 1, "version_major": 21, "version_minor": 33},
        )
