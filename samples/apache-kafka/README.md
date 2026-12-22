# Sample: apache/kafka, 30 merged pull requests (run 2026-12-22)

A real run of this kit on public data: the 30 most recently merged apache/kafka pull requests whose title or branch
names a `KAFKA-nnnn` story in Apache's public Jira. No customer data is anywhere in it.

- **How it was made:** `pr_audit_export.py` (the PRs, their diffs and their public Jira stories), then
  `pr_audit_local.py` with two different models: `claude-sonnet-5-5` drafted each story's criteria and
  `claude-opus-5-5` graded each criterion against the merged diff. Both scripts are the ones in this repository
  (v0.1.1); `run.json` records the SHA-256 of the scripts, the bundle and the results.
- **Result:** 13 of the 30 merged pull requests miss at least one story criterion (see `readout.md`).
- **Spot-check:** one reviewer marked the first 20 of the 159 graded criteria (agree / disagree / unsure, in
  `spot_check.csv`): agreement 20 of 20; false flags on not_met verdicts 0 of 2. Two not_met verdicts the reviewer
  agreed with are on a pull request that had passed a non-author approval and green CI (#24496).

**Read it for what it is:** one reviewer, 20 criteria, only 2 of them not_met. It is not a benchmark and not an
accuracy claim. The criteria are drafted, not approved; the audit is retrospective, not verified (`verified=false`).
Run the kit on a repository you know and score your own spot-check sheet with `--score`.

| File | What it is |
|---|---|
| `readout.md` | The read-out exactly as the kit wrote it, with the spot-check score appended by `--score` |
| `results.json` | Every drafted criterion and verdict with its reason |
| `spot_check.csv` | The 20 marked rows |
| `run.json` | Models, PR numbers, run time and SHA-256 of every input |
