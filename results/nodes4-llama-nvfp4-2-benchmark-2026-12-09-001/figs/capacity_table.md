| Config | HF weight (GiB) | HF KV (GiB) | Worker weight (GiB) | Worker KV (GiB) | KV tokens | GPU blocks | Block | KV dtype | GPU mem util | max_model_len | max conc. | Hybrid cache | KV token source | vLLM |
|---|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|
| tp4 | -- | -- | 1.4 | 38.3 | 2,422,288 | 151,393 | 16 | fp8_e4m3 | 0.35 | 8,704 | 278.3 | no | vllm_startup_log | 0.29.0+5013de39.dev |
| pp4 | -- | -- | 1.0 | 38.5 | 2,509,648 | 156,853 | 16 | fp8_e4m3 | 0.35 | 8,704 | 288.3 | no | vllm_startup_log | 0.29.0+5013de39.dev |

HF weight/KV cache columns are optional full-model estimates. Worker weight/KV columns come from the vLLM startup log and describe the actual per-worker serving process when a server log was captured.
