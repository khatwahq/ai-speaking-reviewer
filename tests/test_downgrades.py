"""Owner's rule: no command deletes usage, money, results or their history. Going back a version never needs one: the
older code runs on the newer database (docs/GO_LIVE_RUNBOOK.md)."""

import importlib.util
from pathlib import Path

import pytest

VERSIONS = Path(__file__).parents[1] / "alembic" / "versions"
# These drop nothing but a working state or a constraint. A new migration is not in the list: decide, then add it.
HARMLESS = {"0008", "0016", "0017", "0020"}


@pytest.mark.parametrize("file", sorted(VERSIONS.glob("[0-9]*.py")), ids=lambda f: f.stem)
def test_a_downgrade_that_would_lose_data_refuses(file):
    if file.stem[:4] in HARMLESS:
        return
    spec = importlib.util.spec_from_file_location(file.stem, file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with pytest.raises(RuntimeError):
        module.downgrade()
