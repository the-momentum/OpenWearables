import importlib.util
from pathlib import Path
from types import ModuleType
from typing import cast

from sqlalchemy import Connection

VERSIONS = Path(__file__).resolve().parents[2] / "migrations/versions"


def load_migration(filename: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(Path(filename).stem, VERSIONS / filename)
    assert spec is not None
    assert spec.loader is not None
    module = cast(ModuleType, importlib.util.module_from_spec(spec))
    spec.loader.exec_module(module)
    return module


def create_triggers(connection: Connection) -> None:
    """The triggers a schema built from the models lacks."""
    numbering = load_migration("2026_12_21_1200-0b1e044e76aa_short_ids.py").SHORT_ID_SQL
    latest = load_migration("2026_12_30_1200-5c1e7a90b3d2_series_sample_drop_long_key.py")
    for statement in (
        *(sql for sql in numbering if "series_sample" not in sql),
        latest.ASSIGN_DATA_SOURCE_SHORT_ID_SQL,
        *latest.DELETE_SAMPLES_SQL,
    ):
        connection.exec_driver_sql(statement)
