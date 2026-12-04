"""Keep shared research criteria in summary and weekly extraction prompts."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mailbot.research_prompt import CDM_PROFILE_MARKER, read_research_prompt
from mailbot.weekly_reorg import _profile


class ResearchPromptTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "prompt.txt"

    def test_weekly_profile_uses_same_cdm_fragment_but_not_summary_schema(self):
        self.path.write_text(
            f"摘要角色\n\n我的核心研究方向\n\n{CDM_PROFILE_MARKER}\n\n# 输出要求\n摘要专用 JSON\n",
            encoding="utf-8-sig",
        )
        summary = read_research_prompt(self.path)
        weekly = _profile(self.path)
        expected_start = summary.index("我的核心研究方向")
        self.assertEqual(weekly, summary[expected_start:summary.index("# 输出要求")])
        self.assertIn("### A. 损伤本构、演化与标定", weekly)
        self.assertIn("### C. 考虑损伤的结构优化与应用", weekly)
        self.assertIn("摘要专用 JSON", summary)
        self.assertNotIn(CDM_PROFILE_MARKER, summary)

    def test_custom_prompt_without_marker_is_unchanged(self):
        template = f"私人筛选说明\n仅说明：{CDM_PROFILE_MARKER} 不是独立行\n"
        self.path.write_text(template, encoding="utf-8")
        with patch("mailbot.research_prompt._CDM_FRAGMENT", self.path.with_name("missing.md")):
            self.assertEqual(read_research_prompt(self.path), template)

    def test_missing_template_fallback_does_not_mask_missing_fragment(self):
        self.assertEqual(read_research_prompt(self.path, fallback="fallback"), "fallback")
        with self.assertRaises(FileNotFoundError):
            _profile(self.path)
        self.path.write_text(CDM_PROFILE_MARKER, encoding="utf-8")
        with patch("mailbot.research_prompt._CDM_FRAGMENT", self.path.with_name("missing.md")):
            with self.assertRaises(FileNotFoundError):
                read_research_prompt(self.path, fallback="fallback")

    def test_example_template_enables_cdm_in_weekly_profile(self):
        example = Path(__file__).resolve().parents[1] / "prompt.example.txt"
        weekly = _profile(example)
        self.assertIn("连续损伤力学分析与优化设计", weekly)
        self.assertIn("预设构件失效", weekly)
        self.assertNotIn("Return JSON only", weekly)
