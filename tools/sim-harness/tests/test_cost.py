"""Cost, measured: only numbers the gateway, the voice service or the run itself
reported. Anything not measurable is listed as such, never filled in with a price
guess."""
from harness import cost as C


def persona_records():
    return [
        {"n": 1, "input_tokens": 100, "output_tokens": 10, "gateway_cost": 0.0, "attempts": 1},
        {"n": 2, "input_tokens": 220, "output_tokens": 14, "gateway_cost": 0.0, "attempts": 2},
    ]


def test_settle_waits_until_two_reads_in_a_row_agree():
    reads = iter([182.0, 182.4, 182.9, 182.9, 182.9])
    sleeps = []
    value, settled = C.settle(lambda: next(reads), interval=10, max_wait=100, sleep=sleeps.append)
    assert (value, settled) == (182.9, True) and sleeps == [10, 10, 10]


def test_settle_gives_up_at_max_wait_and_says_it_did_not_settle():
    n = iter(range(1000))
    value, settled = C.settle(lambda: float(next(n)), interval=10, max_wait=30, sleep=lambda s: None)
    assert settled is False and value is not None


def test_settle_survives_a_failed_read():
    seq = [182.0, None, 182.0, 182.0]
    it = iter(seq)
    value, settled = C.settle(lambda: next(it), interval=5, max_wait=60, sleep=lambda s: None)
    assert (value, settled) == (182.0, True)


def test_upstream_calls_are_counted_by_service_and_purpose():
    ev = [{"type": "upstream_attempt", "upstream": "gateway", "purpose": "stt"},
          {"type": "upstream_attempt", "upstream": "gateway", "purpose": "stt"},
          {"type": "upstream_attempt", "upstream": "elevenlabs", "purpose": "tts"},
          {"type": "user_turn"}]
    assert C.upstream_counts(ev) == {"gateway/stt": 2, "elevenlabs/tts": 1}


def test_character_tts_text_is_counted_in_characters():
    ev = [{"type": "assistant_turn", "text": "Hello there."}, {"type": "assistant_turn", "text": "Okay."}]
    assert C.character_text_chars(ev) == len("Hello there.") + len("Okay.")


def test_the_summary_reports_measured_numbers_and_lists_what_it_could_not_measure():
    m = C.Meter()
    m.spend_before, m.spend_after, m.spend_settled = 182.36179056, 182.36179056, True
    m.voice_before, m.voice_after = 59870, 60310
    m.persona = persona_records()
    s = m.summary(events=[{"type": "upstream_attempt", "upstream": "gateway", "purpose": "actor"}],
                  character_chars=412)
    g = s["measured"]["gateway_key_spend_usd"]
    assert g == {"before": 182.36179056, "after": 182.36179056, "delta": 0.0, "settled": True}
    p = s["measured"]["persona_llm"]
    assert p == {"calls": 2, "input_tokens": 320, "output_tokens": 24, "gateway_reported_cost_usd": 0.0,
                 "retries": 1}
    v = s["measured"]["voice_characters"]
    assert v == {"before": 59870, "after": 60310, "delta": 440}
    assert s["counted"]["server_upstream_calls"] == {"gateway/actor": 1}
    assert s["counted"]["character_text_chars"] == 412
    assert any("tokens" in x for x in s["not_measured"])
    assert "estimate" not in str(s["measured"]).lower()


def test_a_missing_reading_is_none_not_zero():
    m = C.Meter()
    m.persona = persona_records()
    s = m.summary(events=[], character_chars=0)
    assert s["measured"]["gateway_key_spend_usd"]["delta"] is None
    assert s["measured"]["voice_characters"]["delta"] is None
