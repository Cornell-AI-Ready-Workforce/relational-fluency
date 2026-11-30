# Deployed release. Committed on purpose: the running version is then visible in
# git history, and a plain `tofu apply` cannot accidentally fall back to the
# non-existent :bootstrap placeholder.
#
# THE PIN IS THE TRUTH OR IT IS A ROLLBACK. This line read 3cf8496 while the
# live service was running cabc1dd — two releases newer. It happened a second
# time: cabc1dd was pinned here while production had moved on to df1ab83.
# That is not a stale comment; it is a loaded gun, because the documented
# procedure for almost
# anything else in this directory ends in `tofu apply`. Run as written, against
# the value that was here, it rolls production back two releases, prints
# "Apply complete!", and leaves an ECS deployment that goes healthy. Every
# symptom after that is a missing feature in a build nobody believes is running.
#
# So: pinned to the truth, and the truth is now recorded beside it. The
# `deployed:` line below names the ECS task-definition revision this tag was
# checked against, and tests/test_terraform_persistence.py requires it to be
# present — change the tag and you have to say what you verified.
#
# To release a new build (docs/OPERATIONS.md, "Releasing a build"):
#   1. docker build --platform linux/amd64 --build-arg BUILD_SHA=$SHA -t $REPO:$SHA . && docker push
#      (or the build-platform-image workflow, which passes BUILD_SHA itself)
#   2. by PR: update container_image below to $SHA, and re-verify and update
#      the `deployed:` line (describe-services gives the running revision)
#   3. after it merges: python -m tools.sim.check, then tools/deploy.sh from an
#      up-to-date main; it refuses to plan from anywhere else
#   4. tofu -chdir=infra/terraform apply tfplan.bin, then check /health "build"
#
# deployed: relational-fluency-agent:109 carries e7aa339, verified 2026-11-29
#   (describe-services; env ELEVENLABS_TTS_ID eleven_v3_conversational); this
#   tag (473a531, main with #360 #362) is built with BUILD_SHA and pushed,
#   awaiting the apply.
container_image = "540586745717.dkr.ecr.us-east-1.amazonaws.com/relational-fluency/platform:473a531"

# Live voice model. gpt-realtime-2.1 since 2026-09-18: the Gemini live routes
# are being deprecated and the native-audio one is losing sessions to a gateway-side Vertex credentials error.
#
# THIS VALUE AND server/voice/realtime.py REALTIME_FAMILIES MOVE TOGETHER. The
# server resolves REALTIME_MODEL to a family row to decide input sample rate,
# autofire wait, turn-detection, whether text conversation items are accepted
# and whether room members get tools. Setting a model with no row of its own
# falls back to the plain-gemini row, which feeds native-audio 16 kHz input —
# the documented permanent-silence failure (session accepted, no transcription,
# no reply, no error). The native-audio row was added in the same merge that
# set this line; do not change one without the other.
#
# The fallback for the deprecation is `gpt-realtime-2.1`, which also has a row.
# 2026-10-15: the cascade (server/voice/cascade.py), which has its own row:
# nto.gemini-4-argon hears and replies, nto.gemini-3.5-flash-lite writes the
# transcript, ElevenLabs eleven_v4 speaks. It needs the ElevenLabs key in
# Secrets Manager (relational-fluency/elevenlabs-api-key) BEFORE the apply: the
# task reads that secret only when actor_model starts with `cascade`, and ECS
# refuses to start a task whose secret has no value.
actor_model = "cascade-argon-elevenlabs"

# ElevenLabs model (2026-11-29): eleven_v3_conversational instead of eleven_v4.
# Testers heard v4 as a "voice change": its pitch spikes (Sam: 9.4% of voiced
# frames above 220 Hz vs 2.7%). Half the character cost, first audio ~290 ms vs
# ~660 ms, same text-to-dialogue endpoint. Sam sounds deeper (101 vs 134 Hz).
elevenlabs_tts_id = "eleven_v3_conversational"
# The director's routing call is off the room's critical path (DIRECTOR_ROUTE
# in .env.example); 1:1 steering never waited on it.
director_route = "0"

# The spoken reply: flash-lite, for first-token latency (0.6-0.9 s against Argon's
# 2.5-3 s). Argon stays on steering and the director.
cascade_llm_model = "nto.gemini-3.5-flash-lite"

# Retention: study_data_retention_days defaults to 0 = no expiration rule
# (PI decision, 2026-09-17: recordings are kept until deleted by hand). To
# expire recordings instead, set a positive number of days here, in a commit:
#
#   study_data_retention_days = ...

# The Qualtrics link behind the "Return to the survey" button on the card a
# finished run ends on. Set 2026-11-28 to the Phase 1 survey itself (PI
# decision; docs/study1-plan.md): the button opens it in a new tab, with run,
# code and pid added, and the card with the code stays open beside it. In the
# same browser Qualtrics reopens the participant's unfinished response only
# while "Allow respondents to finish later" is on in the survey's options; with
# it off this link starts a blank response.
#
# The same setting puts a "Return to the survey" button on two more cards: the
# one for a participant who stopped or could not start, and the one for a
# conversation that failed to start. Those two leave the page for this link.
#
# Empty is NOT the same as unset: the task definition then sets
# SURVEY_RETURN_URL="" and the page shows no button, only the code and the
# words that send the participant back. Nothing errors, on any surface.
survey_return_url = "https://cornell.qualtrics.com/jfe/form/SV_bClj80jCRO4Dmdw"

# Director (routing + stage directions). 3.1-flash-lite answers a routing call in
# about 1 s warm; 2.5-flash took 2.6 to 5.5 s in the same test (2026-09-18), and
# that call sits on the critical path of every group turn.
# nto.gemini-3.5-flash-lite since 2026-09-23 (was nto.gemini-3.1-flash-lite);
# see docs/model-benchmark-2026-09-23.md. Recorded per encounter as
# provenance.director_model.
# nto.gemini-4-argon since 2026-10-15, with every other text role.
director_model            = "nto.gemini-4-argon"
analysis_db_allowed_cidrs = ["128.84.125.179/32"]

# The study-wide code a participant enters in Qualtrics after finishing all four
# encounters. Its VALUE lives in Secrets Manager (relational-fluency/survey-
# completion-code), never here: this repo is public. Put the value first, then
# set this to true (docs/OPERATIONS.md, "The survey completion code").
survey_completion_code_enabled = true
