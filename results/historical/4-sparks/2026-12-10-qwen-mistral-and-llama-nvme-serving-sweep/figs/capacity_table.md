| Model | Config | HF weight (GiB) | HF KV (GiB) | Worker weight (GiB) | Worker KV (GiB) | KV tokens | GPU blocks | Block | KV dtype | GPU mem util | max_model_len | max conc. | Hybrid cache | KV token source | vLLM |
|---|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|
| qwen3-235b-a22b-nvfp4 | pp4 | -- | -- | 33.6 | 58.7 | 2,533,424 | 158,339 | 16 | fp8_e4m3 | 0.80 | 8,704 | 291.1 | no | vllm_startup_log | 0.29.0+5013de39.dev |
| mistral-medium-3.5-128b-nvfp4 | tp4 | -- | -- | 21.0 | 69.1 | 1,642,656 | 102,666 | 16 | fp8_e4m3 | 0.80 | 8,704 | 188.7 | no | vllm_startup_log | 0.29.0+5013de39.dev |
| mistral-medium-3.5-128b-nvfp4 | pp4 | -- | -- | 19.0 | 75.8 | 1,629,152 | 101,822 | 16 | fp8_e4m3 | 0.80 | 8,704 | 187.2 | no | vllm_startup_log | 0.29.0+5013de39.dev |
| qwen3.6-35b-a3b-nvfp4 | tp4 | -- | -- | 5.0 | 86.5 | 7,471,513 | 17,168 | 528 | auto | 0.80 | 8,704 | 858.4 | no | vllm_startup_log | 0.29.0+5013de39.dev |
| qwen3.6-35b-a3b-nvfp4 | pp4 | -- | -- | 5.7 | 88.0 | 10,560,128 | 14,559 | 1056 | auto | 0.80 | 8,704 | 1213.2 | no | vllm_startup_log | 0.29.0+5013de39.dev |
| llama3.1-8b-nvfp4 | tp4 | -- | -- | 1.4 | 92.4 | 6,024,608 | 376,538 | 16 | fp8_e4m3 | 0.80 | 8,704 | 692.2 | no | vllm_startup_log | 0.29.0+5013de39.dev |
| llama3.1-8b-nvfp4 | pp4 | -- | -- | 1.0 | 94.9 | 6,088,320 | 380,520 | 16 | fp8_e4m3 | 0.80 | 8,704 | 699.5 | no | vllm_startup_log | 0.29.0+5013de39.dev |

HF weight/KV cache columns are optional full-model estimates. Worker weight/KV columns come from the vLLM startup log and describe the actual per-worker serving process when a server log was captured.
