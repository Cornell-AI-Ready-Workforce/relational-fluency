"""Pipeline 2026-11-28a: a name the line only talks ABOUT does not take the floor.

S4A sim, 2026-11-28 (s_1795890625_7658f9): "Priya, I'm not sure the rollout
plan works for Dan's team or for Chris." went to Chris four times of four,
because the last name in a line won whatever it was doing there. The last name
now wins only among the names the line is said TO; a line that only mentions
names still goes to the last one.
"""
from types import SimpleNamespace

import pytest

from server.realtime_voice_session import RealtimeVoiceSessionRunner as R

AGENTS = [SimpleNamespace(id=n.lower(), name=n)
          for n in ("Priya", "Chris", "Dan", "Alex", "Jordan", "Casey")]


def named(text):
    return R._named_in(SimpleNamespace(_resolve_agents=lambda: AGENTS), text)


@pytest.mark.parametrize("text,who", [
    # The sim's line, and the same shape as a real participant would say it.
    ("Priya, I'm not sure the rollout plan works for Dan's team or for Chris.", "priya"),
    ("Priya, do you agree with Dan?", "priya"),
    ("Priya, what do you think about Dan?", "priya"),
    ("Priya, Chris said the 30th works.", "priya"),
    ("I'm with Dan, Priya.", "priya"),
    # The address carries over a sentence that only mentions someone.
    ("Priya, I'm not sure about this. It doesn't work for Dan's team or for Chris.", "priya"),
    # Whoever is addressed last still wins.
    ("Sorry Priya, but Chris, how are you?", "chris"),
    ("Sorry to cut in, Alex, but I want to hear from Jordan first. "
     "Jordan, how are you holding up?", "jordan"),
    ("Thanks Jordan. Casey, what about you?", "casey"),
    ("Chris said the 30th, Priya, is that okay with you?", "priya"),
    ("Before we decide, Priya, do you agree with this plan?", "priya"),
    ("Actually, Dan, you go first.", "dan"),
    ("What do you make of that, Dan?", "dan"),
    # Handing the floor over without a comma.
    ("Um, okay, Priya. So, what about what about Chris?", "chris"),
    ("Sorry Dan, hold on a second. Let's hear from Priya.", "priya"),
    ("Sorry Priya, but what about Chris?", "chris"),
    ("Thanks, Priya. And Chris?", "chris"),
    # Stored sessions: an address with no comma at all.
    ("Priya did you want to say something?", "priya"),
    ("Yeah. Priya what you said? I think a phased approach would catch issues early.",
     "priya"),
    ("What do you think Chris?", "chris"),
    ("Jordan?", "jordan"),
    # Only mentioned: the last name, as before.
    ("I think Priya should be credited in the write-up.", "priya"),
    ("Chris made a good point about the pilot, I'd like to hear what Priya thinks", "priya"),
    ("Is the 30th fine for Chris and Dan?", "dan"),
    ("That works for Chris, right?", "chris"),
    ("Okay, let's wrap up. Thanks everyone.", None),
])
def test_the_person_spoken_to_takes_the_line(text, who):
    assert named(text) == who
