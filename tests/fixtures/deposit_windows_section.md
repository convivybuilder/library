---
id: library/decisions/0001-what-the-archives-keep-embed-and-move-cold
kind: decision
status: current
---
# What the Archives keep, embed and move to cold storage

## Transcript turns

A table that must NOT be read as the deposit windows table, because it
sits before that table's own heading below.

| Index | Rows |
|---|---|
| Before any reduction | 178,097 |

## The Depository's deposit windows

**A cold signal of a kind the Depository may hold moves there once it is
older than its kind's hot window plus 90 days, and never sooner than 180
days after ingest.**

**The table below is the rule applied, kind by kind.**

| Kind | Hot window (days) | Longest lookback (days) | Deposit window (days) |
|---|---|---|---|
| `changelog` | 90 | 7 | 180 |
| `model_resolution` | 30 | 90 | 180 |
| `alert`, `ops-alert`, `deploy_failure`, `capability-restored`, `session-follow-leak-recovered` | 90 | none found | 180 |
| `review_verdict`, `review_comment`, `review-completed` | 180 | 7 | 270 |
| `notification` | 0 | nothing reads it | 180 |
| `cost-report` | 30 | newest only | 180 |
| `security-report`, `warrant-report` | 90 | newest only | 180 |
| `activity-outcomes` | 2 | newest only; thinning needs 9 | 180 |

**These kinds get no window and stay in cold storage**: `pr_state`,
`test-result`, `ci_workflow_run`, `code_coverage` and `deploy_success`.
`deletion-record` never leaves hot storage.

## Files outside the Archives

A table that must NOT be read as the deposit windows table either,
because it sits after that table's own section ends.

| Job | Window |
|---|---|
| run_retention.py | 35 days |
