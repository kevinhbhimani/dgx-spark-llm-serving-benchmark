# Replicate statistics

## Per-arm spread across repeats

| model | config | c | repeats | throughput | strict goodput | loose goodput | median ITL | pooled ITL | median TTFT | energy/token |
|---|---|---|---|---|---|---|---|---|---|---|
| llama3.1-8b-nvfp4 | single | 1 | 2 | 36.6 tok/s (CV 0.3%, 95%CI +/-0.953) | 0.125 req/s (CV 0.0%, 95%CI +/-0) | 0.125 req/s (CV 0.0%, 95%CI +/-0) | 25.4 ms (CV 0.3%, 95%CI +/-0.708) | 26.5 ms (CV 0.4%, 95%CI +/-0.894) | 92.5 ms (CV 1.7%, 95%CI +/-13.7) | 1.02 J/tok (CV 3.4%, 95%CI +/-0.312) |
| llama3.1-8b-nvfp4 | single | 4 | 2 | 117 tok/s (CV 0.2%, 95%CI +/-1.69) | 0.467 req/s (CV 0.0%, 95%CI +/-0) | 0.467 req/s (CV 0.0%, 95%CI +/-0) | 31.4 ms (CV 0.1%, 95%CI +/-0.398) | 30.3 ms (CV 0.1%, 95%CI +/-0.267) | 465 ms (CV 5.4%, 95%CI +/-225) | 0.357 J/tok (CV 1.8%, 95%CI +/-0.0584) |

## Every pairwise margin (Welch 95% CI)

(no rows)

## Ranking verdict: top arm separated from all others

(no rows)

## Sealed campaign value vs repeat range

(no rows)
