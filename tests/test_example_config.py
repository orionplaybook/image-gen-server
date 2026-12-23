"""config.example.toml is right as it is, and with every setting in it turned on."""

import re
import shutil
from pathlib import Path

import pytest

from imageserver.config import load_config

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize("all_on", [False, True])
def test_the_example_can_be_used_as_config_local(tmp_path, all_on):
    text = (ROOT / "config.example.toml").read_text()
    on = re.sub(r"^#(?=[^\s#])", "", text, flags=re.M)
    assert on != text and all(line.startswith("#") or not line for line in text.splitlines())
    shutil.copy(ROOT / "config.toml", tmp_path)
    (tmp_path / "config.local.toml").write_text(on if all_on else text)
    load_config(tmp_path / "config.toml")
