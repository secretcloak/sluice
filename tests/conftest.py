"""Tests of the shared service need PostgreSQL. Set SLUICE_TEST_DATABASE to run them."""

import os

import pytest


@pytest.fixture
def database_url():
    url = os.environ.get("SLUICE_TEST_DATABASE")
    if not url:
        pytest.skip("SLUICE_TEST_DATABASE is not set")
    import psycopg

    # Each test gets an empty schema, and leaves none behind.
    with psycopg.connect(url, autocommit=True) as db:
        db.execute("DROP SCHEMA IF EXISTS sluice_test CASCADE")
        db.execute("CREATE SCHEMA sluice_test")
        yield psycopg.conninfo.make_conninfo(url, options="-c search_path=sluice_test")
        db.execute("DROP SCHEMA sluice_test CASCADE")
