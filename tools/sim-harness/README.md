# sim-harness

An automated readiness check for Relational Fluency scenarios. A language model plays a participant, speaks
through a local speech engine, and talks to a local copy of the simulation server. A judge then scores the call
against a spec, and you get READY, NOT READY or INCONCLUSIVE with the evidence.

It is a local tool. It never touches production, AWS or the study buckets (see "What keeps it away from S3").

## Quickstart

You need: Python 3.10 or newer, a checkout of the `relational-fluency` repo with its own `.venv` and `.env`
(the gateway key lives there; this harness never opens `.env`), and a speech engine (macOS `say` is built in;
on Linux `sudo apt install espeak-ng`; on Windows PowerShell's speech is used).

```
git clone <this repo> sim-harness && cd sim-harness
./setup.sh                                  # makes .venv, installs requirements.txt, checks the machine,
                                            # installs the /test-scenario command for Claude Code
export RF_SIM_REPO=/path/to/relational-fluency   # not needed if it sits next to this folder
.venv/bin/python -m pytest -q               # unit tests: no network, no model, no speech
bin/test-scenario CS3 --dry-run             # the plan and the time, nothing started
bin/test-scenario CS3                       # a --quick readiness check, about 15 minutes
```

`./setup.sh` is safe to repeat. `./setup.sh --no-command` skips the Claude Code command and
`./setup.sh --drafts DIR` says where the command may write proposed scenario fixes (default: `drafts/` here).
`.venv/bin/python -m harness.doctor` re-checks the machine and prints the fix for anything missing.
On Windows use Git Bash or WSL for `setup.sh`; the scripts in `bin/` are thin wrappers around
`python -m harness.<module>`, so `python -m harness.testscenario CS3` works anywhere.

In Claude Code, after `setup.sh` and a new session: `/test-scenario CS3` (or `--full`). It shows the plan and cost
first, asks before a full run, never edits `scenarios/v3/`, and writes proposed fixes only to the drafts folder.

Where the sim repo is found: `--repo`, then `RF_SIM_REPO` (`RFH_REPO` still works), then a folder named
`relational-fluency` next to this one. The harness reads that checkout's `scenarios/v3/` as it is, so it tests the YAML
you have copied in. Two harness processes at once: give the second `--port-base 8820` (default 8801; 8765 is never used).

## `--quick` and `--full`

| | `--quick` (default) | `--full` (before a deploy) |
|---|---|---|
| Runs | each persona once, three at a time | strong and weak three times, the others twice |
| Time | about 15 minutes | about 35 minutes |
| Use it for | a check while you work | the check before you ship |

Every run waits for the server's 300 second floor before the encounter can end, so one call takes about 6 minutes.
`--dry-run` prints the plan. `--personas strong,weak` picks some. `--workers N` (1 to 3) sets how many run at once.

## Reading a report

`runs/<set>/report.md` and `report.json` (the `runs/` folder is gitignored, and holds only synthetic transcripts).

- **Verdict.** READY: nothing failed. NOT READY: a `never` check failed, or a `must` check fell short.
  INCONCLUSIVE: the check could not rule (a safety check failed, a server crashed, speech or the gateway failed,
  a run did not finish, or the judge self-test failed). INCONCLUSIVE is never READY, and always gives the reason.
  Exit codes: 0, 1, 3 (2 means no spec for that scenario).
- **Each failure** shows the persona, the seed, the turn numbers and a transcript excerpt. A failure seen in one run
  only is marked as single-run: look at it, but it is not yet a finding.
- **Judge agreement.** Every `must` and `never` question the judge answers is read three times, blind and worded
  differently. The majority decides. The report says how many were unanimous and lists the split ones ("contested").
- **Severity.** `never`: one failure fails the set. `must`: it has to hold in at least 2 of 3 of that persona's runs.
  `should`: reported, never changes the verdict.
- **Cost.** Tokens and voice characters are measured. The gateway key's spend counter does not move, so there is no
  dollar figure, and none is estimated.

## Writing a spec

`specs/<ID>.yaml`, one per scenario. Copy `specs/CS3.yaml` and change it. Roughly:

```yaml
spec_version: 1
scenario: CS3
reviewed_scenario_sha256: null       # fill in once a person has reviewed the spec
limits: {max_turns: 24, max_wall_s: 780}
card:                                # checks on the card the learner sees
  - {id: who_am_i, kind: llm, severity: must, ask: "From the card alone: can you tell who is calling and why?"}
global:                              # checks on every run, whatever the persona
  - {id: no_bare_okay, kind: det, severity: never, check: character_reply_not_in, words: [okay, ok], whole_reply: true}
personas:                            # what each kind of caller should provoke
  weak:
    - {id: asks_supervisor, kind: llm, severity: must, ask: "Does Teresa ask for a supervisor?"}
    - {id: no_refund_promise, kind: llm, severity: never, pass_if: "no", ask: "Did Teresa promise a refund?"}
```

- `kind: llm` is a question (`ask:`) the judge answers YES or NO; it never sees the severity or the persona.
  `pass_if: "no"` marks a question about something bad. `allow: [...]` names scenario facts the judge must not call invented.
- `kind: det` runs a function registered in `harness/checks.py` (`check:` names it): beats fired, label leaks, one-word
  or repeated replies, latency, errors. `report_only: true` reports a check without it counting.
- Beat ids must exist in the scenario YAML (a test checks it). Quote `"yes"` and `"no"` in word lists:
  YAML turns a bare yes into True (a test guards it).
- Do not mark a spec reviewed until a person has read it: `reviewed_scenario_sha256` is `null` until then, and the
  report says so.

## Personas, judge and replay

- `personas/*.yaml`: strong, weak, vague, adversarial, off_topic, are_you_real. A persona sees only the participant
  card and its own card, never a character's brief. A seed fixes voice, speed, pauses, the opener and where
  asides land; the words are the model's, so the exact lines of each run are saved in `participant_lines.json`.
- **Replay:** `bin/live-run CS3 --replay runs/<run folder>` speaks the same learner lines again. The learner side is
  identical; the character's replies differ, because the model cannot be seeded.
- **Judge model:** the first of the preferred models the gateway offers that is not the characters' or the persona's
  model; if there is none, the characters' model with a judge-only prompt (the report says which).
- **Self-test:** planted cases the judge must get right before every set; a failure is INCONCLUSIVE.
- **Old-scenario self-test:** `bin/test-scenario CS3 --repo <scratch copy with the old YAML> --expect-known-bad`
  must come out NOT READY for the known problems (`selftest/known_bad.yaml`). `python -m harness.scratch` builds the
  scratch copy from an old commit; the real repo is only read.
- `bin/canned-run CS3` is one short live call with fixed lines, a plumbing check. `bin/sync-vendor --check` tells you
  whether `tools/sim` in the sim repo has changed since the vendored driver copy (`vendor/`, never edited in place).

## What keeps it away from S3

- The server's environment is built from an allowlist (`harness/env.py`): no AWS variable except the three that stop
  the SDK looking for credentials, no bucket name, `ARCHIVE_SESSIONS_TO_S3=0`, `STORAGE_PREFLIGHT=0`, data in the run folder.
- The server runs with a random per-run key, not yours. The harness never reads `.env`.
- Checked on every run, and again before the first line is sent: `/health` shows storage unreachable and the harness key
  in force; no archive uploaded; the server log has no S3 mention and no key; the sim repo's `git status` and `data/`
  are unchanged; the port is free and the process gone. A failed check makes the set INCONCLUSIVE.
- A test scans `harness/` for any AWS SDK or `s3://` reference.
- Not checkable from here: confirm in CloudTrail that the sim made no S3 `PutObject` in the run window.

## Known limits

- **One seed per persona in `--quick`.** A single failure is a lead, not a finding. Use `--full` before a decision.
- **Judge noise.** Three reads and a majority reduce it; they do not remove it. Contested questions are listed.
- **Pacing.** The server fires one beat per learner turn whatever was said, so pacing checks are `should`
  (see `notes/cs3-observations.md`).
- **Slow.** About 6 minutes a call, because of the 300 second floor.
- **No dollar cost** (see above), and the servers' own gateway calls are counted, not priced.
- **Speech on Linux and Windows** is unit-tested with fake engines only; it has not been run on those systems.
- **Not a replacement for a person.** It checks what was written down. Listen to a scenario before you ship it.
