# **Module: `garden`**

## Purpose

### What?

This module provides [`chaostoolkit`](https://chaostoolkit.org) actions to simulate zone outages and disrupt pods in Gardener-managed clusters. It supports:

- **Compute**: *Termination* or *hard restart/reboot* of nodes in one zone with a min/max lifetime (e.g. 0s-0s to shoot down any machine right when it tries to come up or e.g. 10-60s to let them come up at least for 10s but shoot them down at the latest after 60s).
- **Network**: Blocking only *ingress* or only *egress* or *all* network traffic for nodes in one zone.
- **Pods**: *Termination* of control plane pods (depends on your access permissions - end users have no access), system component pods (Gardener-managed addons in your `kube-system` namespace), or pods in general in one zone with a min/max lifetime (e.g. 0s-0s to shoot down any pod right when it tries to come up or e.g. 10-60s to let them come up at least for 10s but shoot them down at the latest after 60s) with or without a grace period.

:warning: If you block network traffic one way, e.g. *ingress* (resp. *egress*), the other way, then *egress* (resp. *ingress*), is fully opened, so use with care.

You can run the above in parallel, even of the same type, as long as the targeted zones differ. This way you can also test whether you recover after a multi-zonal outage.

This module also provides [`chaostoolkit`](https://chaostoolkit.org) probes:

- **Health Probe**: Probes various Gardener-managed cluster functions in parallel. See [`k8s`](/docs/k8s/readme.md) for details.

### How?

- **Compute** and **Network**: See [cloud provider specific docs](/readme.md#cloud-providers).
- **Pods**: Based on the given zone and filters, pods are identified busily/continuously and *terminated* with or without a grace period. You may provide a min/max lifetime to make the process more random, chaotic, and unpredictable, which may further help you unearth issues.
- **Health Probe**: Deploys probes into the cluster that busily/continuously probe various Gardener-managed cluster functions in parallel. This operation must be rolled back when completed.

### Why?

Developing highly available workload that can tolerate a zone outage is no trivial task. You can find more information on how to achieve this goal [here](https://github.com/gardener/gardener/blob/master/docs/usage/high-availability/shoot_high_availability_best_practices.md). To put your solution to the test, this module will help you.

The probe on the other hand is targeting Gardener developers and output-qualification and puts Gardener HA as such to the test, which requires automation as Gardener-managed clusters perform many functions in parallel.

## Usage

### Actions and Rollbacks

`chaostoolkit` introduces so-called [actions](https://chaostoolkit.org/reference/api/experiment/#action) that can be composed into [experiments](https://chaostoolkit.org/reference/api/experiment/#experiment) that perform operations against a system (here a Gardener-managed Kubernetes cluster). The following actions (and explicit [rollbacks](https://chaostoolkit.org/reference/api/experiment/#rollbacks)) are supported:

Module: [`chaosgarden.garden.actions`](/chaosgarden/garden/actions.py)

- `assess_cloud_provider_filters_impact`: Show which machines/networks would be affected by the given zone and filters. Useful in combination with [wait-for](/docs/human/readme.md) before launching the actual action.
- `run_cloud_provider_compute_failure_simulation`: Run compute failure simulation.
- `run_cloud_provider_compute_failure_simulation_in_background`: Same as above, but running in background as a thread. Normally not used with experiments, but directly in Python (scripts).
- `run_cloud_provider_network_failure_simulation`: Run network failure simulation.
- `rollback_cloud_provider_network_failure_simulation`: Rollback network failure simulation explicitly (usually performed automatically above, but can also be invoked explicitly as rollback step in an experiment to deal with interruptions).
- `run_cloud_provider_network_failure_simulation_in_background`: Same as above, but running in background as a thread. Normally not used with experiments, but directly in Python (scripts).

- `run_control_plane_pod_failure_simulation`: Run control plane pod failure simulation (depends on your access permissions - end users have no access).
- `run_control_plane_pod_failure_simulation_in_background`: Same as above, but running in background as a thread. Normally not used with experiments, but directly in Python (scripts).
- `run_system_components_pod_failure_simulation`: Run system component pod failure simulation (Gardener-managed addons in your `kube-system` namespace).
- `run_system_components_pod_failure_simulation_in_background`: Same as above, but running in background as a thread. Normally not used with experiments, but directly in Python (scripts).
- `run_general_pod_failure_simulation`: Run general pod failure simulation.
- `run_general_pod_failure_simulation_in_background`: Same as above, but running in background as a thread. Normally not used with experiments, but directly in Python (scripts).

- `run_shoot_cluster_health_probe`: Run shoot cluster health probe (usually only interesting to Gardener developers).
- `rollback_shoot_cluster_health_probe`: Rollback shoot cluster health probe explicitly (usually performed automatically above, but can also be invoked explicitly as rollback step in an experiment to deal with interruptions).
- `run_shoot_cluster_health_probe_in_background`: Same as above, but running in background as a thread. Normally not used with experiments, but directly in Python (scripts).

### Pod Selectors

The following pod selectors are supported:

- `pod_node_label_selector`, e.g. `topology.kubernetes.io/zone=world-1a,worker.gardener.cloud/pool=cpu-worker,...`, right-hand side may be a regex, operators are `=|==|!=|=~|!~`
- `pod_label_selector`, e.g. `gardener.cloud/role=controlplane,gardener.cloud/role=vpa,...`, regular [pod label selector](https://kubernetes.io/docs/concepts/overview/working-with-objects/labels/#label-selectors) (not interpreted by `chaosgarden`)
- `pod_metadata_selector`, e.g. `namespace=kube-system,name=kube-apiserver.*,...`, right-hand side may be a regex, operators are `=|==|!=|=~|!~`
- `pod_owner_selector`, e.g. `kind!=DaemonSet,name=kube-apiserver.*,...`, right-hand side may be a regex, operators are `=|==|!=|=~|!~`

### Configuration

The following [configuration](https://chaostoolkit.org/reference/api/experiment/#configuration) fields are mandatory:

- `project`: Gardener project name
- `shoot`: Shoot cluster name

### Secrets

The following [secret](https://chaostoolkit.org/reference/api/experiment/#secrets) field is optional:

- `kubeconfig_path`: Path to `kubeconfig` file with Garden cluster configuration and credentials

You can omit this field if `$KUBECONFIG` points to your `kubeconfig` file (default).

### Workload Identity

Shoots that use [Workload Identity](https://github.com/gardener/gardener/blob/master/docs/usage/shoot/shoot-workload-identity.md) instead of static credentials (i.e. the `CredentialsBinding` references a `WorkloadIdentity` rather than a `Secret`) are supported for `aws`, `azure`, and `gcp` (the cloud providers for which Gardener supports Workload Identity).

Instead of reading a `Secret`, this module then requests short-lived tokens for the `WorkloadIdentity` from the Gardener API server (`TokenRequest` on the `workloadidentities/token` subresource) and exchanges them with the cloud provider, using the non-secret configuration of the `WorkloadIdentity` (`spec.targetSystem.providerConfig`):

- `aws`: `AssumeRoleWithWebIdentity` for `roleARN`
- `azure`: client assertion for `clientID` in `tenantID`, operating on `subscriptionID`
- `gcp`: Workload Identity Federation token exchange as per `credentialsConfig`, operating on `projectID` (only the default universe domain `googleapis.com` and its `sts`/`iamcredentials` endpoints are accepted, as the config is editable by any project member)

The resulting cloud credentials are refreshed automatically with a fresh Gardener token whenever they expire, so even long-running simulations (and their rollbacks) keep working. Tokens and credentials are kept in memory only.

#### Required Permission

Requesting Workload Identity tokens requires the `create` permission on the `workloadidentities/token` subresource in the namespace of the `WorkloadIdentity` (as referenced by `credentialsRef.namespace` of the shoot's `CredentialsBinding`, which may differ from the project namespace). Gardener intentionally does **not** grant it to project members by default, not even to project admins. If the permission is missing, the module fails fast with an explanatory error before any simulation starts. In that case, use the cloud provider-specific modules directly with explicit credentials instead.

#### Security Considerations

:warning: Read this before granting the permission. It is **not** a chaosgarden-specific permission:

- **It hands out the shoot's full infrastructure permissions.** The token is a bearer token for the cloud role/identity of the `WorkloadIdentity`, i.e. the same permissions Gardener uses to manage the shoot's infrastructure (e.g. creating and deleting networks, machines, and on GCP even service accounts). Whoever holds the permission can request tokens directly (e.g. with `kubectl create --raw`) and use them for anything that role allows, not only for chaosgarden simulations.
- **Access cannot be revoked immediately.** Tokens can be requested with the landscape's maximum lifetime (`48h` by default). Removing the permission only prevents new tokens; already issued tokens and the cloud sessions obtained with them stay valid until they expire. Cutting access off immediately requires recreating the `WorkloadIdentity` (changing its UID and thereby its `sub` claim), which only helps if the cloud trust relationship is pinned to that UID (and not a wildcard).
- **Grantees can pass it on.** Kubernetes only lets users create role bindings for permissions they hold themselves. A grantee who is also a project admin (who may create `Roles`/`RoleBindings` in the project namespace) can therefore bind the permission to further users or service accounts.
- **Do not grant it to service accounts in the project namespace.** Project members with the service account manager role can request tokens for any service account in the project namespace, so binding the permission to such a service account effectively grants it to all of them.
- **Cloud audit logs cannot tell grantees and Gardener apart.** The cloud provider sees the same `sub` claim as for Gardener's own requests (on AWS, only the freely chosen session name `chaosgarden` differs). Attribution to a person is only possible via the audit log of the Gardener API server (`TokenRequest` on `workloadidentities/token`).

Recommendations for Gardener landscape operators:

- Grant the permission only temporarily (for the duration of the chaos tests) and remove it afterwards.
- Grant it to individual users who are **not** project admins, e.g. project viewers, so that they cannot pass it on. Project viewers cannot read `WorkloadIdentity` resources, so also grant `get` on the `WorkloadIdentity` (as in the example below), which is all that the cloud provider simulations need.
- Restrict it to the single `WorkloadIdentity` of the shoot via `resourceNames`.
- Only grant it if the owner of the cloud account accepts that the grantee can act with the shoot's infrastructure permissions.

```yaml
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: my-workload-identity-token-requestor
  namespace: garden-myproj # namespace of the WorkloadIdentity
rules:
- apiGroups: ["security.gardener.cloud"]
  resources: ["workloadidentities/token"] # grants the cloud provider permissions of the WorkloadIdentity, see above
  resourceNames: ["my-workload-identity"]
  verbs: ["create"]
- apiGroups: ["security.gardener.cloud"]
  resources: ["workloadidentities"] # read access, required for project viewers
  resourceNames: ["my-workload-identity"]
  verbs: ["get"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: my-workload-identity-token-requestor
  namespace: garden-myproj # namespace of the WorkloadIdentity
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: my-workload-identity-token-requestor
subjects: # individual users only, preferably not project admins, see above
- apiGroup: rbac.authorization.k8s.io
  kind: User
  name: jane.doe@example.com
```

Note: tokens requested by users carry the standard claims (`iss`, `sub`, `aud`, etc.) and `gardener.cloud.workloadIdentity`, but no `shoot`/`project`/`seed` context claims (only gardenlets get those). Trust relationships that match on the `sub` claim (as recommended by the provider extension docs) work as expected.

## Examples

- [Assess Filters Impact](/docs/garden/assess-filters-impact.json)
- [Run Compute Failure Simulation](/docs/garden/run-compute-failure-simulation.json)
- [Run Network Failure Simulation](/docs/garden/run-network-failure-simulation.json)

- [Run Control Plane Pod Failure Simulation](/docs/garden/run-control-plane-pod-failure-simulation.json)
- [Run System Components Pod Failure Simulation](/docs/garden/run-system-components-pod-failure-simulation.json)
- [Run General Pod Failure Simulation](/docs/garden/run-general-pod-failure-simulation.json)

- [Run Shoot Cluster Health Probe as Hypothesis](/docs/garden/run-shoot-cluster-health-probe-as-hypothesis.json) (doesn't really fit as it must run in background, which is not supported by `chaostoolkit`)
- [Run Shoot Cluster Health Probe as Method](/docs/garden/run-shoot-cluster-health-probe-as-method.json) (the better alternative and almost identical in `chaostoolkit` behavior)

- [Explicit Garden Secrets](/docs/garden/explicit-garden-secrets.json) (if you do not want to use `$KUBECONFIG`)
