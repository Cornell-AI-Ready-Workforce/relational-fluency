"""Helper for test_card_sections: the goal strip the page draws under the header while the conversation runs."""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from test_browser_compat import STUB_JS  # noqa: E402
from test_participant_intro_page import PRELUDE  # noqa: E402
from card_render import V2  # noqa: E402

BODY = r"""
(async () => {
  const b = boot('?scenario=X', (b) => [{ match: '/api/scenarios/', fn: () => b.net.res(200, JSON.parse(fs.readFileSync(process.argv[3], 'utf8'))) }]);
  await b.clock.flush();
  await b.ctx.loadBrief();
  await b.clock.flush();
  fs.writeFileSync(process.argv[4], b.dom.$('goalStrip').innerHTML);
})().catch(e => { console.error('FAIL: ' + ((e && e.stack) || e)); process.exit(1); });
"""


def strip_html(briefing: dict) -> str:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed; the page harnesses need it")
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / "stub.js").write_text(STUB_JS, encoding="utf-8")
        (tmp / "harness.js").write_text(PRELUDE + BODY, encoding="utf-8")
        (tmp / "in.json").write_text(json.dumps({"id": "X", "title": "X", "intro": "", "mode": "one_to_one",
                                                 "briefing": briefing, "cast": []}), encoding="utf-8")
        proc = subprocess.run([node, str(tmp / "harness.js"), str(V2), str(tmp / "in.json"), str(tmp / "out.json")],
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        return (tmp / "out.json").read_text(encoding="utf-8")
