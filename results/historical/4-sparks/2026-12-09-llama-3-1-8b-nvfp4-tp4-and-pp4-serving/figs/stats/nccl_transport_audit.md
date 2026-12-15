# NCCL transport audit

Result directory: `/home/dmihovch/dgx-spark-llm-serving-benchmark/results/nodes4-llama-nvfp4-2-benchmark-2026-12-09-001`. One row per dual-node server launch.

| launch log | model | config | requested | NET/IB channels | GDRDMA | NET/Socket channels | RDMA devices | verdict |
|---|---|---|---|--:|--:|--:|---|---|
| server_llama3.1-8b-nvfp4_pp4_3b8a05273b1a9f56_20261209T193905Z_pid783151.log | llama3.1-8b-nvfp4 | pp4 | NET/IB | 136 | 0 | 0 | 4 (roceP2p1s0f0, roceP2p1s0f1, rocep1s0f0, rocep1s0f1) | ok |
| server_llama3.1-8b-nvfp4_tp4_a47e0d49554f5627_20261209T191022Z_pid777636.log | llama3.1-8b-nvfp4 | tp4 | NET/IB | 195 | 0 | 0 | 4 (roceP2p1s0f0, roceP2p1s0f1, rocep1s0f0, rocep1s0f1) | ok |

2 dual-node launch(es): 2 verified, 0 without NCCL channel lines, 0 with the wrong transport, 0 without a matching serving policy. RDMA devices per launch: [4].
