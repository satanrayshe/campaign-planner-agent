# Token usage and cost report

Run covered: the full scored run that produced `output.csv` (500 requests, 0 of them answered by the rule fallback without a model plan), plus the evaluator's LLM judge calls on that run.

Counts come from the `usageMetadata` object the Gemini API returns with every response; it is stored with the response and copied into each case trace. A response replayed from the on-disk cache during a resumed chunk is counted once, at the tokens of the original call. Each creative (image, carousel or video) was analysed once and reused by every case that cites it, so its tokens are counted once.

Provider: Google Gemini API (AI Studio endpoint `generativelanguage.googleapis.com`).

| Step | Model | Calls | Input tokens | Output tokens | Thinking tokens | Total tokens | Est. cost (USD) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| agent: creative analysis (image/video) | gemini-3-flash-preview | 10 | 25,311 | 6,817 | 0 | 32,128 | 0.0331 |
| agent: creative analysis (image/video) | gemini-3.1-flash-lite | 31 | 55,557 | 17,840 | 0 | 73,397 | 0.0406 |
| agent: creative analysis (image/video) | gemini-3.5-flash | 13 | 18,442 | 7,640 | 0 | 26,082 | 0.0321 |
| agent: creative analysis (image/video) | gemini-3.5-flash-lite | 22 | 37,211 | 15,439 | 0 | 52,650 | 0.0498 |
| agent: planning loop turns | gemini-3.1-flash-lite | 784 | 6,165,060 | 267,210 | 0 | 6,432,270 | 1.9421 |
| agent: planning loop turns | gemini-3.5-flash-lite | 551 | 4,749,309 | 224,575 | 457,605 | 5,431,489 | 3.1302 |
| agent: planning loop turns | gemini-flash-lite-latest | 94 | 799,681 | 39,929 | 80,856 | 920,466 | 0.7622 |
| agent: planning loop turns | gemma-4-31b-it | 47 | 381,713 | 17,654 | 39,737 | 439,104 | 0.0000 |
| evaluator: LLM judge | gemini-3.5-flash-lite | 30 | 336,929 | 7,814 | 0 | 344,743 | 0.1206 |
| **All steps** | | **1582** | **12,569,213** | **604,918** | **578,198** | **13,752,329** | **6.1108** |

## Per-model totals

| Model | Calls | Input tokens | Output tokens | Thinking tokens | Total tokens | Est. cost (USD) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| gemini-3-flash-preview | 10 | 25,311 | 6,817 | 0 | 32,128 | 0.0331 |
| gemini-3.1-flash-lite | 815 | 6,220,617 | 285,050 | 0 | 6,505,667 | 1.9827 |
| gemini-3.5-flash | 13 | 18,442 | 7,640 | 0 | 26,082 | 0.0321 |
| gemini-3.5-flash-lite | 603 | 5,123,449 | 247,828 | 457,605 | 5,828,882 | 3.3006 |
| gemini-flash-lite-latest | 94 | 799,681 | 39,929 | 80,856 | 920,466 | 0.7622 |
| gemma-4-31b-it | 47 | 381,713 | 17,654 | 39,737 | 439,104 | 0.0000 |

## Totals and averages per request

Requests in the run: 500.

| Scope | Calls | Input tokens | Output + thinking tokens | Total tokens | Avg calls / request | Avg input tokens / request | Avg output + thinking tokens / request | Avg total tokens / request | Est. total cost (USD) | Est. cost / request (USD) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Agent (creative analysis + planning loop) | 1552 | 12,232,284 | 1,175,302 | 13,407,586 | 3.10 | 24,465 | 2,351 | 26,815 | 5.9902 | 0.01198 |
| Agent + evaluator judge | 1582 | 12,569,213 | 1,183,116 | 13,752,329 | 3.16 | 25,138 | 2,366 | 27,505 | 6.1108 | 0.01222 |

## Prices used for the estimate

Paid-tier Standard list prices in USD per 1M tokens, read from the Gemini API pricing page (https://aistudio.google.com/docs/pricing) on 12 Dec 2026. Output price includes thinking tokens. gemini-3.5-flash is not listed on that page, so it is estimated at the gemini-3-flash-preview rate. Gemma 4 is listed as free of charge with no paid tier, so it is costed at 0. The run itself used the free tier.

| Model | Input USD per 1M tokens | Output USD per 1M tokens (thinking tokens billed as output) |
| --- | ---: | ---: |
| gemini-3-flash-preview | 0.5 | 3.0 |
| gemini-3.1-flash-lite | 0.25 | 1.5 |
| gemini-3.5-flash | 0.5 | 3.0 |
| gemini-3.5-flash-lite | 0.3 | 2.5 |
| gemini-flash-lite-latest | 0.5 | 3.0 |
| gemma-4-31b-it | 0.0 | 0.0 |

The run used the free tier, so the amount actually billed was $0. The estimate applies the paid-tier list prices above to the measured token counts.
