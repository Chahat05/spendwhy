# spendwhy

**Why did compute spend jump last week?** spendwhy reads FOCUS billing data into DuckDB and answers with a ranked
breakdown where every number carries the exact SQL that produced it, every breakdown is checked to add back to the
total, and any change it suggests needs a person's approval, writes a receipt and can be undone.

Deterministic. Runs on a laptop. No API keys. CLI plus an MCP server for agents.

![demo](docs/demo.gif)

Real output on the FinOps Foundation's public FOCUS 1.0 sample (100k rows of anonymized AWS, Azure, GCP and OCI
billing). Nothing below is edited:

```text
$ spendwhy load --sample 100k
loaded 100,000 FOCUS rows (2024-03-21 to 2024-09-30) from the FinOps Foundation FOCUS 1.0 sample (sha256 checked)
into .spendwhy/spendwhy.duckdb
FOCUS checks:
  ChargeCategory 'usage' on 2 rows is not a FOCUS value; read as Usage
  ServiceCategory not in the FOCUS list on 36 rows ('(empty)' 27, 'Others' 7, 'GCP' 2); kept as written
  BillingCurrency is empty on 4 rows; they stay in, untouched

$ spendwhy why
spendwhy: why did Compute spend change? week of 2024-09-23 vs 2024-09-16
  metric = BilledCost, because EffectiveCost is a whole number on 92.8% of usage rows here [q1]
  week = 2024-09-23 to 2024-09-29, the last complete week in the data; skipped partial week 2024-09-30 [q2, q3]

  $107.81 -> $387.60   +$279.79 (+260%)   [q4]
  = usage +$298.21, credits -$17.40, purchases -$1.16, adjustments +$0.13   [q6]

Where the usage growth is (+$298.21 of usage; each level inside the one above)
  account = Atlas Orion                          +$284.50  95% of usage growth  [q13]
    tag application = BrightPathMatrix           +$290.41  97% of usage growth (rest of the level above -$5.91)  [q14]
      on-demand Linux g5.4xlarge                  +$77.65  56 -> 103 hours @ $1.624 both weeks
      on-demand Linux c5.12xlarge                 +$69.83  46 -> 81 hours @ $2.04 both weeks
      on-demand Linux c5.2xlarge                  +$39.99  126 -> 244 hours @ $0.34 both weeks
      top SKUs [q15], hours and unit prices [q17]

Volume or price?  usage-driven: more units at the same unit prices   [q16]
  volume +$301.07, rate +$2.61, new SKUs +$18.02, stopped SKUs -$23.49

Ranked drivers by dimension (net change; every row of the bill is in exactly one bucket)
  service           EC2 +$301.99, Azure VMs -$13.70, 12 more -$8.50  [q7]
  account           Atlas Orion +$273.97, Orion Zenith +$24.86, 70 more -$19.04  [q8]
  region            us-east-1 +$277.45, westus2 -$6.83, 28 more +$9.16  [q9]
  tag application   BrightPathMatrix +$290.41, (not set) -$39.88, 2431 more +$29.26  [q10]
  tag business_unit PeoriaData +$290.41, (not set) -$39.88, 1205 more +$29.26  [q11]
  SKU               on-demand Linux c5.12xlarge +$262.25, on-demand Linux m4.10xlarge -$52.03, 465 more +$69.56  [q12]
  careful: SKU on-demand Linux c5.12xlarge is +$262.25 net but only +$69.83 usage;
  +$192.42 is a credit booked on it last week and not this week (2 more SKUs like this) [q12]

Checks: 8/8 breakdowns add back to the total exactly

Proposed, not applied (a person approves with `spendwhy approve ID --by NAME`):
  A1  Fill missing application + business_unit tags on 69 resources ($21.25 usage) from evidence; 2102 lines need a person
  A2  Ticket to owner: Compute usage +$298.21 w/w, 95% in Atlas Orion / BrightPathMatrix

23 queries. See any one: spendwhy sql q14   re-run it: spendwhy rerun q14
```

Every `[qN]` is one SQL statement, saved word for word. `spendwhy sql q14` prints it, `spendwhy rerun q14` runs it
again and confirms the result matches.

Changes go through a person, leave a receipt, and come back off cleanly:

```text
$ spendwhy apply A1
refused: A1 is proposed. A person has to run `spendwhy approve A1 --by NAME` first.

$ spendwhy approve A1 --by alex --yes
A1 approved by alex (bound to payload sha256 bf9ab4395f0508b7)

$ spendwhy apply A1
A1 applied. receipt R001 (sha256 034d510d411f75e6)
  tag 'application' coverage 95.8% -> 98.6%, untagged spend $50.72 -> $17.60
  tag 'business_unit' coverage 95.8% -> 98.6%, untagged spend $50.72 -> $17.60
  wrote 138 tag overrides in the allocation layer (cloud untouched), 0 skipped
  .spendwhy/receipts/R001.md
  undo: spendwhy undo A1 --by NAME

$ spendwhy undo A1 --by alex
A1 undone. receipt R002 (sha256 b3a02589995bca2b)
  tag 'application' coverage 98.6% -> 95.8%, untagged spend $17.60 -> $50.72
  tag 'business_unit' coverage 98.6% -> 95.8%, untagged spend $17.60 -> $50.72
  removed 138 tag overrides written by A1
  restored exactly: yes
  .spendwhy/receipts/R002.md
```

## What it gets right that a "top movers" list does not

- **The parts add up.** Each breakdown puts every billing row in exactly one bucket (top items plus a rolled-up rest),
  and spendwhy checks that the parts sum to the total change. Here: 8 of 8 checks pass. A driver list that only shows
  the top 10 can't tell you how much it left out.
- **Net is split by FOCUS ChargeCategory:** usage, credits, purchases, adjustments, tax. A commitment purchase that
  lands in one week gets its own "careful" line instead of reading as a usage spike. In this sample the c5.12xlarge
  SKU looks like it jumped $262, but only $70 of that is usage. The other $192 is a promotional credit that sat on
  that SKU last week and not this week. spendwhy says so instead of sending someone to chase a usage spike that isn't
  there.
- **Volume or price.** Usage change is split per SKU into volume (more units at last week's unit price), rate (unit
  price moved), new SKUs and stopped SKUs. Those four add up to the usage change exactly. Here it's +$301 volume and
  +$2.61 rate: more instance-hours, same prices.
- **It drills, inside the parent.** Account, then the tag that covers the most spend, then SKUs with hours and unit
  prices: Atlas Orion, application BrightPathMatrix, g5.4xlarge went from 56 to 103 on-demand hours at $1.624.
- **It checks the data before trusting it.** On load it checks the FOCUS allowed values the answer depends on. The
  official sample has 2 rows with ChargeCategory `usage` in lower case (read as Usage, and said so), 36 rows whose
  ServiceCategory isn't in the FOCUS list, and 4 rows with no BillingCurrency. With more than one billing currency in
  scope, `why` stops and asks for `--currency` rather than adding EUR to USD. FinOps practice is to rank on
  EffectiveCost. In this sample EffectiveCost is a whole number on 92.8% of usage rows (BilledCost: 0.1%), so it's
  been rounded by the anonymization and would misrank small drivers. `--metric auto` notices and says which column it
  used and why.
- **"Last week" means a complete week.** The file ends on a Monday, so that one-day week is skipped and named.
- **Actions are safe by construction.** See below.

## Actions: proposed, approved by a person, applied with a receipt, undoable

`spendwhy why` proposes two kinds of action. Nothing changes until a person approves.

- **tag_fix** fills missing cost-allocation tags, only from evidence: the same key under another spelling on the same
  line (`env`/`Environment`, `app`, ...), or a value that covers at least 90% of the tagged usage in the same account
  (with at least 5 tagged lines). Lines with no such evidence are counted and left for a person, never guessed. The fix
  lands in spendwhy's own allocation layer (a `tag_overrides` table merged into the `costs` view). It never touches a
  cloud account. The receipt also carries the equivalent `aws resourcegroupstaggingapi tag-resources` commands, as
  text, and `spendwhy show A1 --finout` prints the same fix as a staged Finout Virtual Tags API V2 body
  (`setAsLive=false`, keys to confirm marked `CONFIRM`), not sent.
- **ticket** writes a Markdown ticket for the owner of the biggest driver, with each number and its SQL.

The rules:

1. Only a person approves: `spendwhy approve A1 --by NAME`, which asks you to type the id (or `--yes`). It refuses to
   run without a terminal unless `--yes` is given. The MCP server has **no approve tool and no undo tool**, so an agent
   can propose and can apply what a person approved, but can never sign off on its own change.
2. The approval is bound to the sha256 of the action's payload. If the payload changes after approval, apply refuses.
3. Apply runs in a transaction and writes a receipt (JSON and Markdown): who approved, what changed row by row, the SQL
   that measures the effect, the measurement before and after, and the undo command. Receipts are hash-chained
   (each one records the previous receipt's sha256).
4. Undo reverses exactly what the receipt says changed, re-measures, and rolls back if the measurement isn't back to
   its "before" value. In the demo: "restored exactly: yes".

## Quickstart

```bash
git clone https://github.com/Chahat05/spendwhy && cd spendwhy
pip install -e ".[mcp]"

spendwhy load --sample 100k   # FinOps Foundation FOCUS sample, downloaded once, sha256-checked
# or: spendwhy load            # bundled 10k-row sample, offline
# or: spendwhy load my_focus_export.parquet   (any FOCUS 1.x CSV, CSV.GZ or Parquet)

spendwhy weeks                # weekly spend, partial weeks marked
spendwhy why                  # last complete week vs the week before
spendwhy why --week 2024-09-09 --category all --tags team,env --json
spendwhy why --currency EUR   # only needed when the file bills in more than one currency
spendwhy sql q14 ; spendwhy rerun q14
spendwhy actions ; spendwhy show A1 ; spendwhy approve A1 --by you ; spendwhy apply A1 ; spendwhy undo A1 --by you
```

## MCP server

```json
{
  "mcpServers": {
    "spendwhy": { "command": "spendwhy-mcp", "args": ["--home", "/path/to/.spendwhy"] }
  }
}
```

Tools: `weekly_spend`, `why_spend_changed` (every number has a query id; the SQL comes back in `queries`), `run_sql`
(one read-only SELECT, parsed and checked before it reaches a read-only DuckDB connection; writes, file readers and
unknown tables are refused), `propose_actions`, `list_actions`, `apply_action` (refused unless a person approved it).
With no data loaded it starts on the bundled 10k sample.

## How the numbers are defined

- **Scope:** FOCUS `ServiceCategory` (default `Compute`), the chosen week and the week before. Weeks start Monday.
- **Complete week:** the file starts on or before its Monday and has data on or after its Sunday.
- **Metric:** `effective` (EffectiveCost), `billed` (BilledCost) or `auto` (EffectiveCost unless it looks rounded:
  over 50% whole numbers while BilledCost is under 10%).
- **Usage / credits / purchases / adjustments / tax:** FOCUS `ChargeCategory`, case-insensitive. Any other value is
  shown as "other" and named in the load checks.
- **Currency:** FOCUS `BillingCurrency`. One currency per answer; no conversion.
- **Volume vs rate, per SKU (usage rows):** with quantity q and cost c in the two weeks, volume = (q1 - q0) x c0/q0 and
  rate = c1 - q1 x c0/q0 for SKUs present both weeks; new SKUs = c1; stopped SKUs = -c0; SKUs without a quantity are
  reported separately. The parts sum to the usage change.
- **Drill:** usage rows only (credits are booked on accounts and SKUs too and would blur what grew): biggest account,
  then the biggest value of the tag key covering most spend inside it, then the top SKUs inside that.
- **Percentages** are one query result divided by another; both query ids are on the line.

## Tests

```bash
pip install -e ".[dev]" && pytest
```

36 tests, including a hand-built FOCUS file with a known answer (volume +30, rate +1, new +8, stopped -3, credit +4),
two currencies never being added together, a lower-case `usage` row still counted as usage, a commitment purchase
named in the headline, narration amounts checked in any currency,
every saved query re-run against the sample, the headline re-derived from the raw CSV with Python's `csv` module (no
DuckDB), approval bound to the payload hash, apply then undo restoring exactly, the MCP server having no approve or
undo tool, `run_sql` refusing writes and file readers, and the stdio server answering end to end. On a 1M-row Parquet file
(the 100k sample repeated 10 times) `spendwhy why` took about 0.7 s in my test environment, about 0.9 s with
proposals.

## Optional LLM narration

`spendwhy why --narrate` adds a short paragraph if `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` is set. The model only sees
the finished numbers, never the data, and every money figure it writes (with $, a currency code or sign) is checked
against them; any that isn't there is flagged. Without a key it says it skipped, and the answer above is already complete.

## Limits

- It compares a week with the week before. No seasonality baseline or anomaly detection; it explains a change, it
  doesn't decide whether the change is unusual.
- The sample's resource ids are anonymized per row, so resource-level "new vs existing" analysis isn't meaningful on
  it and isn't shown. Dollar amounts in the sample are small for the same reason.
- No currency conversion. A file billed in several currencies is answered one currency at a time.
- Tag inference only uses same-line spelling variants and account majorities. Anything subtler is left for a person.
- Approval is a CLI prompt. In a team it would sit behind Slack or a ticket workflow; the payload-hash binding is the
  part that matters and stays the same.
- The Finout Virtual Tag body is a draft from Finout's public API docs. Account key types must be confirmed with that
  API's `/keys` endpoint before use.

## Data

Sample data: [FOCUS Sample Data](https://github.com/FinOps-Open-Cost-and-Usage-Spec/FOCUS-Sample-Data) by the FinOps
Foundation, CC BY 4.0. The 10k-row file is bundled (see `src/spendwhy/data/NOTICE.md`); the 100k-row file is downloaded
and hash-checked. This project is independent and not affiliated with the FinOps Foundation or any vendor.

`docs/demo.gif` is rendered from the real output of `docs/demo.sh` by `docs/make_gif.py`.

## Related

Built on ideas from [datacanary](https://github.com/Chahat05/datacanary) (receipts and undo for what agents change in
data) and [warehouse-lens-mcp](https://github.com/Chahat05/warehouse-lens-mcp) (read-only, guard-railed SQL over MCP;
the SQL guard here is copied from it).

## License

MIT
