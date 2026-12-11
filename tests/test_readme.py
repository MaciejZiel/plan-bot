"""The README's demo chat is real output, not something typed in by hand."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
START = "<!-- demo-transcript:start -->\n```text\n"
END = "```\n<!-- demo-transcript:end -->"


async def test_readme_transcript_matches_the_script(monkeypatch: pytest.MonkeyPatch) -> None:
    path = ROOT / "scripts" / "demo_transcript.py"
    spec = importlib.util.spec_from_file_location("demo_transcript", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)  # dataclasses look the module up
    spec.loader.exec_module(module)
    readme = (ROOT / "README.md").read_text()
    block = readme.split(START, 1)[1].split(END, 1)[0]
    assert block == await module.transcript()
