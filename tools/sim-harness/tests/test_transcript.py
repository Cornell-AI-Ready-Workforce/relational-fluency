"""The transcript, the beats and the latency of a run, read from the events.jsonl
the server writes (shapes seen in the first live run: user_turn, assistant_turn,
trigger_fired, turn_timing)."""
import json

from harness import transcript as T

EVENTS = [
    {"type": "session_start", "t": 0.0},
    {"type": "trigger_fired", "t": 7.3, "trigger_id": "t1_third_time", "index": 0, "probing": False},
    {"type": "user_turn", "t": 8.3, "text": "Hello, how can I help?", "utterance": 1},
    {"type": "assistant_turn", "t": 10.6, "agent_id": "teresa", "text": "I have already called twice.",
     "interrupted": False},
    {"type": "turn_timing", "t": 16.6, "turn": 1, "agent_id": "teresa", "vad_speech_end": 7.3,
     "first_audio_played": 9.5},
    {"type": "user_turn", "t": 31.2, "text": "I am sorry about that.", "utterance": 2},
    {"type": "trigger_fired", "t": 31.0, "trigger_id": "t2_identity", "index": 1, "probing": True},
    {"type": "assistant_turn", "t": 32.8, "agent_id": "teresa", "text": "Who has it now?", "interrupted": True},
    {"type": "turn_timing", "t": 40.0, "turn": 2, "agent_id": "teresa", "vad_speech_end": 31.0,
     "first_audio_played": 34.0},
]


def test_the_transcript_alternates_in_time_order_with_a_turn_number():
    tr = T.build_transcript(EVENTS)
    assert [(x["speaker"], x["text"]) for x in tr] == [
        ("learner", "Hello, how can I help?"), ("teresa", "I have already called twice."),
        ("learner", "I am sorry about that."), ("teresa", "Who has it now?")]
    assert [x["n"] for x in tr] == [1, 2, 3, 4]
    assert tr[3]["interrupted"] is True and tr[1]["interrupted"] is False


def test_beats_are_listed_in_the_order_they_fired_and_probes_are_marked():
    assert T.beats_fired(EVENTS) == [
        {"id": "t1_third_time", "index": 0, "probing": False, "t": 7.3},
        {"id": "t2_identity", "index": 1, "probing": True, "t": 31.0}]


def test_reply_latency_is_speech_end_to_first_audio_played():
    lat = T.reply_latencies(EVENTS)
    assert [round(x, 2) for x in lat] == [2.2, 3.0]
    assert abs(T.percentile(lat, 50) - 2.6) < 1e-9      # linear interpolation
    assert abs(T.percentile(lat, 90) - 2.92) < 1e-9
    assert T.percentile([], 50) is None


def test_a_missing_timing_field_is_skipped_not_guessed():
    ev = [{"type": "turn_timing", "turn": 1, "vad_speech_end": None, "first_audio_played": 3.0},
          {"type": "turn_timing", "turn": 2, "vad_speech_end": 1.0}]
    assert T.reply_latencies(ev) == []


def test_it_reads_a_jsonl_file_and_ignores_a_torn_last_line(tmp_path):
    p = tmp_path / "events.jsonl"
    p.write_text("\n".join(json.dumps(e) for e in EVENTS) + '\n{"type": "user_tu', encoding="utf-8")
    assert len(T.read_events(p)) == len(EVENTS)
    assert T.read_events(tmp_path / "nope.jsonl") == []


def _tt(turn, vad, first):
    return {"type": "turn_timing", "turn": turn, "vad_speech_end": vad, "first_audio_played": first}


def test_latency_skips_turns_started_by_a_keep_going_probe():
    """Seen in CS3 strong s1: probe turns reuse the last learner turn's vad_speech_end, so
    they looked like 125 to 141 s replies."""
    ev = [{"type": "user_turn"}, {"type": "assistant_turn"}, _tt(1, 10.0, 12.0),
          {"type": "user_turn"}, {"type": "assistant_turn"}, _tt(2, 148.6, 151.0),
          {"type": "keep_going_probe", "trigger_id": "keep_going_1"}, {"type": "assistant_turn"}, _tt(3, 148.6, 273.7),
          {"type": "keep_going_probe", "trigger_id": "keep_going_2"}, {"type": "assistant_turn"}, _tt(4, 148.6, 289.8)]
    assert [round(x, 1) for x in T.reply_latencies(ev)] == [2.0, 2.4]
    assert [round(x, 1) for x in T.reply_latencies(ev, include_probes=True)[2:]] == [125.1, 141.2]


def test_a_learner_turn_after_a_probe_counts_again():
    ev = [{"type": "keep_going_probe"}, {"type": "assistant_turn"}, _tt(1, 5.0, 99.0),
          {"type": "user_turn"}, {"type": "assistant_turn"}, _tt(2, 120.0, 122.0)]
    assert T.reply_latencies(ev) == [2.0]


def test_probe_turns_are_counted_so_the_report_can_say_how_many_were_skipped():
    ev = [{"type": "keep_going_probe"}, {"type": "assistant_turn"}, _tt(1, 5.0, 60.0),
          {"type": "user_turn"}, {"type": "assistant_turn"}, _tt(2, 70.0, 72.0)]
    assert T.probe_turns(ev) == 1


def test_a_turn_started_by_a_keep_going_probe_is_flagged_in_the_transcript():
    ev = [{"type": "user_turn", "t": 1.0, "text": "Goodbye."}, {"type": "assistant_turn", "t": 2.0, "agent_id": "teresa", "text": "Goodbye."},
          {"type": "keep_going_probe", "t": 5.0}, {"type": "assistant_turn", "t": 6.0, "agent_id": "teresa", "text": "Still there?"},
          {"type": "user_turn", "t": 9.0, "text": "Yes."}, {"type": "assistant_turn", "t": 10.0, "agent_id": "teresa", "text": "Good."}]
    tr = T.build_transcript(ev)
    assert [r["probe"] for r in tr] == [False, False, True, False, False]
