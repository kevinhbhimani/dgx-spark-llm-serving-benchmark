# Campaign comparison

| | new | baseline |
|---|---|---|
| index | /home/dmihovch/dgx-spark-llm-serving-benchmark-nodes3/results/nodes3-nvfp4-benchmark-2026-12-19-001/preflight/20261219-214734-1642104/hardware-smoke/results/index.csv | /home/dmihovch/dgx-spark-llm-serving-benchmark-nodes3/baselines/pmbs26-tcp/index.csv |
| rows | 4 | 224 |
| replicates per point | 2 | 1 |
| methodology | steady-exact-v4 | steady-exact-v3 |
| vLLM | 0.29.0+5013de39.dev | 0.19.0+6bc3197f.nv26.04.48680843 |
| image | sha256:a2db2c3758bf98410e46700096508a8de9cc1d8c306df40785ea6c80a57e5a40 | nvcr.io/nvidia/vllm@sha256:98494fdaea68ad892c107180b0be41c99caa3c77683175becc4e202b2cb75b27 |
| window (s) | 30.0 | 1500.0 |
| NCCL transport | unknown | TCP sockets, 1 interface(s) |

Ratios are new / baseline. ± is the new campaign's 95% Student-t half-width across replicates. Each ratio reflects the provenance differences above, including transport.

| model | config | loads | ITL p50 @c_low (ms) new | base | ratio | peak tok/s new (c) | base (c) | ratio | max goodput new | base |
|---|---|--:|--:|--:|--:|--:|--:|--:|--:|--:|
| llama3.1-8b-nvfp4 | single | 2 | 26.5 ± 0.9 (c=1) | 26.0 | 1.02x | 117 ± 2 (4) | 126 (4) | 0.93x | 0.467 | 0.492 |
