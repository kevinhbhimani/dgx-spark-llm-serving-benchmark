| Model | Config | HF weight (GiB) | HF KV (GiB) | Worker weight (GiB) | Worker KV (GiB) | KV tokens | GPU blocks | Block | KV dtype | GPU mem util | max_model_len | max conc. | Hybrid cache | KV token source | vLLM |
|---|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|
| llama3.1-8b-nvfp4 | pp3 | -- | -- | 1.3 | 92.7 | 4,409,429 | 275,589 | 16 | fp8_e4m3 | 0.80 | 8,704 | 506.6 | no | vllm_startup_log | 0.29.0+5013de39.dev |
| qwen3-next-80b-nvfp4 | pp3 | -- | -- | 15.5 | 77.8 | 13,718,955 | 18,914 | 1072 | fp8_e4m3 | 0.80 | 8,704 | 1576.2 | no | vllm_startup_log | 0.29.0+5013de39.dev |
| qwen3-235b-a22b-nvfp4 | pp3 | -- | -- | 44.9 | 47.8 | 1,568,779 | 98,049 | 16 | fp8_e4m3 | 0.80 | 8,704 | 180.2 | no | vllm_startup_log | 0.29.0+5013de39.dev |
| llama3.1-405b-nvfp4 | pp3 | -- | -- | 74.1 | 18.5 | 181,440 | 11,340 | 16 | fp8_e4m3 | 0.80 | 8,704 | 20.8 | no | vllm_startup_log | 0.29.0+5013de39.dev |
| qwen3.5-397b-a17b-nvfp4-v2 | pp3 | -- | -- | 72.0 | 22.4 | 1,515,946 | 1,045 | 4176 | fp8_e4m3 | 0.80 | 8,704 | 174.2 | no | vllm_startup_log | 0.29.0+5013de39.dev |
| qwen3-coder-480b-a35b-nvfp4 | pp3 | -- | -- | 87.1 | 9.7 | 144,736 | 9,046 | 16 | fp8_e4m3 | 0.80 | 8,704 | 16.6 | no | vllm_startup_log | 0.29.0+5013de39.dev |

HF weight/KV cache columns are optional full-model estimates. Worker weight/KV columns come from the vLLM startup log and describe the actual per-worker serving process when a server log was captured.
