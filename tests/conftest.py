import os
from pathlib import Path

import pytest

HAS_BLS = Path(os.environ.get("FOODS_DB", "data/foods.db")).is_file()


def pytest_configure(config):
    config.addinivalue_line("markers", "no_bls: runs without the BLS database")


def pytest_collection_modifyitems(items):
    if not HAS_BLS:
        skip = pytest.mark.skip(reason="needs data/foods.db, see README")
        for item in items:
            if not item.get_closest_marker("no_bls"):
                item.add_marker(skip)


@pytest.fixture(scope="session", autouse=True)
def separate_meals(tmp_path_factory):
    """Tests never touch the real meals."""
    os.environ["MEALS_DIR"] = str(tmp_path_factory.mktemp("meals"))
