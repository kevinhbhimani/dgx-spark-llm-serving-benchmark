# Replicate statistics

## Per-arm spread across repeats

| model | config | c | repeats | throughput | strict goodput | loose goodput | median ITL | pooled ITL | median TTFT | energy/token |
|---|---|---|---|---|---|---|---|---|---|---|
| llama3.1-8b-nvfp4 | pp4 | 1 | 1 | 35.8 tok/s (CV n/a, 95%CI n/a) | 0.14 req/s (CV n/a, 95%CI n/a) | 0.14 req/s (CV n/a, 95%CI n/a) | 26.5 ms (CV n/a, 95%CI n/a) | 27.2 ms (CV n/a, 95%CI n/a) | 98.8 ms (CV n/a, 95%CI n/a) | 2.71 J/tok (CV n/a, 95%CI n/a) |
| llama3.1-8b-nvfp4 | pp4 | 2 | 1 | 66.7 tok/s (CV n/a, 95%CI n/a) | 0.263 req/s (CV n/a, 95%CI n/a) | 0.263 req/s (CV n/a, 95%CI n/a) | 28.9 ms (CV n/a, 95%CI n/a) | 28.8 ms (CV n/a, 95%CI n/a) | 122 ms (CV n/a, 95%CI n/a) | 1.8 J/tok (CV n/a, 95%CI n/a) |
| llama3.1-8b-nvfp4 | pp4 | 8 | 1 | 184 tok/s (CV n/a, 95%CI n/a) | 0.72 req/s (CV n/a, 95%CI n/a) | 0.72 req/s (CV n/a, 95%CI n/a) | 41.6 ms (CV n/a, 95%CI n/a) | 42.8 ms (CV n/a, 95%CI n/a) | 363 ms (CV n/a, 95%CI n/a) | 0.779 J/tok (CV n/a, 95%CI n/a) |
| llama3.1-8b-nvfp4 | pp4 | 32 | 1 | 499 tok/s (CV n/a, 95%CI n/a) | 1.92 req/s (CV n/a, 95%CI n/a) | 1.92 req/s (CV n/a, 95%CI n/a) | 62.6 ms (CV n/a, 95%CI n/a) | 49 ms (CV n/a, 95%CI n/a) | 443 ms (CV n/a, 95%CI n/a) | 0.327 J/tok (CV n/a, 95%CI n/a) |
| llama3.1-8b-nvfp4 | tp4 | 1 | 1 | 77.2 tok/s (CV n/a, 95%CI n/a) | 0.303 req/s (CV n/a, 95%CI n/a) | 0.303 req/s (CV n/a, 95%CI n/a) | 11.7 ms (CV n/a, 95%CI n/a) | 11.8 ms (CV n/a, 95%CI n/a) | 145 ms (CV n/a, 95%CI n/a) | 1.62 J/tok (CV n/a, 95%CI n/a) |
| llama3.1-8b-nvfp4 | tp4 | 2 | 1 | 140 tok/s (CV n/a, 95%CI n/a) | 0.55 req/s (CV n/a, 95%CI n/a) | 0.55 req/s (CV n/a, 95%CI n/a) | 12.7 ms (CV n/a, 95%CI n/a) | 12.1 ms (CV n/a, 95%CI n/a) | 142 ms (CV n/a, 95%CI n/a) | 0.934 J/tok (CV n/a, 95%CI n/a) |
| llama3.1-8b-nvfp4 | tp4 | 8 | 1 | 342 tok/s (CV n/a, 95%CI n/a) | 1.34 req/s (CV n/a, 95%CI n/a) | 1.34 req/s (CV n/a, 95%CI n/a) | 21.9 ms (CV n/a, 95%CI n/a) | 15.1 ms (CV n/a, 95%CI n/a) | 491 ms (CV n/a, 95%CI n/a) | 0.418 J/tok (CV n/a, 95%CI n/a) |
| llama3.1-8b-nvfp4 | tp4 | 32 | 1 | 522 tok/s (CV n/a, 95%CI n/a) | 2.06 req/s (CV n/a, 95%CI n/a) | 2.06 req/s (CV n/a, 95%CI n/a) | 58 ms (CV n/a, 95%CI n/a) | 30.8 ms (CV n/a, 95%CI n/a) | 699 ms (CV n/a, 95%CI n/a) | 0.292 J/tok (CV n/a, 95%CI n/a) |

## Every pairwise margin (Welch 95% CI)

(no rows)

## Ranking verdict: top arm separated from all others

(no rows)

## Sealed campaign value vs repeat range

(no rows)
