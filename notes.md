# Notes

## Cached model subset at 90% GPU memory utilization

Supply the site-specific model matrix and its pinned snapshots.

```bash
MODELS_YAML=/path/to/models_short.yaml \
GPU_UTIL=0.90 \
CONCURRENCIES="1 4 8 16 32 64 128" \
REPEATS=2 \
CAMPAIGN_CONFIGS="tp2 pp2" \
scripts/run_preflight_then_benchmark.sh
```
