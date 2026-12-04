"""装配（services + provider）的测试。"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from mini_harness import (
    Config,
    CoreProvider,
    FsProvider,
    PROVIDERS,
    Services,
    ShellProvider,
    assemble,
    build_agent,
)
from mini_harness.services import DependencyError, Provider


class AssemblyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-asm-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))

    def _config(self) -> Config:
        return Config(workspace=self.dir, arm="L")

    def test_core_plus_fs_gives_seven_tools_and_no_jobs(self):
        services = assemble(
            self._config(), [CoreProvider(), FsProvider()],
            base_dir=self.dir / ".mini-harness",
            state_dir=self.dir / ".mini-harness" / "s",
        )
        self.assertEqual(len(services.registry.names()), 8)  # fs 8 工具（含 present）
        self.assertIsNone(services.jobs)

    def test_shell_without_pipeline_raises(self):
        with self.assertRaises(DependencyError) as caught:
            assemble(self._config(), [ShellProvider()], base_dir=self.dir)
        self.assertIn("shell requires pipeline", str(caught.exception))

    def test_mutual_requires_is_a_cycle(self):
        class A(Provider):
            name = "a"
            provides = ("x",)
            requires = ("y",)

        class B(Provider):
            name = "b"
            provides = ("y",)
            requires = ("x",)

        with self.assertRaises(DependencyError) as caught:
            assemble(self._config(), [A(), B()], base_dir=self.dir)
        self.assertIn("dependency cycle", str(caught.exception))

    def test_full_assembly_has_all_services(self):
        from mini_harness import LLMResponse, MockLLM

        agent = build_agent(
            self._config(), llm=MockLLM([LLMResponse(text="hi")]), session_id="asm"
        )
        try:
            self.assertEqual(len(agent.registry.names()), 20)  # 17 基础 + board + present + goal_complete
            for field_name in ("jobs", "skills", "mcp", "hooks", "board", "pipeline", "approval",
                               "memory", "compactor", "tracer", "guard", "model"):
                self.assertIsNotNone(getattr(agent.services, field_name), field_name)
        finally:
            agent.close()

    def test_contributed_field_lands_on_services(self):
        class MarkProvider(Provider):
            name = "mark"
            provides = ("marker",)

            def contribute(self, s: Services) -> dict:
                return {"marker": 42}

        services = assemble(self._config(), [CoreProvider(), MarkProvider()], base_dir=self.dir)
        self.assertEqual(services.marker, 42)


if __name__ == "__main__":
    unittest.main()
