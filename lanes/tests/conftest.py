import lanes.paths  # noqa: F401  (tools.tempo and test/cosim importable)


def pytest_configure(config):
    config.addinivalue_line("markers", "slow: longer checks (seconds to minutes)")
