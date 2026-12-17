# Providers: leases and wait targets

The group depends on a few host facilities through narrow contracts, so any environment can supply
its own implementation. The operator configures them. As a role you only need to know what they
mean when a wait or a lease misbehaves. The full contracts are in the repository's
`docs/providers.md`.

## Resource leases (serializing GPUs or anything scarce)

A lease provider is a command (`SHOAL_LEASE_CMD`; `GPU_LEASE_CMD` is accepted as a fallback) that
serializes access to shared resources by key.
- **`status --json`** reports holders and waiters per key. That is what a `lease:<key>` wait target
  reads.
- **`run --key <k> -- <cmd>`** (optional) holds the lease for the command's life.
- **`release`** (optional) clears an explicit hold.

**The scope to take.** `job run --place` picks it from `--needs`. By hand:
- a CPU test suite takes `--lease cpu-light`, which yields to CI;
- `--lease cpu-heavy` is for CPU work that must hold the host (a benchmark). **A bare `--cpu-heavy` also reserves every GPU,** so
  the GPU queue waits behind your suite;
- GPU work asks for `--gpus 1 --min-vram <GiB>` unless it needs the whole host. A long CPU phase and a short GPU phase are two jobs.

An unattributed hold is another job's hold: find its owner, or wait.

## Wait targets

`--target <kind:ref>` on a wait lets the health quorum check the wait for you:

| kind | resolves from |
| --- | --- |
| `job:<name>` | the job unit of that name (`shoal job run --name <name>`) |
| `lease:<key>` | the lease provider's status for that key |
| `time:<ISO UTC>` | the clock |
| `gh-run:<repo>:<run id>` | a GitHub Actions run |
| `gh-pr:<repo>#<n>` | a PR's checks (an empty check list is unknown, never green) |
| `gh-issue:<repo>#<n>` | an issue, resolved when it closes |
| `az-build:<id>` | an Azure Pipelines build (optional provider) |
| `resv:<id>` | a pool reservation or request (`pool status` lists the ids): another role's while it stands, yours until granted |

**Behaviour:**
- A target reported resolved (or invalid) triggers a wake.
- An unknown kind is covered only by the periodic validity wake.
- A provider that cannot answer reports unknown, never resolved.
