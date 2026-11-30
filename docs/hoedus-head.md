# Select Hoedus as the Ray head

Stop any previous Ray containers on the participating hosts using `scripts/start_ray.sh stop`. Start the head on Hoedus, then point each worker at Hoedus's reachable Ray address.

```bash
# Hoedus. Replace the example address with Hoedus's fabric IPv4 address.
RAY_NODE_IP=192.0.2.10 scripts/start_ray.sh head

# Diya and any additional workers
scripts/start_ray.sh worker 192.0.2.10:6379
```

Run `docker exec vllm-spark ray status` and the benchmark on Hoedus. Use a fresh `OUT_DIR` when changing the head. See the [cluster setup guide](cluster-setup.md) for per-host settings and independent clusters.
