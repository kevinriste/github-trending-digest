import json

import ai_edition
import hn_take


def _sidecar(tmp_path):
    path = tmp_path / "latest.json"
    path.write_text(json.dumps({
        "date": "2026-12-23", "generated_at": "2026-12-23T03:00:00+00:00",
        "synthesis": "# Beat\nProse.", "stories": [],
    }))
    return path


def test_hn_take_is_off_by_default(monkeypatch):
    monkeypatch.delenv("HN_TAKE_ENABLED", raising=False)
    assert not hn_take.enabled()
    monkeypatch.setenv("HN_TAKE_ENABLED", "1")
    assert hn_take.enabled()


def test_ai_edition_drops_the_take_by_default(monkeypatch, tmp_path):
    monkeypatch.delenv("AI_TAKE_ENABLED", raising=False)
    assert ai_edition.load_sidecar(_sidecar(tmp_path))[2] == ""
    monkeypatch.setenv("AI_TAKE_ENABLED", "1")
    assert ai_edition.load_sidecar(_sidecar(tmp_path))[2] == "# Beat\nProse."
