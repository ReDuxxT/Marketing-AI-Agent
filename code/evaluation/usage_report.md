# Full-run model and cost report

Run: `python code/main.py` on the 500 rows in `dataset/marketing_requests.csv`.

| Provider | Model | Calls | Input tokens | Output tokens | Total tokens | Estimated cost |
|---|---|---:|---:|---:|---:|---:|
| None | None (deterministic Python) | 0 | 0 | 0 | 0 | $0.00 |

- Requests: 500
- Average total tokens per request: 0
- Estimated total cost: $0.00
- Estimated cost per request: $0.00

The planner uses no LLM provider, model, prompt calls, or tokenizer estimates. Output generation is deterministic for fixed kickoff data and Python behavior. Creative recommendations use supplied copy and recorded video-segment bounds; no vision model is used. The report reflects the final run that generated the submitted `output.csv`.
