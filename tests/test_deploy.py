"""The deploy script is the only thing that fills the Sprite's environment."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def forwarded() -> set[str]:
    """Every variable `forwarded_env()` in the deploy script passes to the box."""
    script = (ROOT / "deploy" / "sprite.sh").read_text()
    body = script.split("forwarded_env() {", 1)[1].split("}", 1)[0]
    body = body.replace("\\\n", " ")
    return set(re.findall(r"[A-Z][A-Z0-9_]{2,}", body))


def test_the_deploy_forwards_every_variable_the_inbox_reads():
    source = (ROOT / "app" / "inbox.py").read_text()
    read = set(re.findall(r'os\.environ\.get\("([A-Z0-9_]+)"', source))
    assert read, "the reader should read something from the environment"
    assert read <= forwarded()
