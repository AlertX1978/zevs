"""
A backtest of a series gives the same result after its big file was split into parts.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from platform_worker import fixtures, runner

GOLDEN = Path(os.environ.get("GOLDEN_DIR", "/srv/golden"))


def api_catalog_ops() -> Any:
    """
    The API's `catalog_ops` alone: the backtest sandbox has no pydantic, which the rest of the API needs.
    """
    api = Path(runner.__file__).parents[1] / "platform_api"
    package = types.ModuleType("split_api")
    package.__path__ = [str(api)]
    registry = types.ModuleType("split_api.compiler.registry")
    registry.INTERVAL_SECONDS = {"1-MINUTE": 60}
    compiler = types.ModuleType("split_api.compiler")
    compiler.__path__ = []
    stubs = {"split_api": package, "split_api.compiler": compiler, registry.__name__: registry}
    with mock.patch.dict(sys.modules, stubs):
        spec = importlib.util.spec_from_file_location(
            "split_api.catalog_ops", api / "catalog_ops.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


class TestSameResult(unittest.TestCase):
    def test_a_backtest_gives_the_same_result_before_and_after(self) -> None:
        catalog_ops = api_catalog_ops()
        instrument = fixtures.make_instrument()
        bars = fixtures.make_bars(instrument, 3000)
        series = str(bars[0].bar_type)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cat = catalog_ops.open_catalog(root)
            cat.write_instruments([instrument])
            cat.write_bars(bars)

            def result() -> str:
                job = {
                    "job_id": "split",
                    "code": (GOLDEN / "ema_cross.py").read_text(),
                    "instrument_id": str(instrument.id),
                    "bar_type": series,
                    "starting_balance": 10000,
                    "options": {},
                }
                out = runner.execute(job, lambda *_: None, catalog_path=str(root))
                self.assertGreater(len(out["trades"]), 0)
                out["summary"].pop("duration_secs", None)
                return json.dumps(
                    {key: out[key] for key in ("summary", "trades", "equity") if key in out},
                    sort_keys=True,
                    default=str,
                )

            before = result()
            (old,) = catalog_ops._parquet_files(catalog_ops.series_dir(root, series))
            with mock.patch.object(catalog_ops, "SPLIT_PART", 100), catalog_ops.write_lock(root):
                catalog_ops.split_file(root, catalog_ops.open_catalog(root), series, old)
            parts = catalog_ops._parquet_files(catalog_ops.series_dir(root, series))
            self.assertEqual(len(parts), 30)
            self.assertEqual(result(), before)
