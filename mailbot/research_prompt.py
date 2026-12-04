"""Render research prompt templates with explicitly supported shared sections."""

import re
from pathlib import Path

CDM_PROFILE_MARKER = "{{IMAPTLDR_CDM_PROFILE}}"
_CDM_LINE = re.compile(r"^" + re.escape(CDM_PROFILE_MARKER) + r"$", re.MULTILINE)
_CDM_FRAGMENT = Path(__file__).resolve().parents[1] / "prompts" / "continuum_damage_mechanics.md"


def read_research_prompt(path: Path, *, fallback: str | None = None) -> str:
    """Expand the CDM marker only when it appears on its own line."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        if fallback is None:
            raise
        return fallback
    if not _CDM_LINE.search(text):
        return text
    fragment = _CDM_FRAGMENT.read_text(encoding="utf-8").rstrip("\n")
    return _CDM_LINE.sub(lambda _: fragment, text)
