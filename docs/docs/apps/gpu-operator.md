# GPU operator

## Purpose

`kubernetes/apps/gpu-operator/gpu-operator` runs the NVIDIA GPU operator (device discovery,
dcgm-exporter metrics, CDI) alongside the standalone `dra-driver-nvidia-gpu` chart. See
[GPU time-slicing → Dynamic Resource Allocation](../migrations/gpu-time-slicing-to-dra.md) for the
device-plugin-vs-DRA split this operator is configured for, and why its Kustomization health check
matters to that migration.

## No NVIDIA runtime class

The Talos GPU extension had an `nvidia` containerd runtime until 1.14. From 1.15 it holds only the
driver files, so nothing here may set `runtimeClassName: nvidia`.

- **Apps** get the card from the CDI spec that the DRA driver writes for each claim.
- **The operator's own pods** (dcgm-exporter, feature discovery, the validator) hold no claim. The
  container toolkit DaemonSet runs an NRI plugin that adds the card to them, with
  `cdi.nriPluginEnabled`. It gives the whole card only to pods in the `gpu-operator` namespace.

Two udev rules in the extension created the `/dev/nvidia*` devices until 1.14. `talos/cluster.yaml.j2`
now carries them. The toolkit creates `/dev/nvidia-uvm` as well, but too late: the DRA plugin copies
the device list when it starts, and if `nvidia-uvm` is missing then, GPU pods on that node lose CUDA
without an error
([dra-driver-nvidia-gpu#1380](https://github.com/kubernetes-sigs/dra-driver-nvidia-gpu/issues/1380)).
To recover, delete the node's DRA plugin pod, then its GPU pods.

The toolkit installs under `/var/lib/nvidia` because the rest of a Talos host is read-only, and
`hostPaths.driverInstallDir` is `/usr/local` because the extension puts the driver there.

With the NRI plugin on, the operator deletes the `nvidia`, `nvidia-cdi` and `nvidia-legacy`
RuntimeClasses.

## DRA metrics need extra plumbing

Setting `dcgmExporter.env.KUBERNETES_ENABLE_DRA=true` is not enough on its own to get pod labels
onto GPU metrics. The operator ships the dcgm-exporter DaemonSet with
`automountServiceAccountToken=false`, and only overrides that when `enablePodLabels`,
`enablePodUID`, or a real `DCGM_EXPORTER_CONFIGMAP_DATA` is set (unverified against upstream
source: `controllers/object_controls.go`, function `dcgmExporterEnvRequiresAPIAccess`). Without the
token, the exporter logs "pod labels will not be available" and every GPU metric loses
`exported_pod`/`exported_namespace`, labels the per-pod VRAM panels in the `ai/llmkube` NVIDIA
dashboard query directly. `enablePodLabels: true` restores the token.

With pod labels on, dcgm-exporter still needs to resolve GPU to pod through `resource.k8s.io`
objects instead of the retired device-plugin pod-resources view, and the operator's own
ServiceAccount carries no such access. `app/rbac.yaml` adds a ClusterRole/ClusterRoleBinding
(`nvidia-dcgm-exporter-dra`) granting `get`/`list`/`watch` on `deviceclasses`, `resourceclaims`,
`resourceclaimtemplates`, and `resourceslices`. Without it, every metric loses its pod, namespace
and container labels and the GPU dashboard panels go blank.

## Alert design: excluding an inference node from GpuHighMemoryUsage

`GpuHighMemoryUsage` excludes the node running an llmkube InferenceService. `llama.cpp` holds its
weights and KV cache resident by design, sitting at about 92% of the card whether or not a request
is in flight. That card's real failure mode, CUDA OOM killing the server, is covered by
`InferenceServiceDown` and pod restart alerting instead.

Excluding by `exported_container!="llama-server"` does not work, and only looked like it did while
the runtime pod was the card's sole GPU tenant. The card is time-sliced, so DCGM attributes its
total `FB_USED` to exactly one co-tenant pod at a time, and alternates: over 24 hours the same
20.7GiB was stamped with the runtime pod for 96 of 288 samples and with an unrelated transcoder pod
for the other 192, mutually exclusive, never concurrent (#4565). When the alert fires, nothing in
the series identifies the real owner, and no label matcher on the metric itself can tell them apart.

Excluding by node is therefore the only correct scope. The node is derived from the llmkube runtime
pod label rather than named in the rule, so the exclusion follows the InferenceService if it is
renamed or moved. The 1h `max_over_time` keeps the exclusion asserted across a runtime pod restart,
which would otherwise re-open the flap. Every other GPU node still alerts normally. Verified live:
the series count dropped from 3 to 2 once the exclusion took effect.
