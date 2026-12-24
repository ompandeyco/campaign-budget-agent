# Token Usage and Cost Analysis

Aggregated from `code/evaluation/llm_usage.jsonl` across **500** scored requests (including diagnostic/cached runs recorded in the log).

## Overall Totals
- **Total Model Calls Logged:** 1774 (Cache hits: 340, Cache hit rate: 19.2%)
- **Total Input Tokens:** 1,710,524
- **Total Output Tokens:** 188,575
- **Total Tokens:** 1,899,099
- **Average Tokens per Scored Request (500):** 3,798.2
- **Estimated Total Cost (USD):** $0.246480
- **Estimated Cost per Scored Request (USD):** $0.000493

## Breakdown by Provider & Model
| Provider | Model | Calls | Cache Hits | Input Tokens | Output Tokens | Est. Cost (USD) |
| --- | --- | --- | --- | --- | --- | --- |
| gemini | `gemini-3-flash-preview` | 1 | 0 | 3 | 1 | $0.000000 |
| gemini | `gemini-3.1-flash-lite-preview` | 1 | 0 | 3 | 1 | $0.000000 |
| gemini | `gemini-3.5-flash-lite` | 1771 | 340 | 1,710,515 | 188,572 | $0.246480 |
| gemini | `gemini-flash-latest` | 1 | 0 | 3 | 1 | $0.000000 |

## Breakdown by Pipeline Stage
| Stage | Calls | Cache Hits | Input Tokens | Output Tokens | Est. Cost (USD) |
| --- | --- | --- | --- | --- | --- |
| `connectivity_check` | 4 | 0 | 24 | 4 | $0.000004 |
| `creative_inspection` | 167 | 0 | 462,824 | 20,965 | $0.054668 |
| `extract_constraints` | 772 | 304 | 386,845 | 49,550 | $0.058504 |
| `rationale` | 634 | 1 | 496,225 | 75,009 | $0.079626 |
| `recommend_and_propose` | 192 | 35 | 363,504 | 43,033 | $0.053564 |
| `test` | 4 | 0 | 12 | 4 | $0.000000 |
| `vision_connectivity_check` | 1 | 0 | 1,090 | 10 | $0.000113 |
