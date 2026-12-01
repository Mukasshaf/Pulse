# Gamified Behavioral Protocol

PULSE uses a standalone Pygame simulation (`src/game/`) to elicit autonomic arousal across seven realistic adolescent and young-adult stressors in a single supervised sitting (~24 minutes by default, ~27 minutes with `--extended-rest`).

---

## Session Progression & Timing Protocol

```mermaid
flowchart LR
    B["Resting Baseline\n180 s"] --> D["Domain Block (x7, randomized)\nScenario A -> 15 s Rest -> Scenario B -> 30 s Rest"]
    D --> END["Session Debrief"]
```

Time-domain heart rate variability metrics (`RMSSD`, `SDNN`) require at least **60 continuous seconds** per window. To keep rapid key presses from collapsing measurement windows, `src/game/engine_state.py` and `src/game/engine_timer.py` enforce deterministic phase holds (`src/game/constants.py`):

| Phase | Duration | Enforcement Rule |
|---|---|---|
| **Resting Baseline** | `180 s` | Static fixation cross during spontaneous breathing (`10 s` with `--fast-baseline` for testing) |
| **Priming Briefing** | `20 s` | Reading floor enforces `PRIMING + DECISION + FEEDBACK >= 60 s` (`11 s` for `45 s` scenarios, `16 s` for `40 s` MIST; `8 s` base floor) before `SPACE` can advance |
| **Decision Window** | `45 s` (`40 s` for MIST) | Commit-and-hold window: choices are logged immediately on keypress (`1`–`4`), while the screen holds until the timer reaches zero |
| **Post-Decision Wait** | `10 s` / `12 s` / `15 s` | Active in `future_uncertainty` (`12 s` / `10 s`) and Key 2 of `impulsivity_gratification_b` (`15 s`) without revealing outcome feedback |
| **Consequence Display** | `4 s` | Neutral narrative outcome with no point tallies or clinical labels |
| **Intra-Domain Rest** | `15 s` | Buffer between Scenario A and Scenario B in the same domain |
| **Inter-Domain Rest** | `30 s` (`60 s` extended) | Wash-out interval between domains (`--extended-rest` enables `60 s`) |

---

## The 7 Behavioral Domains & 14 Scenarios

All canonical identifiers are imported from `src/domains.py` and defined in `src/game/scenarios.py`. Domain order is randomized per participant using a logged seed (`domain_order.json`).

| Domain ID | Scenarios (A / B) | Mechanics & Paradigms | Primary Physiological Targets |
|---|---|---|---|
| `academic_pressure` | **Exam Countdown Rush** / **Academic Misconduct Hearing** | MIST-adapted mental arithmetic (adaptive `3`–`12 s` item timer starting at `8 s`, `+15%` fake peer bar) + evaluative disciplinary statement MCQ | ↑ `scr_count`, ↑ `scl_mean`, ↓ `rmssd` |
| `peer_influence` | **Group Chat Vote** / **Team Project Review** | Unanimous 4-peer conformity pressure (Asch paradigm) + forced blame attribution | ↑ Acute phasic `scr_max_amp` on dissent |
| `impulsivity_gratification` | **The Reward Chest** / **Submit Now vs. Improve More** | Real-time waiting task (`1.15x` growth rate, random collapse `20`–`40 s`) + `15 s` delayed gratification gamble | Sustained ↑ `scl_mean`, ↓ `rmssd` during wait |
| `risk_reward` | **Tournament Strategy** / **Viral Post Escalation** | Ambiguous-payoff choice + single-balloon BART (`2%` initial burst hazard increasing `3%` per pump up to `15` pumps, `1.5 s` pump cooldown) | ↑ Anticipatory `scr_max_amp`, ↑ `scr_energy` |
| `rule_ambiguity` | **Portal Lockout** / **Borrowed Template** | Personal moral dilemma and academic integrity trade-offs with ambiguous consequences | ↑ Pre-decision `scr_max_amp`, elevated `response_time_ms` |
| `future_uncertainty` | **Track Selection Crossroads** / **A Remark Before Finals** | Incomplete trajectory data (`[DATA UNAVAILABLE]`) and ambiguous evaluator critique, followed by unresolved `12 s` / `10 s` wait holds | ↑↑ Sustained `scl_mean`, ↓↓ `rmssd` |
| `social_evaluation` | **Live Panel Presentation Defense** / **Public Critique** | Neutral evaluator panel + false-dichotomy critique paired with a live IMU **composure meter** | ↑↑ Phasic & tonic EDA, ↓↓ `rmssd` |

---

## Domain 7 Live IMU Composure Display

The two `social_evaluation` scenarios (`has_deception_metric = True`) display an interactive composure indicator updated at `4 Hz` from incoming accelerometer samples:
1. During the initial resting baseline, the engine computes the baseline mean and standard deviation of 1-second acceleration magnitude variance (`<= 1 s` rolling buffer).
2. A sustained window exceeding `baseline_mean + 1.5 * baseline_std` for `3` consecutive checks (`5 s` cooldown) logs a `DECEPTION_TRIGGER` event and steps the on-screen composure bar down.
3. If live telemetry is absent or stale (`> 1500 ms`), the bar switches safely to a standby state without interrupting gameplay.

---

## Sensory Bounds & Interaction Constraints

To preserve clean biosignals and participant comfort (`src/game/constants.py`, `src/game/ui_effects.py`, `src/game/audio.py`):
* **Keyboard-Only Input:** Participants use only their dominant hand on keys `1`–`4`, `SPACE`, `ENTER`, `TAB`, and `ESC`; mouse actions are ignored so the sensor-wearing hand stays resting flat on the desk.
* **Non-Diagnostic Presentation:** Screens never display numerical scores, leaderboards, or academic paradigm names (such as "TSST", "MIST", or "BART").
* **Bounded Audio & Visual Cues:** Screen jitter is capped at `<= 3 px` at `<= 2.0 Hz`, timer bars transition across green, amber, and Rosso Corsa without full-screen flashes, and `tension_drone.wav` plays only during the final third of timed decision phases (`DRONE_TRIGGER_FRACTION = 0.333`) capped at `30%` volume.
