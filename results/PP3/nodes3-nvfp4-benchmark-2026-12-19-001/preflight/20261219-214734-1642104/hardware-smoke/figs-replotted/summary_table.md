| Config | Load | Win (s) | n | Tok/s | Req/s | TTFT p50/p99 (ms) | ITL p50 (ms) | E2E p50 (s) | Goodput (r/s) | GPU energy (J/tok) |
|---|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|
| Single Spark | 1 | 40 | 5 † | 37 ± 1 | 0.12 | 93/865 | 26 ± 1 | 6.6 | 0.12 | 1.024 |
| Single Spark | 4 | 30 | 14 † | 117 ± 2 | 0.47 | 465/1386 | 30 ± 0 | 8.7 | 0.47 | 0.357 |

Values are means over up to 2 independent server launches; ± is the 95% Student-t half-width of the mean.
† fewer than 100 requests; p99 is small-sample noise.
