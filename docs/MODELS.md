# Model per step

Every LLM call names its step (its *purpose*). `config/models.json` maps purpose → model id; `pln_agent/models.py`
reads it. The purpose is also what the gauge's cost tracking stores in `llm_usage.purpose`, so spend per step is
visible before and after any change.

Override order: `PLN_MODEL_<PURPOSE>` (e.g. `PLN_MODEL_COMMUNITY_RISK`) > the tier's existing variable
(`PLN_TEAM_MODEL` for tier `team`, `PLN_EDITOR_MODEL` for tier `editor`) > `models.json`. Calls go through
Bedrock `invoke_model` (`team.bedrock_call`), except `copy_refine` (Anthropic API).

The defaults below are exactly what each step used before this file existed. **Nothing has been switched.** The last
column is a suggestion for the lead, for steps where a cheaper model carries low quality risk.

| Purpose | What it does | Current model | Suggested cheaper model | Risk |
|---|---|---|---|---|
| `community_risk` | Classify a drafted reply low/medium/high | Sonnet 4.6 | Haiku 5.5 | Low: short classification, local regex guard still runs, high risk escalates |
| `trend_scout` | Rewrite trend formats into card copy | Sonnet 4.6 | Haiku 5.5 | Low: cards are suggestions a person applies |
| `trend_brief` | One line per competitor breakout | Sonnet 4.6 | Haiku 5.5 | Low: weekly brief, rule-based without it |
| `team_chat` | Chat with one agent on the Team page | Sonnet 4.6 | Sonnet 5.5 | Low |
| `team_challenge` | Team perspectives + CGO synthesis | Sonnet 4.6 | Sonnet 5.5 | Low-medium: synthesis quality |
| `community_draft` | Draft a fan reply in brand voice | Sonnet 4.6 | Sonnet 5.5 | Low-medium: every reply is reviewed |
| `overlay_copy` | On-screen hook text | Sonnet 4.6 | Sonnet 5.5 | Medium: public copy |
| `writers_room` | Hook/caption rewrites and scoring | Sonnet 4.6 | Sonnet 5.5 | Medium: public copy |
| `art_director` | Frame look, graphics on cuts, hook-vs-picture check | Sonnet 4.6 | Sonnet 5.5 | Medium: vision yes/no checks |
| `moment_verify` | Is this payoff moment readable (frames) | Opus 4.6 | Sonnet 5.5 | Medium: vision gate on clips |
| `moment_survey` | Clipper/scout contact-sheet survey | Opus 4.6 | Sonnet 5.5 | Medium: decides what is auto-cut |
| `editor` | Judges the rendered Reel | Opus 4.6 | keep (or Opus 5.5) | High: quality gate |
| `critic` | Last look before Approvals | Opus 4.6 | keep (or Opus 5.5) | High: quality gate |
| `carousel_plan` | Pick frames, write slides | Opus 4.6 | keep | High |
| `carousel_review` | Judge finished slides | Opus 4.6 | keep | High |
| `copy_refine` | Anthropic-API copy refinement (provider `anthropic` only) | Opus 5.5 | keep | — |

List prices per 1M tokens (Anthropic API; Bedrock bills separately and can differ): Opus 4.6 $5/$25, Opus 5.5 $4/$20,
Sonnet 4.6 $3/$15, Sonnet 5.5 $2/$10, Haiku 5.5 $0.10/$0.50.

Before switching a step:
1. Confirm the model is enabled in the account's Bedrock region and its exact inference-profile id (`us.`/`global.`
   prefix) works with `invoke_model`.
2. Add its price to `config/costs.json`; an unknown id is priced at the `default` row.
3. Newer models think by default (adaptive); `bedrock_call` sends no `thinking`/`effort`, so check output length and
   latency on a sample, and compare `llm_usage` per purpose for a week before and after.
