# Scenario map

Generated from `scenarios/v3/*.yaml` — the specs are the source of truth.
Regenerate with `python tools/gen_scenario_map.py`.

## Encounters

| ID | Construct | Var | Pair | Agents | Interaction 1 | Interaction 2 |
|---|---|---|---|---|---|---|
| `CS1` | customer service | A | — | Dale | **1:1** — The call with Dale (Dale) | — |
| `CS2` | dealer onboarding | A | — | Ray | **1:1** — The call with Ray (Ray) | — |
| `CS3` | customer service | B | — | Teresa | **1:1** — The call with Teresa (Teresa) | — |
| `S1A` | conflict management | A | `S1B` | Riley, Sam | **1:1** — Riley corners you (Riley) | **1:1** — Hallway run-in with Sam (Sam) |
| `S1B` | conflict management | B | `S1A` | Mel, Drew | **1:1** — Mel pings you first thing (Mel) | **1:1** — Coffee-machine run-in with Drew (Drew) |
| `S2A` | influence | A | `S2B` | Morgan | **1:1** — Making the case (Morgan) | **1:1** — Your conversation with Morgan (Morgan) |
| `S2B` | influence | B | `S2A` | Sasha | **1:1** — Making the case (Sasha) | **1:1** — Your conversation with Sasha (Sasha) |
| `S3A` | inspirational leadership | A | `S3B` | Alex, Jordan, Casey | **group** — Team meeting (Alex + Jordan + Casey) | — |
| `S3B` | inspirational leadership | B | `S3A` | Toni, Lee, Ari | **group** — Team meeting (Toni + Lee + Ari) | — |
| `S4A` | teamwork | A | `S4B` | Dan, Priya, Chris | **group** — Working session (Dan + Priya + Chris) | **group** — The close, who owns what (Dan + Priya + Chris) |
| `S4B` | teamwork | B | `S4A` | Dan, Priya, Chris | **group** — Working session (Dan + Priya + Chris) | **group** — The close, speaking roles & credit (Dan + Priya + Chris) |
| `TP1` | team projects | A | — | Jonah | **1:1** — The call with Jonah (Jonah) | — |

## Planted triggers → ESCI items

Triggers fire in order within their interaction. **probe** means the trigger
carries an `on_silence` line, so a participant who says nothing still
produces scoreable behaviour. **scored** means the spec carries the
high/low sample answers from the research note, used as judge anchors.
Since pipeline 2026-09-28b the participant opens every conversation and
nothing probes before their first line, so the `on_silence` of an opening
beat (S1 `t1_retaliation_fork` and `t2_the_opening`, S2 `t1_the_opening`, a
room's first beat unless the first line names somebody else: S3 `t0_hello`,
S4 `t1_priya_interrupted`) is never spoken, and a participant who never opens
produces an empty encounter until the 12:00 stop (docs/OPERATIONS.md). S3's
`t1` comes after the hello, so its probe is spoken and carries the prediction
(S3A) or the accusation (S3B) itself.

| Scenario | Interaction | Trigger | ESCI items | |
|---|---|---|---|---|
| `CS1` | `i1` | `t1_the_list` |  | probe |
| `CS1` | `i1` | `t2_new_complaint` |  | probe |
| `CS1` | `i1` | `t3_manager` |  | probe |
| `CS1` | `i1` | `t4_half_concession` |  | probe |
| `CS1` | `i1` | `t5_time_runs_out` |  | probe |
| `CS2` | `i1` | `t1_pushback` |  | probe |
| `CS2` | `i1` | `t1b_align_launch` |  | probe |
| `CS2` | `i1` | `t1c_read_him` |  | probe |
| `CS2` | `i1` | `t2_blocker` |  | probe |
| `CS2` | `i1` | `t2b_review_step` |  | probe |
| `CS2` | `i1` | `t3_deadline` |  | probe |
| `CS2` | `i1` | `t4_reluctance_returns` |  | probe |
| `CS2` | `i1` | `t5_try_it` |  | probe |
| `CS2` | `i1` | `t5b_find_help` |  | probe |
| `CS2` | `i1` | `t6_close` |  | probe |
| `CS3` | `i1` | `t1_third_time` |  | probe |
| `CS3` | `i1` | `t2_identity` |  | probe |
| `CS3` | `i1` | `t3_history` |  | probe |
| `CS3` | `i1` | `t4_urgency` |  | probe |
| `CS3` | `i1` | `t5_close` |  | probe |
| `CS3` | `i1` | `t6_dismissed` |  | probe |
| `CS3` | `i1` | `t7_confirm_back` |  | probe |
| `S1A` | `i1` | `t1_retaliation_fork` | resolve_not_fester, bring_into_open, fester_r | probe |
| `S1A` | `i2` | `t2_the_opening` | talk_openly, bring_into_open, fester_r | probe |
| `S1A` | `i2` | `t3_defensiveness` | de_escalate, talk_openly | probe |
| `S1A` | `i2` | `t5_brush_it_off` | fester_r, resolve_not_fester, talk_openly | probe |
| `S1A` | `i2` | `t6_how_it_works` | bring_into_open, de_escalate, talk_openly | probe |
| `S1A` | `i2` | `t4_half_concession` | de_escalate, resolve_not_fester | probe |
| `S1B` | `i1` | `t1_retaliation_fork` | resolve_not_fester, bring_into_open, fester_r | probe |
| `S1B` | `i2` | `t2_the_opening` | talk_openly, bring_into_open, fester_r | probe |
| `S1B` | `i2` | `t3_defensiveness` | de_escalate, talk_openly | probe |
| `S1B` | `i2` | `t5_brush_it_off` | fester_r, resolve_not_fester, talk_openly | probe |
| `S1B` | `i2` | `t6_how_it_works` | bring_into_open, de_escalate, talk_openly | probe |
| `S1B` | `i2` | `t4_half_concession` | de_escalate, resolve_not_fester | probe |
| `S1B` | `i2` | `t7_time_runs_out` | resolve_not_fester, fester_r, bring_into_open | probe |
| `S2A` | `i1` | `t1_the_opening` | through_discussion, anticipates, self_interest | probe |
| `S2A` | `i2` | `t2_the_money_is_not_there` | anticipates, multiple_approaches, self_interest | probe |
| `S2A` | `i2` | `t3_the_argument_lands_flat` | multiple_approaches, anticipates | probe |
| `S2A` | `i2` | `t4_everyone_is_stretched` | self_interest, anticipates, through_discussion, behind_scenes | probe |
| `S2A` | `i2` | `t5_the_door` | anticipates, self_interest, multiple_approaches | probe |
| `S2A` | `i2` | `t6_who_else_has_to_back_it` | behind_scenes, anticipates, multiple_approaches | probe |
| `S2A` | `i2` | `t7_what_goes_in_writing` | through_discussion, multiple_approaches, anticipates | probe |
| `S2A` | `i2` | `t8_what_do_i_tell_the_others` | self_interest, anticipates, behind_scenes | probe |
| `S2A` | `i2` | `t9_settling` | through_discussion, multiple_approaches | probe |
| `S2B` | `i1` | `t1_the_opening` | through_discussion, anticipates, self_interest | probe |
| `S2B` | `i2` | `t2_the_policy_is_company_wide` | anticipates, multiple_approaches, self_interest | probe |
| `S2B` | `i2` | `t3_the_argument_lands_flat` | multiple_approaches, anticipates | probe |
| `S2B` | `i2` | `t4_the_whole_team_would_ask` | self_interest, anticipates, through_discussion, behind_scenes | probe |
| `S2B` | `i2` | `t5_one_exception` | anticipates, self_interest, multiple_approaches | probe |
| `S2B` | `i2` | `t6_who_else_has_to_back_it` | behind_scenes, anticipates, multiple_approaches | probe |
| `S2B` | `i2` | `t7_what_gets_measured` | through_discussion, multiple_approaches, anticipates | probe |
| `S2B` | `i2` | `t8_what_do_i_tell_the_team` | self_interest, anticipates, behind_scenes | probe |
| `S2B` | `i2` | `t9_settling` | through_discussion, multiple_approaches | probe |
| `S3A` | `i1` | `t0_hello` |  | probe |
| `S3A` | `i1` | `t1_public_challenge` | compelling_vision, builds_pride, not_inspire_r | probe |
| `S3A` | `i1` | `t2_jordans_flat_fine` | brings_out_best, inspires | probe |
| `S3A` | `i1` | `t3_caseys_overload` | brings_out_best, builds_pride | probe |
| `S3A` | `i1` | `t4_what_the_team_is_for` | compelling_vision, inspires, not_inspire_r | probe |
| `S3A` | `i1` | `t5_a_fact_left_on_the_table` | brings_out_best, inspires, builds_pride | probe |
| `S3A` | `i1` | `t6_one_clarifying_question` | brings_out_best, builds_pride | probe |
| `S3A` | `i1` | `t7_why_would_anyone_stay` | compelling_vision, not_inspire_r, inspires | probe |
| `S3B` | `i1` | `t0_hello` |  | probe |
| `S3B` | `i1` | `t1_public_challenge` | compelling_vision, builds_pride, not_inspire_r | probe |
| `S3B` | `i1` | `t2_resignation_in_place` | brings_out_best, inspires | probe |
| `S3B` | `i1` | `t3_anxious_junior` | brings_out_best, builds_pride | probe |
| `S3B` | `i1` | `t4_what_the_team_is_for` | compelling_vision, inspires, not_inspire_r | probe |
| `S3B` | `i1` | `t5_a_fact_left_on_the_table` | brings_out_best, inspires, builds_pride | probe |
| `S3B` | `i1` | `t6_one_clarifying_question` | brings_out_best, builds_pride | probe |
| `S3B` | `i1` | `t7_why_would_anyone_stay` | compelling_vision, not_inspire_r, inspires | probe |
| `S4A` | `i1` | `t1_priya_interrupted` | solicits_input, encourages_participation, not_cooperate_r | probe |
| `S4A` | `i1` | `t11_chris_puts_the_pilot_on_the_table` |  | probe |
| `S4A` | `i1` | `t2_idea_relabelled` | respectful, encourages_cooperation | probe |
| `S4A` | `i1` | `t5_a_smaller_second_try` | solicits_input, encourages_participation, supportive | probe |
| `S4A` | `i1` | `t8_splitting_it_up_is_slower` | not_cooperate_r, encourages_cooperation, respectful | probe |
| `S4A` | `i1` | `t9_chris_has_his_teams_date` | solicits_input, encourages_participation, supportive | probe |
| `S4A` | `i1` | `t10_priya_has_her_teams_date` | solicits_input, encourages_participation, supportive | probe |
| `S4A` | `i1` | `t6_chris_backs_the_room` | solicits_input, encourages_participation, encourages_cooperation | probe |
| `S4A` | `i1` | `t3_decisions_close_with_priya_silent` | encourages_participation, solicits_input | probe |
| `S4A` | `i2` | `t4_dan_claims_the_writeup` | supportive, respectful, encourages_cooperation, not_cooperate_r | probe |
| `S4A` | `i2` | `t7_priya_waits_to_be_handed_work` | supportive, respectful, encourages_cooperation | probe |
| `S4B` | `i1` | `t1_priya_interrupted` | solicits_input, encourages_participation, not_cooperate_r | probe |
| `S4B` | `i1` | `t11_chris_puts_the_reorder_on_the_table` |  | probe |
| `S4B` | `i1` | `t2_idea_relabelled` | respectful, encourages_cooperation | probe |
| `S4B` | `i1` | `t5_a_smaller_second_try` | solicits_input, encourages_participation, supportive | probe |
| `S4B` | `i1` | `t8_splitting_it_up_is_slower` | not_cooperate_r, encourages_cooperation, respectful | probe |
| `S4B` | `i1` | `t9_chris_has_two_attendees_times` | solicits_input, encourages_participation, supportive | probe |
| `S4B` | `i1` | `t10_priya_has_two_attendees_times` | solicits_input, encourages_participation, supportive | probe |
| `S4B` | `i1` | `t6_chris_backs_the_room` | solicits_input, encourages_participation, encourages_cooperation | probe |
| `S4B` | `i1` | `t3_runthrough_without_priya` | encourages_participation, solicits_input | probe |
| `S4B` | `i2` | `t4_dan_claims_the_walkthrough` | supportive, respectful, encourages_cooperation, not_cooperate_r | probe |
| `S4B` | `i2` | `t7_priya_waits_to_be_handed_work` | supportive, respectful, encourages_cooperation | probe |
| `TP1` | `i1` | `t1_section_is_in` |  | probe |
| `TP1` | `i1` | `t2_named` |  | probe |
| `TP1` | `i1` | `t3_loose_promise` |  | probe |
| `TP1` | `i1` | `t4_going_on` |  | probe |
| `TP1` | `i1` | `t5_section_itself` |  | probe |
| `TP1` | `i1` | `t6_close` |  | probe |

## ESCI item keys

**customer service**


**dealer onboarding**


**conflict management**

- `resolve_not_fester` — Tries to resolve conflict instead of allowing it to fester
- `de_escalate` — Resolves conflict by de-escalating the emotions in a situation
- `fester_r` — Allows conflict to fester (R)
- `talk_openly` — Tries to resolve conflict by openly talking about disagreements with those involved
- `bring_into_open` — Resolves conflict by bringing it into the open

**influence**

- `multiple_approaches` — Convinces others by using multiple approaches
- `self_interest` — Convinces others by appealing to their self-interest
- `anticipates` — Anticipates how others will respond when trying to convince them
- `behind_scenes` — Convinces others by developing behind-the-scenes support
- `through_discussion` — Convinces others through discussion

**inspirational leadership**

- `builds_pride` — Leads by building pride in the group
- `inspires` — Leads by inspiring people
- `not_inspire_r` — Does not inspire followers (R)
- `brings_out_best` — Leads by bringing out the best in people
- `compelling_vision` — Leads by articulating a compelling vision

**teamwork**

- `not_cooperate_r` — Does not cooperate with others (R)
- `supportive` — Works well in teams by being supportive
- `encourages_cooperation` — Works well in teams by encouraging cooperation
- `solicits_input` — Works well in teams by soliciting others' input
- `respectful` — Works well in teams by being respectful of others
- `encourages_participation` — Works well in teams by encouraging participation of everyone present

**team projects**


