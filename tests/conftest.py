"""Shared fixtures. Home Assistant fixtures load only when pytest-homeassistant-custom-component is installed."""

import importlib.util

import pytest

_HAS_HA = importlib.util.find_spec("pytest_homeassistant_custom_component") is not None

pytest_plugins = ["pytest_homeassistant_custom_component"] if _HAS_HA else []

if _HAS_HA:
    # At collection: later, Home Assistant's loader has its own idea of what custom_components is.
    from custom_components.comelit_vip.hub import ComelitVipHub

    @pytest.fixture(autouse=True)
    async def core_integration(request):
        """Set up the ``homeassistant`` integration, which the conversation component of the Assist satellite needs."""
        if "hass" in request.fixturenames:
            from homeassistant.setup import async_setup_component

            assert await async_setup_component(request.getfixturevalue("hass"), "homeassistant", {})

    @pytest.fixture(autouse=True)
    def no_real_ffmpeg(request, monkeypatch):
        """Keep the ring preview from starting a real ffmpeg; a test that wants one sets its own."""
        if request.node.name.startswith("test_binary_"):
            return  # these test the lookup of the binary itself

        monkeypatch.setattr(ComelitVipHub, "_ffmpeg_binary", lambda self: "/nonexistent/ffmpeg")

    @pytest.fixture(autouse=True)
    def no_pauses(monkeypatch):
        """No pause after a call of our own, and no rendering ahead; the tests of those set their own."""
        monkeypatch.setattr("custom_components.comelit_vip.hub.DEFAULT_CALL_COOLDOWN", 0)
        monkeypatch.setattr("custom_components.comelit_vip.DEFAULT_CALL_COOLDOWN", 0)
        monkeypatch.setattr("custom_components.comelit_vip.hub.PREPARE_REPLIES_DELAY", 3600)

    @pytest.fixture(autouse=True)
    def auto_enable_custom_integrations(enable_custom_integrations):
        """Let Home Assistant load the integration from custom_components."""
        return

else:

    @pytest.fixture
    def socket_enabled():
        """Stand in for the Home Assistant fixture that unblocks sockets."""
        return
