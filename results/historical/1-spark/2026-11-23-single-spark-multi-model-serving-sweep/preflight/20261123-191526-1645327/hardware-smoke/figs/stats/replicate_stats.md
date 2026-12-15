# Replicate statistics

## Per-arm spread across repeats

| model | config | c | repeats | throughput | strict goodput | loose goodput | median ITL | pooled ITL | median TTFT | energy/token |
|---|---|---|---|---|---|---|---|---|---|---|
| llama3.1-8b-nvfp4 | single | 1 | 2 | 37.8 tok/s (CV 0.1%, 95%CI +/-0.318) | 0.15 req/s (CV 0.0%, 95%CI +/-0) | 0.15 req/s (CV 0.0%, 95%CI +/-0) | 24.9 ms (CV 0.1%, 95%CI +/-0.167) | 25.3 ms (CV 0.3%, 95%CI +/-0.617) | 237 ms (CV 0.5%, 95%CI +/-11.7) | 1.11 J/tok (CV 0.9%, 95%CI +/-0.0928) |
| llama3.1-8b-nvfp4 | single | 4 | 2 | 126 tok/s (CV 0.1%, 95%CI +/-1.27) | 0.5 req/s (CV 0.0%, 95%CI +/-0) | 0.5 req/s (CV 0.0%, 95%CI +/-0) | 28.4 ms (CV 0.0%, 95%CI +/-0.0235) | 27.2 ms (CV 0.1%, 95%CI +/-0.162) | 466 ms (CV 0.6%, 95%CI +/-24.7) | 0.379 J/tok (CV 1.1%, 95%CI +/-0.0361) |

## Every pairwise margin (Welch 95% CI)

(no rows)

## Ranking verdict: top arm separated from all others

(no rows)

## Sealed campaign value vs repeat range

(no rows)
