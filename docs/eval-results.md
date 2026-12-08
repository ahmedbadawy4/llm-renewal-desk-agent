Provider `mock` (no model call: the brief is built from the extracted facts)

| Measure | dev | heldout | All |
| --- | --- | --- | --- |
| Cases | 33 | 12 | 45 |
| Fields scored | 363 | 132 | 495 |
| Field accuracy | 100.0% | 78.8% | 94.3% |
| Wrong value | 0.0% | 0.0% | 0.0% |
| Left empty although the contract states it | 0.0% | 21.2% | 5.7% |
| Fields with a citation quoting the right text | 100.0% | 80.3% | 94.8% |
| Cases with every field correct | 33 of 33 | 2 of 12 | 35 of 45 |

| Field | dev correct | heldout correct |
| --- | --- | --- |
| `pricing.annual_spend_usd` | 33 of 33 | 11 of 12 |
| `pricing.uplift_clause_pct` | 33 of 33 | 9 of 12 |
| `renewal_terms.auto_renew` | 33 of 33 | 7 of 12 |
| `renewal_terms.notice_window_days` | 33 of 33 | 8 of 12 |
| `renewal_terms.term_end` | 33 of 33 | 8 of 12 |
| `renewal_terms.term_start` | 33 of 33 | 8 of 12 |
| `risk_flags.dpa_status` | 33 of 33 | 9 of 12 |
| `risk_flags.liability_cap_multiple` | 33 of 33 | 9 of 12 |
| `usage.active_seats` | 33 of 33 | 12 of 12 |
| `usage.allocated_seats` | 33 of 33 | 11 of 12 |
| `usage.delta_percent` | 33 of 33 | 12 of 12 |

| Case type | Correct fields |
| --- | --- |
| baseline | 11 of 11 (100.0%) |
| control | 22 of 22 (100.0%) |
| dates | 56 of 66 (84.9%) |
| distractor | 44 of 44 (100.0%) |
| hard | 15 of 22 (68.2%) |
| heldout | 104 of 132 (78.8%) |
| layout | 42 of 44 (95.5%) |
| negation | 22 of 22 (100.0%) |
| pricing | 92 of 99 (92.9%) |
| renewal | 106 of 110 (96.4%) |
| risk | 105 of 110 (95.5%) |
| usage | 64 of 66 (97.0%) |
