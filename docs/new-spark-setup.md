# Add a DGX Spark to the benchmark cluster

1. Provision the new host using the [cluster setup requirements](cluster-setup.md#administrator-prerequisites).
2. Install the same source revision, vLLM image, and Ray version used by the head. Configure a writable local Hugging Face cache.
3. Run `scripts/verify_connectx.sh` on the new host. Set `RAY_NODE_IP` to the local fabric address when the host has multiple networks.
4. Join the chosen head. Replace the example endpoint with the head's address and port.

```bash
scripts/start_ray.sh worker 192.0.2.10:6379
```

5. Run `docker exec vllm-spark ray status` on the head. Confirm that the new host contributes one GPU.
6. Update the affected model entries in `configs/default/models.yaml` or a file selected with `MODELS_YAML`. Choose TP and PP values whose product equals the number of Ray GPU nodes. Run `PLAN_ONLY=1 scripts/run_job.sh` with the selected configurations to check the campaign grid.

The head records Ray membership in campaign provenance. Start a fresh campaign output directory after adding a worker.
