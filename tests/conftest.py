from datetime import datetime

import pytest

from hitaco.config import TIMEZONE
from hitaco.db import Database


def nz(*args) -> float:
    return datetime(*args, tzinfo=TIMEZONE).timestamp()


@pytest.fixture
def db(tmp_path):
    database = Database(str(tmp_path / "test.db"))
    yield database
    database.close()
