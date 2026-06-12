import pytest

from app import db


@pytest.fixture(autouse=True)
def _reset_db():
    # The db layer holds a module-global connection; reset around every test.
    db.close_db()
    yield
    db.close_db()


@pytest.fixture
def memdb():
    db.close_db()
    db.init_db(":memory:")
    yield
    db.close_db()
