"""1M 上下文默认值 + 模型映射 + headroom 封顶。"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from mini_harness import Config


class ContextWindowDefaultsTests(unittest.TestCase):
    def _cfg(self, **kw) -> Config:
        return Config(workspace=Path(tempfile.mkdtemp()), arm="L", **kw)

    def test_default_context_window_is_1m(self):
        self.assertEqual(self._cfg().context_window, 1_000_000)

    def test_default_headroom_is_capped_not_half_window(self):
        cfg = self._cfg()
        self.assertEqual(cfg.headroom_tokens, 32_000)  # 不是 500_000

    def test_1m_threshold_is_80_percent(self):
        cfg = self._cfg()
        self.assertEqual(cfg.threshold_tokens, 800_000)  # min(0.8*1M, 1M-8k-32k)

    def test_deepseek_v4_models_map_to_1m(self):
        old = os.environ.get("MINI_CONTEXT_WINDOW")
        os.environ.pop("MINI_CONTEXT_WINDOW", None)
        try:
            for model in ("deepseek-flash", "deepseek-v4-pro", "deepseek-chat"):
                os.environ["MINI_MODEL"] = model
                cfg = Config.from_env(Path(tempfile.mkdtemp()), arm="L")
                self.assertEqual(cfg.context_window, 1_048_576, model)
        finally:
            if old is not None:
                os.environ["MINI_CONTEXT_WINDOW"] = old

    def test_legacy_reasoner_maps_to_64k(self):
        old = os.environ.get("MINI_CONTEXT_WINDOW")
        os.environ.pop("MINI_CONTEXT_WINDOW", None)
        try:
            os.environ["MINI_MODEL"] = "deepseek-reasoner"
            cfg = Config.from_env(Path(tempfile.mkdtemp()), arm="L")
            self.assertEqual(cfg.context_window, 65_536)
        finally:
            if old is not None:
                os.environ["MINI_CONTEXT_WINDOW"] = old

    def test_unknown_model_defaults_to_1m(self):
        old = os.environ.get("MINI_CONTEXT_WINDOW")
        os.environ.pop("MINI_CONTEXT_WINDOW", None)
        try:
            os.environ["MINI_MODEL"] = "some-unknown-model"
            cfg = Config.from_env(Path(tempfile.mkdtemp()), arm="L")
            self.assertEqual(cfg.context_window, 1_000_000)
        finally:
            if old is not None:
                os.environ["MINI_CONTEXT_WINDOW"] = old

    def test_explicit_env_wins(self):
        old = os.environ.get("MINI_CONTEXT_WINDOW")
        os.environ["MINI_CONTEXT_WINDOW"] = "24000"
        try:
            cfg = Config.from_env(Path(tempfile.mkdtemp()), arm="L")
            self.assertEqual(cfg.context_window, 24_000)
        finally:
            if old is not None:
                os.environ["MINI_CONTEXT_WINDOW"] = old
            else:
                os.environ.pop("MINI_CONTEXT_WINDOW", None)


if __name__ == "__main__":
    unittest.main()
