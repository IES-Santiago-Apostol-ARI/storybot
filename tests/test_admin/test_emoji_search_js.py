"""The /admin emoji search suite, driven by node --test.

tests/js/admin_emoji_search.test.cjs loads the real static/admin/script.js
under node's vm against a minimal simulated page with the three emoji
pickers (story form, card registration, promote modal) in index.html order,
and asserts that searching in one picker only ever touches that picker:
results land in its own grid, picking fills its own field, clearing
restores its own active tab, and tab switches stay inside its own picker.

This module just launches that suite.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

JS_TEST = Path("tests/js/admin_emoji_search.test.cjs")


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
class TestAdminEmojiSearch:
    def test_emoji_search_suite(self):
        result = subprocess.run(
            ["node", "--test", str(JS_TEST)],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise AssertionError(
                "node --test tests/js/admin_emoji_search.test.cjs failed:\n"
                f"{result.stdout}\n{result.stderr}"
            )
