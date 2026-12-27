"""The public tryout page: off by default, and its pictures all exist."""
import re
from pathlib import Path

from fastapi.testclient import TestClient

from server.app import app

ROOT = Path(__file__).resolve().parents[1]


def test_the_page_is_off_unless_switched_on(monkeypatch):
    client = TestClient(app, base_url="http://127.0.0.1")
    monkeypatch.delenv("TRYOUT_ENABLED", raising=False)
    assert client.get("/tryout").status_code == 404
    assert client.get("/static/tryout.html").status_code == 404
    monkeypatch.setenv("TRYOUT_ENABLED", "1")
    assert client.get("/tryout").status_code == 200


def test_every_picture_the_page_names_is_there():
    page = (ROOT / "server" / "tryout.html").read_text(encoding="utf-8")
    named = {f"tryout/{n}" for n in re.findall(r"img\('([\w-]+\.(?:webp|png))'", page)}
    named |= {f"tryout/{n}.webp" for n in re.findall(r"over\('([\w-]+)'\)", page)}
    named |= {f"tryout/{n}-back.webp" for n in re.findall(r"back\('(\w+)'\)", page)}
    named |= set(re.findall(r'href="/static/(tryout/[\w-]+\.png)"', page))
    assert len(named) > 24, sorted(named)
    assert not [n for n in named if not (ROOT / "static" / n).is_file()]
