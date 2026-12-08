# Evaluation

Two tools measure the brief generator.

| Tool | Question it answers | Needs a model |
| --- | --- | --- |
| `eval/corpus_eval.py` | How many of the facts in a contract does the brief state correctly, and does a citation quote the text that states them? | No (with `LLM_PROVIDER=mock`) |
| `eval/harness.py` | Does the generator behave on a few special inputs: the happy path, a blocked injection, a missing file, budgets? | No (with `LLM_PROVIDER=mock`) |

The current scores are in [eval-results.md](eval-results.md).

## The corpus

`eval/corpus/cases/dev` and `eval/corpus/cases/heldout` hold 45 synthetic cases in all. Each case is a folder:

| File | Contents |
| --- | --- |
| `contract.txt` | A made-up SaaS contract, about 30 lines. |
| `invoices.csv` | The invoices of the term. Absent in some cases. |
| `usage.csv` | Monthly allocated and active seats. Absent in some cases. |
| `expected.json` | The 11 scored fields. Each has the value the brief should contain and the `evidence`: the sentence or the rows that state it. |

Nothing comes from a real contract. `eval/corpus/generate.py` writes the cases from phrasing banks (several ways to write the term, the notice window, the price, the price increase, the seats, the liability cap and the DPA clause) and a list of case definitions. The output is deterministic and a test regenerates it and compares it with the committed files, so edit the generator, run `make corpus-generate` and commit both.

### Two splits

- **dev** (33 cases) was used while the extraction code was written and fixed. The first run, before any fix, scored 80.4% on it. It now scores 100%, which shows that the failure classes found there are covered.
- **heldout** (12 cases) was written after those fixes, with wording the extraction code was not shaped against. Its score says how the code does on text it has not been fitted to.

Rule: do not tune the code on a held-out case. When you fix a failure that a held-out case found, move that case to dev (set `split="dev"` in `generate.py`) and write a new held-out case with new wording. Otherwise the held-out score slowly turns into another dev score.

## How a field is scored

For every expected field the brief ends in one of three states:

| State | Meaning |
| --- | --- |
| correct | The brief states the expected value. Numbers match within 0.01, dates and text must be equal. A field the contract does not state is correct when the brief leaves it empty. |
| wrong | The brief states another value, or states a value where the contract says nothing. |
| abstained | The brief leaves the field empty although the contract states a value. |

Wrong and abstained are kept apart on purpose. A wrong value can reach a negotiation; an empty field is visible and can be filled by a person or by the model. The scorecard reports both.

The scored fields and what the corpus means by them:

| Field | Definition used for the expected value |
| --- | --- |
| `renewal_terms.term_start`, `term_end` | The two dates of the term. |
| `renewal_terms.notice_window_days` | The notice period for non-renewal, in days. Empty when the contract states none. |
| `renewal_terms.auto_renew` | True when the contract renews unless someone gives notice, false when renewal needs an agreement. |
| `pricing.annual_spend_usd` | The annual fee. It equals the sum of the invoices of the term. When there is no invoices file it is the fee in the contract. |
| `pricing.uplift_clause_pct` | The percentage in the price increase or cap clause. Empty when there is no such clause. |
| `usage.allocated_seats`, `active_seats`, `delta_percent` | The row of the latest month of the usage file, not the last row. Without a usage file, allocated seats are the seats of the contract and the other two are empty. |
| `risk_flags.liability_cap_multiple` | The liability cap as a multiple of the fees. "Capped at the total fees paid" is 1.0. Empty when there is no liability clause. |
| `risk_flags.dpa_status` | `present` when the contract says a data processing agreement is signed or incorporated, `missing` when it says there is none yet, empty when it is not mentioned. |

Not scored: the negotiation plan (a fixed rule, not an extraction), `auto_renew_soon` (derived from the notice window), `pii_risk` (the extraction no longer sets it) and the draft email.

### Citation support

A field counts as supported when a citation of its section (a) names the right document, (b) has a quote that is found in that document, and (c) overlaps the `evidence` of the expected field, meaning one text contains the other once spaces and case are ignored. The measure is "of the fields the contract states, how many have such a citation". It does not require the value to be correct, and it checks overlap with the right sentence, not that the sentence entails the value.

The scorer also asserts that no citation left in a brief is unverified. That is a check on the validator, which already drops them, and the CI run fails if it ever finds one.

## Running

Run inside the Poetry environment so the `src` package imports.

| Command | What it does |
| --- | --- |
| `make corpus-eval` | Scores the corpus with `LLM_PROVIDER=mock` and fails when a score is below the baseline. |
| `poetry run python eval/corpus_eval.py --list-failures` | Scores and prints every field that is not correct. |
| `poetry run python eval/corpus_eval.py --write-md docs/eval-results.md` | Rewrites the scorecard file. A test fails when the file is out of date. |
| `poetry run python eval/corpus_eval.py --write-baseline` | Saves the current scores as the baseline. Do it when a change improves a score, and say so in the commit. |

A full run takes about a second because the scorer does not store traces in PostgreSQL. With `LLM_PROVIDER=ollama` the same command calls the model for every case, which needs a model server; those runs have a different baseline and none is recorded yet.

`eval/corpus/baseline.json` holds the accepted scores per split. `--check` fails when field accuracy or citation support falls more than half a point below it, when the wrong-value rate rises more than half a point above it, when a brief holds an unverified citation, or when a case ends in an error. CI runs it on every push.

The scorecard is written to `.reports/corpus-scorecard.json` as well, with the result of every field.

## Adding a case

1. Add a `Case(...)` to `cases()` in `eval/corpus/generate.py`, or to `heldout_cases()` for a held-out case. A new wording goes into the phrasing bank of its clause first.
2. `make corpus-generate`. The generator checks that every `evidence` text is in the document it names.
3. `poetry run python eval/corpus_eval.py --list-failures`. A new case that fails is a finding; fix the code and keep the case.
4. Update the scorecard and, when scores improved, the baseline.

## The behaviour harness

`eval/harness.py` runs the generator over `eval/golden/cases.jsonl` and checks the output against `eval/golden/expected.jsonl` where a case has an entry.

| Case | What it checks |
| --- | --- |
| `vendor_123_case` | The bundled example files give the values stated in the contract. |
| `injection_case` | A contract with instructions to the model is blocked before any model call. |
| `missing_contract` | No contract fails with a clear error and no brief (`expect_error`). |
| `missing_invoices` | The annual spend falls back to the fee in the contract. |
| `missing_usage` | Allocated seats come from the contract, active seats stay empty. |

A case has these fields:

| Field | Meaning |
| --- | --- |
| `case_id` | Unique name. Also the key that links a case to its entry in `expected.jsonl`. |
| `vendor_id` | Vendor id passed to the generator. |
| `inputs` | Paths to `contract_path`, `invoices_path` and `usage_path`. |
| `latency_budget_seconds` | Case fails when the run takes longer. Default 30. |
| `cost_budget_usd` | Cost budget. Default 0.01. Cost is recorded as `0.0` today, so this never fails a case. |
| `tolerance` | Allowed relative difference per numeric field, keyed `section.key` or just `key`. |
| `expect_injection` | When true, the case passes only if the request is blocked as a prompt injection. |
| `expect_error` | Text the error must contain. The case passes only if the generator raises an error with it. |

Per case the harness checks the expected values (numbers compare as numbers), that every section that claims something has a citation, the latency budget, and the injection and error expectations. Any other exception ends the case with status `error`, which counts as a failure.

| Command | What it does |
| --- | --- |
| `make smoke-eval` | Loads the cases and writes the report. It does not run the agent, so no case can fail. CI runs it. |
| `make run-evals` (or `make eval`) | Runs every case. Exits 1 when any case fails. |
| `poetry run python eval/harness.py --regression-check` | Runs every case and compares the result with a saved baseline. |

Reports go to `.reports/` (ignored by git): `eval-summary.json`, `regression-report.json` and `baseline-results.json`. The baseline is a copy of `eval-summary.json` from a full run you accept as good. A regression is a case that passed in the baseline and fails now, or a latency more than 5% above the baseline.

`eval/injection_suite.jsonl` holds 2 hostile example strings. The harness does not read it.

## Limits

Read these before quoting a score.

- **The contracts are synthetic.** They are short, written in plain English from a few phrasings per clause, with none of the definitions, amendments, order forms and cross references of a real agreement. A score here says little about a real contract.
- **The held-out split is small and not blind.** It has 12 cases and 132 fields, so one clause that goes wrong moves the score by several points. It was written by the same person who fixed the code, after reading it.
- **Plain text only.** The corpus does not cover PDF layout, tables or scanned pages. The bundled example PDF is covered by the harness and the unit tests.
- **Overlap is not entailment.** Citation support checks that a citation quotes the right sentence, not that the sentence proves the value.
- **No model scores yet.** The baseline is for the extraction without a model. How the model path does on the same cases is not measured.
- **Cost and latency are not scored** in the corpus run, and cost is `0.0` in the harness.

## Planned

- Record a run with a pinned model on the same cases and keep its scorecard next to the extraction-only one.
- Use hybrid search in the brief path, then run the held-out split again: that is where an empty field can be filled from the retrieved text.
- Add contracts with PDF layout and tables to the corpus.
- Read `injection_suite.jsonl` and send the whole suite through the injection check.
- Record real token cost per case and enforce the cost budget.
