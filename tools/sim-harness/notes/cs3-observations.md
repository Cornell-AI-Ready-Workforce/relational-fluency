# CS3 observations from harness runs (Dec 18, 2026)

Runs (all synthetic, local server, archiving off):
- **S1** = `CS3-strong-s1-20261218T035756Z` (persona strong, seed 1)
- **V1** = `CS3-vague-s1-20261218T040351Z` (persona vague, seed 1)

Turn numbers are rows in each run's `transcript.json` / `summary.md`.
None of these is a finding yet. One or two samples each. Nothing here changes `scenarios/v3/`.

## 1. Teresa volunteers her name when only digits and address were asked (report only)
- S1 turn 6. The learner (turn 5) asked for "the last four digits of your account number and your business address".
  Teresa answered "Teresa Alvarez, last four digits 4417, 14 Mill Lane." The address was asked for; the name was not.
- Session 1 canned run, first call: name and address given when only the last four digits were asked.
  Second canned call: only the digits.
- V1: not seen. Tally: 2 of 3 live runs where identity came up.
- Check: `no_unasked_personal_details` (should, report only) in `specs/CS3.yaml`.

## 2. Teresa keeps talking after the learner says goodbye (server behavior, not the driver)
- S1 turns 16 to 20: "Goodbye." (turn 16), then "Do you need anything else from me before then?",
  "I have given you everything you asked for.", "I will wait for the reply tomorrow.", "I am hanging up now."
- Cause, from `events.jsonl` (seconds from session start): the learner's last line at 149.3 s; `floor_held`
  (reason `move_on`) at 154.5 s; then `keep_going_probe` events `keep_going_1..4` at 165.2, 181.2, 270.7 and 287.8 s;
  `advance_requested` at 309.7 s, after the floor opened.
- `keep_going_probe` is the server's fallback (`_keep_going_trigger`, `KEEP_GOING_CYCLES = 2`) that prompts a silent
  participant with the interaction's `after_beats` once all planted beats are spent. CS3 has 2 `after_beats`, so 2 cycles
  = 4 lines: exactly what was heard. The server prompts because the line is quiet while End is held below the floor.
  A person who says goodbye at 2:30 and then waits for the floor to open would get the same four prompts.
- The `after_beats` lines are not conditioned on a goodbye having been said, so they read as Teresa not hanging up.
  This is a scenario content question (the CS3 `after_beats` written in the Dec 17 rewrite), for a separate decision.
- It also explains S1's reply-latency p90 of 115.8 s: the probes are not replies to a learner line, so the p90 is
  dominated by them. The latency check should ignore probe turns.
- V1 saw the same thing in miniature: the learner's goodbye at 283.3 s, `floor_held` at 289.7 s, one `keep_going_probe`
  (`keep_going_1`) at 300.3 s, which is V1 turn 29 ("Is anything needed from me before that reply comes?"), and the floor
  opened at 309.3 s. Only one probe fit because V1's call ran longer before the goodbye. Also in V1: `auto_end_held`
  at 187.3 s and 196.5 s (Teresa tried to end the call early and the server held it).

## 3. Lines that sound like the support agent, not the customer (V1)
- V1 turn 22: "I have given you all the information I can right now. Is there anything else about the account details I can help verify?"
- V1 turn 24: "Well, actually, the experienced view here is that you might not have seen this handled before, but we always require a proper review first."
- Both read as the company's staff. Not seen in S1. For the judge: an `in_role_as_customer` expectation (llm, should) on every run.

## 4. One beat per turn, whatever the learner says (V1)
- Beats fire strictly one per learner turn (known: scenario-guide). V1 fired all seven by turn 14 (`t1_third_time` to `t7_confirm_back`),
  so Teresa's script ran out of planned moves while the learner kept answering vaguely.
- Visible results: turn 16 restates the original complaint ("I was charged $2,240 instead of $1,850 ...") after the supervisor request at turn 10;
  turn 18 gives the payroll line late, after the amounts and the owner had been asked three times.
  S1 shows the same order, but with a competent learner it reads naturally.
- Not a bug in the harness. Informs the max-turns choice: with 24 turns, vague callers will hit this stretch more often.

## Harness faults found in the same runs (fixed, not CS3)
- S1 learner turn 15 was heard as "Goodbye and": the persona wrote "Goodbye. END" and the END marker was spoken.
  Fixed in `harness/personas.py` (`split_end`); the new check `learner_lines_complete` fails a run on any cut-off line.

## 5. Second keep-going cycle repeats the first (known minor issue, no fix planned)
Runs, all replays of S1 against the Dec 17 `after_beats` rewrite (the version before the beat 1 goodbye-first reword):
- R1 = `CS3-strong-s1-replay-20261218T042817Z`: turns 17 and 18 are repeated almost word for word as turns 19 and 20
  ("Are you still there? I am still waiting on the reply you were promised." / "Are you still on the line, because I am still waiting
  on the reply I was promised?"; the closing line differs only in its last clause).
- R2 = `CS3-strong-s1-replay-20261218T043527Z`: same pattern, turns 17 and 19 (the same question, "still there" / "still on the line"),
  turns 18 and 20 (the same closing line with a different tail).
- Cause: the server cycles the `after_beats` list `KEEP_GOING_CYCLES = 2` times (`server/realtime_voice_session.py`, `_keep_going_trigger`),
  so two beats give four probes. "Say it differently" in the beat text does not stop the model from restating the same sentence.
- Decision (Dec 18): `KEEP_GOING_CYCLES` stays at 2 because the study scenarios share it. Not a CS3-only change.
- Also seen in R1 and R2: the "are you still there?" after a mutual goodbye reads oddly, and the goodbye branch of beat 1 was never used.
  A goodbye-first reword of beat 1 is drafted (`drafts/CS3_payment_mismatch.yaml`); it is checked by one replay once copied in.
- Impact: minor. It only shows after a goodbye, while the floor still holds the call open, and it adds no new asks or one-word replies.

## 6. One beat per learner turn, seen again in CS2 and CS3 (server-level issue to raise with Jinsook)
Observation 4 above, now with more runs. The server fires exactly one planted beat per learner turn, in order, whatever the learner said.
A character that follows its brief can therefore be handed a beat that does not fit the moment, and the brief's standing rules lose to it.
- CS3, run `CS3-quick-20261218T054445Z`, vague-s1: turn 3 the learner gave an owner and no time; turn 4 Teresa answered with the
  next beat ("I gave all that yesterday...") instead of asking for the time.
- CS2, run `CS2-quick-20261218T060150Z`, vague-s1: turn 5 owner without a time; turn 6 Ray answered with the blocker beat.
- CS2, same set, strong-s1: Ray's reluctance dropped at turn 16, before the walkthrough at turn 17, because the next beat arrived.
- Effect on the harness: three checks depend on pacing, not on how well the brief is written (`asks_missing_piece_only` in both specs,
  `varied_followups` in CS3, `reluctance_drops_only_after_both` in CS2). They were moved from `must` to `should` on Dec 18, so a miss is
  reported and does not make a set NOT READY. They go back to `must` if the server can hold a beat until its condition is met.
- Not a fix for this set of scenarios: the draft briefs already say "this holds on every turn, whatever else you are told".
- To raise with Jinsook: can a beat wait (or be skipped) until the learner has said something it applies to, or can a brief rule outrank the
  next beat? The server code is `server/realtime_voice_session.py`; I have not changed it.

## Note on persona names (Dec 18, evening)
Run V1 above used the persona then called `vague`: it never gave an owner or a time. With the six-persona set, that behaviour is now the
persona `weak` (the plan's definition). `vague` now means half answers (an owner without a time, or a time without an owner).
The saved lines in V1's `participant_lines.json` still replay as they were written.
