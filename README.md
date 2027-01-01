# EmuCoinJoin

A container-based setup for the emulation of CoinJoin transactions on RegTest network.

## Usage

1. Install [Docker](https://docker.com/), [Python](http://python.org/), and [uv](https://docs.astral.sh/uv/).
2. Clone the repository `git clone --recurse-submodules https://github.com/crocs-muni/coinjoin-emulator`.
3. Install dependencies: `uv sync`.
4. Run the default scenario with the default driver: `uv run python manager.py run`.
   - [Scenario](#scenarios) definition file can be specified using the `--scenario` option.

For more complex setups see section [Advanced usage](#advanced-usage).

## Scenarios

Scenario definition files can be passed to the simulation script using the `--scenario` option. The scenario definition is a JSON file with the following structure:

```json
{
    "name": "default",
    "rounds": 0,
    "blocks": 120,
    "default_version": "2.0.4",
    "distributor_version": "2.0.4",
    "default_anon_score_target": 5,
    "default_redcoin_isolation": false,
    "backend": {
        "MaxInputCountByRound": 200,
        "MinInputCountByRoundMultiplier": 0.2,
        ...
    },
    "wallets": [
        {"funds": [200000, 50000]},
        {"funds": [3000000], "delay_rounds": 5},
        {"funds": [1000000, 50000], "delay_rounds": 3},
        {"funds": [100000, {"value": 200000, "delay_rounds": 5}]},
        {"funds": [200000], "version": "2.0.3"},
        {"funds": [4000000], "wasabi": {"anon_score_target": "25"}},
        {"funds": [3500000], "wasabi": {"redcoin_isolation": true}},
        ...
    ],
}
```

The fields are as follows:
- `name` field is the name of the scenario used for output logs.
- `rounds` field is the number of coinjoin rounds after which the simulation terminates. If set to 0, the simulation will run indefinitely.
- `blocks` field is the number of mined blocks after which the simulation terminates. If set to 0, the simulation will run indefinitely.
- `default_version` field is the string representing of the version of wallet wasabi used for clients without the version specification.
- `distributor_version` selects the Wasabi wallet that funds the clients, defaulting to `default_version`.
- `distributor_fee_rate` optionally sets the distributor's fee rate for initial and delayed funding. The recipient gets the full scheduled amount. For example, `"distributor_fee_rate": 2` requests 2 sat/vB.
- Both `distributor_fee_rate` and the wallet's `wasabi.postmix_fee_rate` accept whole sat/vB from 1 to 10000 on Wasabi 2.6.0 and `latest`. Omit either field or set it to `null` to keep that sender's two-block estimate. These settings are independent of the coordinator's `backend.MiningFeeRate`.
- A version names a directory under `containers/wasabi-clients/`: a numbered release (`2.0.2` … `2.0.5`, `2.6.0`) or `latest`. The version decides the services: below 2.6.0 one backend coordinates, 2.6.0 runs a backend and a coordinator, and `latest` runs only a coordinator, because upstream removed the backend in 2.7 (clients read block filters from the node). `latest` cannot be mixed with other versions in one scenario.
- `latest` is the newest stable upstream release (`vX.Y.Z` tag of WalletWasabi) at the time the image was built, with the local patches in `containers/wasabi-clients/latest` and `containers/wasabi-coordinator/latest`. CI and the emulator build without a layer cache, so rebuilding the images (the image workflows, or a run with `--force-rebuild` and no image prefix) picks up a new release; `docker build --build-arg WASABI_REF=v2.8.5` pins a tag or branch. The coordinator and client data of a run contain `wasabi-upstream.json` with the tag and commit that ran. The client and coordinator images resolve the release separately, so the emulator warns after storing the logs when the containers of a run did not all come from the same commit.
- `default_anon_score_target` field sets the default value of target anon score.
- `default_redcoin_isolation` field sets the default option for redcoin isolation.
- `backend` field is the configuration of the Wasabi coordinator (the `wasabi-backend` container before 2.6.0, `wasabi-coordinator` from 2.6.0). The provided fields update the defaults in the version's `Config.json`; keys that version does not know are ignored (`latest` has no `MaxSuggestedAmountBase`).
- `wallets` field is a list of wallet configurations. Each wallet configuration is a dictionary with the following fields:
  - `funds` is a list of funds (`int`s or `dict`s) the wallet will use for coinjoins. In case of a dictionary, the following keys are supported:
    - `value` is the amount of funds the wallet will use for coinjoins.
    - `delay_blocks` is the number of blocks the distributor will wait before sending the corresponding funds to the wallet.
    - `delay_rounds` is the number of coinjoin rounds the distributor will wait before sending the corresponding funds to the wallet.
  - `delay_blocks` is the number of blocks the wallet will wait before participating.
  - `delay_rounds` is the number of coinjoin rounds the wallet will wait before participating.
  - `stop_blocks` is the number of blocks after which the wallet will stop participating.
  - `stop_rounds` is the number of rounds after which the wallet will stop participating. The four start and stop fields work the same in both engines: a JoinMarket taker starts no coinjoin outside them and a maker withdraws its offers.
  - `version` is the string representation of wallet wasabi version used for client running this wallet.
  - `wasabi` is an optional object with Wasabi-specific wallet settings:
    - `anon_score_target` sets the wallet's mixing target. Wasabi 2.6.0 and `latest` automatically use this value, then `default_anon_score_target` if the wallet value is absent or null. Use integers from 2 to 2,147,483,647. The overmixing presets use 1,000,000. If neither value is set, the wallet keeps Wasabi's default (10).
      To replay a 2.6.0 or `latest` scenario written for an older manager that ignored these fields, clear both targets to preserve that behavior. The 2.0.3–2.0.5 clients retain their patched settings.
      Both the manager and the selected client image must support custom targets. The patched `createwallet` RPC sets the configured target before Wasabi saves the new regtest wallet and logs `Creating wallet with changed score target: <target>`. The manager checks `getwalletinfo.anonScoreTarget` before funding. Missing or mismatched values fail startup. Red coin isolation stays enabled. A postmix spend's `min_anon_score` only filters eligible coins at payment time.
    - `redcoin_isolation` toggles red coin isolation on 2.0.3–2.0.5. Wasabi 2.6.0 and `latest` keep isolation enabled.
    - Set `postmix_max_wait_rounds` to a positive integer to start this wallet's withdrawal clock only after a target check. Missing or null keeps the ordinary absolute schedule. Use up-front funding, no fixed wallet stop and an explicit wallet or scenario anonymity target on 2.6.0 or `latest`. The deadline is the planned wallet start (`delay_rounds`, default 0) plus the wait budget. A qualifying observation at the deadline counts. The manager stops the wallet and checks its entire settled balance again. If the last round lowers the share, mixing continues while time remains. Withdrawal delays start at the successful idle check.
    - `postmix_target_percent` is an optional number in (0, 100], default 100. The numerator is the satoshi value of coins at or above the mixing target and the denominator is the entire wallet value. The comparison uses integer ratios. At 100 every coin must qualify. At 99 the last 1% can still be spent if the payment's own `min_anon_score` permits it. The percentage controls when the schedule starts, never the selection of individual payment inputs.
      The manager requests the stop before processing any withdrawals and records the decision in `targets` in `data/postmix_spends.json` as `stop_requested_round`. It requests the stop at the deadline even if the last outputs are still pending. The manager waits for `Idle`, a matching balance and confirmed coins still unspent on the node. Only this verified snapshot supplies the score, values, achieved percentage, block and round. A stop requested by the deadline may settle later. An insufficient share at the deadline yields `timeout`, while a target verified too late for the complete schedule yields `too_late`. The overall run limit takes priority (`horizon`). The manager makes up to three attempts for transient connection failures and timeouts on wallet and node reads during the target check. A persistent RPC failure yields `error`. Only `ready` allows payments. Verify each payment separately. Older managers ignore these fields, so pin a compatible image.
      When `postmix_max_wait_rounds` is set, list `postmix_spends` in payment order. The manager rejects the scenario at load time if either `delay_rounds` or `delay_blocks` decreases from one entry to the next. Missing or null delays count as zero. Payments with equal delays follow the order in the JSON file.
      The manager checks both run limits before preparing each payment and again just before the `send` RPC. The recorded block and round come from this last check. Reaching either limit cancels the payment without counting an attempt. If rounds stall and the run ends early, pending target checks end as `horizon` without further payments. See `data/early_end.json` for the reason.
    - `postmix_fee_rate` optionally sets the fee rate for every withdrawal from this wallet. For example, `"wasabi": {"postmix_fee_rate": 5, "postmix_spends": [{"all": true, "delay_rounds": 10}]}` withdraws all mixed coins after ten rounds at 5 sat/vB.
    - `postmix_spends` is a list of spends of mixed coins to an address outside the mix (the funding wallet of the node). Each entry sets exactly one of `value` (spend at least this many satoshis) and `all: true` (spend every mixed coin), and optionally `delay_blocks`, `delay_rounds` (when the spend becomes due), `min_anon_score` (coins at or above count as mixed; default: above 1) and `coin_selection` (which coins cover `value`: `anon_score`, the default, takes the most private coins first and may pay out far more than `value` when one of them is big; `amount` takes the smallest coin that covers what is left, or the largest coin when none does). The wallet stops mixing, pays the selected coins out in one transaction with the fee subtracted (no change), and resumes mixing if its schedule allows. A failed spend is retried every 30 seconds. The outcome of every spend is stored in `data/postmix_spends.json`.
    - On Wasabi 2.6, `all: true` waits up to 300 seconds for the wallet's CoinJoin to become idle and for its coin list to reflect confirmed, unspent outputs on the node. This includes outputs of a round that was already in its critical phase when stopping was requested. A timeout is recorded as a failed attempt and retried; no incomplete sweep is marked sent. Score-1 change remains excluded unless `min_anon_score` explicitly admits it. Older Wasabi clients do not expose the CoinJoin status and retain their previous stop behavior.
  - `joinmarket` is an optional object with JoinMarket-specific wallet settings (`role`, `offers`, `tumbler_options`, `coinjoin_timeout_blocks`, `max_coinjoins`, `fidelity_bond`, `time_between_rounds`):
    - `postmix_spends` takes the same entries as the Wasabi one, without `min_anon_score`; `coin_selection` can only be `amount`, the default. A JoinMarket coin has no anonymity score, so a coin counts as mixed when a confirmed round of the run created it. JoinMarket never merges mixdepths: a `value` spend pays from the one mixdepth whose coins cover it with the least overshoot, and `all: true` sweeps each mixdepth in its own transaction, listed under `txids`. A maker is stopped for the spend and restarted on its next update; a taker in a running coinjoin is left to finish and the spend retried.

## Engine
You can run the simulation with different CoinJoin protocols. Currently, Wasabi and Joinmarket are supported. 
The default protocol is Wasabi. To run the simulation with Joinmarket, use the `--engine joinmarket` option.  


### JoinMarket round-event statuses

Client exports include `data/jcs-*/joinmarket/jmwalletd.log` for CoinJoin
analysis and `data/jcs-*/logs/*.log` for wallet ownership records. Missing
daemon logs fail the export. Round events remain the ground truth.

`data/joinmarket_round_events.json` records each round's `status`:

- `started`: the attempt is waiting for a mined destination match.
- `failed`: the attempt failed.
- `confirmed`: the destination belongs to one round and matches one mined transaction.
- `multiple_matches`: the destination matches several transactions.
- `duplicate_destination`: several rounds share the same destination address.

`duplicate_destination` takes precedence over the match count. Matching transactions
remain in `destination_matches` for diagnostics, but cannot confirm such a round.
Both conflict statuses make the producer-label manifest incomplete.

`execution_status` preserves what the emulator itself knows about the attempt,
while `status` remains the chain-reconciliation result. The record is written
before the start RPC, so a request that jmwalletd executed but never answered
still has its destination on record:

- `requested`: the start RPC was sent and the run ended before it was answered.
- `started`: jmwalletd acknowledged the start.
- `unknown`: the start RPC failed without saying whether jmwalletd executed it
  (timeout, lost connection); the chain reconciliation decides the outcome.
- `failed`: an acknowledged attempt timed out locally.

## Advanced usage

The simulation script enables advanced configuration for running on different container platforms with various networking setups. This section describes the advanced configuration and shows common examples.

### Raw Bitcoin node data

`run --download-btc-data <dir>` copies the node's datadir (`--download-path`,
default `btc-node:/home/bitcoin/data/`) out of the container after the logs are
stored and before the resources are removed. The copy is a consistent snapshot:
the node is asked to flush its block index and chainstate first, every process
in its container is frozen while the archive is read, and the copy is repeated
when a block arrived in between. The archive is streamed to disk, so the datadir
may be larger than the available memory. The recorded height is the connected
tip; a block accepted at that very instant is connected by whoever opens the copy.

### Backend driver


#### Docker

The default driver is `docker`. Running `docker` requires [Docker](https://www.docker.com/) installed locally and running.

JoinMarket tumbler scenarios using a round limit must also set `blocks` to a
positive limit, which bounds the run.

#### Podman

*Podman support will be likely **removed** in the future versions.*

To run the simulation using `podman`, specify it as driver using `--driver podman` option.

The driver requires [Podman](https://podman.io/) being installed and you may also need to override default IP addresses to communicate via localhost using `--control-ip` and `--wasabi-backend-ip` options. 


#### Kubernetes

To run the simulation on a [Kubernetes](https://kubernetes.io/) cluster, use the `kubernetes` driver. The driver requires a running Kubernetes cluster and `kubectl` configured to access the cluster. 

When the manager itself runs inside the cluster, explicitly pass `--in-cluster`
before `run` (for example, `python manager.py --driver kubernetes --in-cluster run ...`).
This selects service-account credentials and Service DNS endpoints. The manager
does not enable this mode from `KUBERNETES_SERVICE_HOST`. A manager running outside
the cluster with a kubeconfig should omit the flag.

With `--preallocate-pods`, the manager creates all pods and Services before any pod starts.

[`manager/resources.json`](manager/resources.json) (schema 3) defines each engine
role's CPU request (`cpu`, in cores), memory request (`memory_mib`) and NodePort count.
The manager resolves each role into one immutable `ContainerResources` value with
CPU and memory requests and limits. It applies the multiplier to memory and to
CPU only when the role has no explicit CPU limit. Kubernetes and OpenShift use
the resolved values directly.

A role can list ordered `profiles`. The first entry whose `versions` contains
the exact shared backend or coordinator image tag and whose `max_clients` is
at least the wallet count overrides only the fields it supplies. Each entry
inherits directly from the role defaults. Without a match the defaults apply.
The multiplier is applied after selection. Per-run overrides are applied last.

A mixed scenario uses one shared service version, including when a delayed
wallet or the distributor requires the separate coordinator. The wallet version
still determines its client role. Older clients use service tag `2.0.4` when
the backend coordinates, the split layout uses `2.6.0`, and the coordinator-only
layout uses the literal tag `latest`.

For example, the first coordinator profile changes CPU and memory through 27
wallets. The next profile changes only memory for 28–32 wallets on Wasabi 2.6.
For `latest`, CPU and memory both change at 28. The table shows Wasabi 2.6.

| Pod | CPU request / limit (≤27) | Smaller memory request | CPU request / limit (≥28) | Larger memory request |
| --- | --- | --- | --- | --- |
| Bitcoin Core | 0.25 / 3 | 256 MiB | 1 / 3 | 512 MiB |
| Backend | 0.25 / 3 | 640 MiB | 2 / 3 | 1024 MiB |
| Coordinator | 1 / 4 | 1024 MiB | 2 / 6 | 2048 MiB |
| Distributor | 0.15 / 1.5 | 512 MiB | 0.5 / 1.5 | 768 MiB |
| Standard client | 0.075 / 0.151 | 448 MiB | 0.1 / 0.151 | 640 MiB |

When the backend also coordinates rounds, the `2.0.4` profile keeps its
request at 1.25 CPU and 768 MiB and a standard client's request at 0.1 CPU
and 512 MiB through 27 wallets. Bitcoin Core and the distributor keep their
base sizes for that layout. JoinMarket uses the base profiles at every size.

Count every wallet, including delayed starts, and exclude the distributor. Reservation,
launch and retries use the same definition. Each engine pod has one Service.
The tests in `tests/test_pod_preallocation.py` compare the model with the pod and
Service manifests for Wasabi and JoinMarket.

Run `python3 -m manager.resources` in the emulator checkout to export the resolved
Kubernetes quantities, ordered profiles and client version rules (schema 4). The
export uses only the Python standard library. The source JSON remains private
to the emulator. Regenerate the pipeline snapshot and the Lab's offline costs
as described in the pipeline's `docs/architecture.md` under Emulation quota.
The controller and uploader belong to the pipeline and share a separate pod.

The pipeline passes `--pod-images` after `run` on Kubernetes. This JSON object
maps logical names such as `btc-node` and `wasabi-client:2.6.0` to complete
`name@sha256:<digest>` references. The manager uses the same references for
pod reservations, startup and delayed clients. A missing GHCR entry in a supplied
lock fails the run. Standalone runs without a lock keep using the image prefix.

For one Kubernetes or OpenShift run, pass a JSON object after `run` with
`--pod-resources '{"wasabi-client":{"cpu_request":0.1},"btc-node":{"memory_limit_mib":768}}'`.
Use active role names from the export. Each setting applies to every pod of that
role. CPU fields `cpu_request` and `cpu_limit` use positive cores in steps of
0.001. Memory fields `memory_request_mib` and `memory_limit_mib` use positive
integer MiB. The manager selects the version and size defaults first, then
replaces only the supplied fields. Changing a request leaves its limit intact.
Requests above the resulting limits and inactive roles fail before startup.
With overrides enabled the log archive includes `coinjoin_emulator_data/pod_resources.json`
with the effective requests and limits for each role.

The `kubernetes` driver relies on used images being accessible publicly from [DockerHub](https://hub.docker.com/). For that, build the images in `containers` directory manually and upload them to the registry. Afterwards, specify the image prefix using `--image-prefix` option when starting the simulation.

In case *NodePorts* are not supported by your cluster, you may also need to run a proxy to access the services, e.g., [Shadowsocks](https://shadowsocks.org/). Use the `--proxy` option to specify the address of the proxy.

If you need to specify custom namespace, use the `--namespace` option. If you also need to reuse existing namespace, use the `--reuse-namespace` option.

##### Example

Running the simulation on a remote cluster using pre-existing namespace and a proxy reachable on localhost port 8123:
```bash
python manager.py run --driver kubernetes --namespace custom-coinjoin-ns --reuse-namespace --image-prefix "crocsmuni/" --proxy "socks5://127.0.0.1:8123" --scenario "scenarios/uniform-dynamic-500-30utxo.json"
```

#### Running from an in-cluster orchestrator

The command above drives the simulation from your machine, so it has to stay
connected for the whole run. For long runs, deploy the orchestrator into the
cluster and control it with `manager/remote_cli.py`. The orchestrator runs
`manager.py` inside the cluster, so a dropped connection does not end the run.

```bash
# once per namespace: applies containers/emulator-manager/*.yaml
python manager/remote_cli.py --namespace NS deploy --image-prefix "registry.example/"

# copy scenarios into the orchestrator's workspace
kubectl cp scenarios/my_batch NS/$(kubectl get pod -n NS -l app=emulation-manager -o name | cut -d/ -f2):/workspace/scenarios/my_batch

# one simulation, or every *.json in a directory in sorted order with cleanup in between
python manager/remote_cli.py --namespace NS run --scenario /workspace/scenarios/my_batch/one.json
python manager/remote_cli.py --namespace NS run --scenario-dir /workspace/scenarios/my_batch
```

Paths passed to `run` are paths *inside* the orchestrator container, not on your machine.
Once a run is started, the other commands find it from `.run-<namespace>`; you do not
need to say whether it was a single run or a batch:

| Command | Effect |
| --- | --- |
| `status` | progress of the active run (batch: current scenario, how many done) |
| `logs -f` | stream the run's output |
| `skip` | batch only: abandon the current scenario, continue with the next |
| `stop` | stop the run (batch: the whole batch) |
| `download-logs -n 3` | fetch the last 3 finished run archives |
