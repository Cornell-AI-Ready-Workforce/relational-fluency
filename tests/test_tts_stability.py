from server.voice import cascade


def test_stream_opens_with_stability_one_by_default(monkeypatch):
    monkeypatch.delenv("ELEVENLABS_STABILITY", raising=False)
    assert cascade.tts_open_message("v") == {"voices": ["v"], "settings": {"stability": 1.0}}


def test_stability_is_a_setting_and_empty_leaves_it_out(monkeypatch):
    monkeypatch.setenv("ELEVENLABS_STABILITY", "0.5")
    assert cascade.tts_open_message("v")["settings"] == {"stability": 0.5}
    monkeypatch.setenv("ELEVENLABS_STABILITY", "")
    assert cascade.tts_open_message("v") == {"voices": ["v"]}
