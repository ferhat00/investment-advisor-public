Single-shot baseline. Read only {digest}; use no other file and no web search.

Question: {question}

In at most 150 words give: a stance (LONG, NEUTRAL, AVOID, SHORT or NO_EDGE); the probability that the name beats the benchmark named in the question over the next 365 days (0 to 1); and a central fair value with its currency.

Then write {baseline_path} as one JSON object: {{"p_thesis": <0-1>, "stance": "<stance>", "fair_value": <number>, "ccy": "<ISO code>", "model": "<your model name>", "written_utc": "<ISO time>"}}.
