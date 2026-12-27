# Review rounds

Each round reads spendwhy the way a FinOps platform team would (FOCUS conformance, multi-cloud customer data,
agents acting on cost data) and fixes what it finds. The rule: stop after two rounds in a row find nothing that
matters. Earlier self-review passes (before this log) are summarized in the git history of v0.1.0.

## Round 1: names and labels
- The approval demo used a real person's first name as the approver. Changed to a neutral `alex` in the README,
  `docs/demo.sh`, the GIF and the tests.
- `spendwhy weeks` printed the internal column name (`billed_cost`) while `why` printed the FOCUS name
  (`BilledCost`). Both now say the FOCUS name.

## Round 2: FOCUS conformance and currency
- Loading the official 100k sample showed 2 rows with ChargeCategory `usage` in lower case. They were silently
  falling into "other fees". The costs view now reads ChargeCategory case-insensitively, and `load` reports it.
- 36 rows have a ServiceCategory outside the FOCUS list (`''`, `Others`, `GCP`). Reported on load, kept as written.
- Nothing stopped a file billed in USD and EUR from being added together. `why` now refuses when more than one
  BillingCurrency is in scope and asks for `--currency`; amounts print with the currency code when it isn't USD.
  Same parameter on the MCP tools. BillingCurrency stays optional so hand-made files still load.
- Tests: two currencies never added, `--currency EUR` reproduces the known answer, lower-case `usage` counted as usage.

## Round 3: commitment purchases
- The headline lumped Purchase, Adjustment and Tax into "other fees". An upfront commitment purchase is the classic
  false spike in a BilledCost week-over-week view, so each FOCUS ChargeCategory is now named in the headline
  (`purchases -$1.16, adjustments +$0.13` on the sample), and a purchase that is over 20% of the change gets a
  "careful" line pointing to `--metric effective`. Test added.

## Round 4: narration and agent docs after the currency change
- Narration only checked figures written with `$`, so a model writing `EUR 41.50` would have escaped the check.
  It now checks amounts with $, €, £ or a currency code, before or after the number, and the model is told the
  currency. It also sees the ChargeCategory split. Test added.
- MCP tool docs and server instructions updated (net = usage + credits + purchases + adjustments + tax; ask the
  person which currency, never add currencies).
- Re-measured speed after the changes: 1M rows (the 100k sample x10, Parquet) about 0.7 s, 0.9 s with proposals.
  README updated from the old 1.4 s figure.

## Round 5: install and hygiene
- Built a wheel, installed it in a clean venv, ran load (bundled 10k), weeks, why, sql, rerun. Bundled data and
  NOTICE ship in the wheel. Scanned for secrets and private names. Re-ran the README transcripts: output matches
  word for word. Nothing meaningful to change.

## Round 6: cold read of README and GIF
- Read top to bottom as someone deciding in 60 seconds whether this is worth a look. Viewed GIF frames: text is
  legible, the load step shows the FOCUS checks, approve/apply/undo frames read clearly. Nothing meaningful to change.

Stopped: rounds 5 and 6 found nothing that matters. 36 tests pass.
