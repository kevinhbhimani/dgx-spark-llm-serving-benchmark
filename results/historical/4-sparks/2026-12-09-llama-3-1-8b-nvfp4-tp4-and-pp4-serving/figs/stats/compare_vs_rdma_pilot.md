# Campaign comparison

| | new | baseline |
|---|---|---|
| index | /home/dmihovch/dgx-spark-llm-serving-benchmark/results/nodes4-llama-nvfp4-2-benchmark-2026-12-09-001/results/index.csv | /home/dmihovch/dgx-spark-llm-serving-benchmark/baselines/rdma-pilot-2026-10/index.csv |
| rows | 8 | 111 |
| replicates per point | 1 | 1 |
| methodology | steady-exact-v4 | steady-exact-v3 |
| vLLM | 0.29.0+5013de39.dev | 0.19.0+6bc3197f.nv26.04.48680843 |
| image | sha256:a2db2c3758bf98410e46700096508a8de9cc1d8c306df40785ea6c80a57e5a40 | nvcr.io/nvidia/vllm@sha256:98494fdaea68ad892c107180b0be41c99caa3c77683175becc4e202b2cb75b27 |
| window (s) | 300.0 | 1500.0 |
| NCCL transport | RDMA, 1 interface(s) | RDMA, 4 interface(s) |

Ratios are new / baseline. ± is the new campaign's 95% Student-t half-width across replicates. Each ratio reflects the provenance differences above, including transport.

The campaigns share no (model, config, concurrency) point.
