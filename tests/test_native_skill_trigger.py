"""The external observation adapter must defer the due decision to Hermes."""
import re
import sys
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch


class NativeSkillTriggerTests(unittest.TestCase):
    def test_observations_count_items_but_obey_upstream_due_signal(self):
        root = Path(__file__).resolve().parents[1]
        text = (root / "patches/v1.0.0/native-learning-api-v1.patch").read_text()
        section = re.search(r"(?ms)^diff --git a/agent/learning_policy\.py .*?(?=^diff --git|\Z)", text).group()
        source = "\n".join(line[1:] for line in section.splitlines()
                           if line.startswith("+") and not line.startswith("+++"))
        signals = ModuleType("agent.review_signals")
        seen = []

        def skill_review_due(agent):
            seen.append(agent._iters_since_skill)
            # Deliberately disagree with a local threshold check in both directions.
            return len(seen) == 2

        signals.skill_review_due = skill_review_due
        agent = SimpleNamespace(_iters_since_skill=8, _skill_nudge_interval=10,
                                valid_tool_names={"skill_manage"})
        with patch.dict(sys.modules, {"agent": ModuleType("agent"), "agent.review_signals": signals}):
            namespace = {}
            exec(compile(source, "agent/learning_policy.py", "exec"), namespace)
            tick = namespace["tick_skill_review"]
            self.assertFalse(tick(agent, 2))
            self.assertEqual(agent._iters_since_skill, 10)
            agent._skill_nudge_interval = 20
            self.assertTrue(tick(agent, 1))
            self.assertEqual(agent._iters_since_skill, 0)
            self.assertEqual(seen, [10, 11])

    def test_official_codex_execution_does_not_require_the_observation_adapter(self):
        root = Path(__file__).resolve().parents[1]
        text = (root / "patches/v1.0.0/native-learning-api-v1.patch").read_text()
        self.assertNotIn("agent/codex_runtime.py", re.findall(r"^diff --git a/(\S+)", text, re.M))
