import pytest


def pytest_configure(config):
    config.addinivalue_line("markers", "real_sandbox: uses the real Landlock sandbox (skipped where it isn't available)")


@pytest.fixture(autouse=True)
def _no_sandbox_by_default(request, monkeypatch):
    """Runs see no sandbox unless a test asks for the real one, so results are the same
    on every machine (a Linux CI runner may support Landlock; a Mac never does)."""
    if request.node.get_closest_marker("real_sandbox"):
        from app import sandbox

        if not sandbox.status()["available"]:
            pytest.skip("Landlock ABI 4 or newer isn't available here")
        return
    from app import sandbox

    monkeypatch.setattr(sandbox, "status", lambda: {"available": False, "abi": 0, "reason": "off in tests", "signals_scoped": False})
