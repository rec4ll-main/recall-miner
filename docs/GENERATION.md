# Hosted generation (Chutes or Engy)

Recall's generation tier (T4) uses a hosted model. It does not need a local GPU. The CPU and GPU profiles continue to serve storage, embedding and reranking independently.

Two providers are supported:

| Provider | Name in `GENERATION_PROVIDERS` | Endpoint (fixed) | Default model | Advertised model id |
|---|---|---|---|---|
| Chutes | `chutes` (default) | `https://llm.chutes.ai/v1` | `Qwen/Qwen3.8-27B-TEE` (`CHUTES_MODEL`) | the `CHUTES_MODEL` value |
| Engy | `engy` | `https://api.engy.ai/v1` | `qwen3.8-27b` (`ENGY_MODEL`) | `engy/<ENGY_MODEL>` |

You list the providers to use, in order, in `GENERATION_PROVIDERS` (for example `engy,chutes`). The first one serves requests; the next one takes over a request the first cannot answer (see [Failover](#failover)). Providers are chosen by name and the endpoints are fixed, so an arbitrary URL is never used.

Follow [SETUP.md, section 6](../SETUP.md#6-optional-hosted-generation) to install it. This reference covers operation and recovery. Use the documentation from your deployed release: ledger initialization and retry behavior can differ between releases.

## Shape

The optional Compose profile `generation` adds two private services. The earlier profile name `chutes` still works and selects the same services:

| Service | Role |
|---|---|
| `chutes-generation` | Calls your provider (and the failover provider, when set) and records provider attempts in a persistent ledger per provider |
| `chutes-genproxy` | Registers the `generate` capability and forwards requests to the sidecar on port `19201` |

The service names keep their earlier `chutes-` prefix for every provider, so existing installs keep their ledger volume and routing.

Both run as UID/GID `1001:1001`, with a read-only root filesystem, dropped capabilities and no published ports. The generation proxy checks `/health/generation` before advertising readiness.

Set `COMPOSE_PROFILES=generation` in `.env`, alongside the CPU or GPU `COMPOSE_FILE` selection from SETUP.md. Generation is disabled when `GEN_OPENAI_URL` is set, `GENERATION_CONNECTOR` is not `chutes` (the sidecar's fixed connector name), or `GENERATION_PROVIDERS` names neither `chutes` nor `engy`; arbitrary OpenAI-compatible endpoints and local generation are unsupported.

## Settings

Set these in `.env` and run `docker compose up -d`.

| Setting | Default | Purpose |
|---|---|---|
| `GENERATION_PROVIDERS` | `chutes` | Providers in order, comma-separated: `chutes`, `engy`, `engy,chutes` or `chutes,engy`. The first serves requests; the second, if listed, is the failover. One entry means no failover |
| `CHUTES_MODEL` | `Qwen/Qwen3.8-27B-TEE` in the template | Exact Chutes model ID (`org/name`); aliases and pools are refused. Needed whenever Chutes is listed |
| `CHUTES_KEY_DIR` | unset | Existing host directory containing `api-key` for Chutes; mounted read-only at `/run/chutes` |
| `ENGY_MODEL` | `qwen3.8-27b` | Engy model ID (a single name, no `/`) |
| `ENGY_KEY_DIR` | unset | Existing host directory containing `api-key` for Engy; mounted read-only at `/run/engy` |
Entries are case-insensitive; duplicates are dropped. An entry that is not a supported provider is ignored with one `generation_provider_ignored` startup line and listed under `failover.ignored` on `/health/generation`. A list with no supported provider turns generation off (embedding and rerank keep serving).

Only the providers you list need a key. An unset key directory mounts the empty `deploy/no-key` directory from the checkout; a key directory you set must exist before Compose starts.

### Advanced settings

| Setting | Default | Purpose |
|---|---|---|
| `GENERATION_MAX_CONCURRENT` | `4` (`1`–`16`) | How many generation requests the sidecar sends at once, whichever provider serves; each provider's ledger gets this many slots. Match it to your provider plans. The earlier name `CHUTES_MAX_CONCURRENT` still works when this is unset |
| `GEN_ATTEMPT_TIMEOUT_SECONDS` | `25`, or `12` with a second provider listed | Seconds before a stalled first attempt is abandoned and the request's one retry (or failover) starts |
| `CHUTES_STATE_DIR` | the `chutes-state` volume | Absolute host path for the ledgers instead of the default volume |
| `CHUTES_LEDGER_ID` | unset | UUID that pins the Chutes ledger (`/state/hosted.sqlite`) |
| `ENGY_LEDGER_ID` | unset | UUID that pins the Engy ledger (`/state/engy-hosted.sqlite`) |

Compose passes the provider and model settings to the miner, the proxy and the sidecar, so all three advertise the same model id. A model's availability and rate limits depend on the provider; check current capacity with your account.

### Credential files

Use the [key-file commands](../SETUP.md#62-key-files) to create `api-key` outside the checkout, one directory per provider. The sidecar (UID 1001) must be able to read it, and it refuses a file that group or others can write; mode `0644` works. A root-owned `0600` file is unreadable by UID 1001.

Use a separate credential for each miner. Keep keys out of command-line arguments and logs. The sidecar reads them at startup, so restart `chutes-generation` after rotating one. Do not set `CHUTES_API_KEY`.

A missing or unreadable key for the **primary** provider stops the sidecar at startup with `Chutes credential file unavailable` or `Engy credential file unavailable`. A missing key for the **failover** provider only turns failover off (see below).

### Persistent ledgers

Each provider has its own ledger file in `/state`: `/state/hosted.sqlite` for Chutes (the same file earlier releases used) and `/state/engy-hosted.sqlite` for Engy. By default, Compose mounts the named volume `chutes-state` at `/state`; the image supplies its ownership for UID 1001. On first start the sidecar creates the ledger of each provider in use; later starts open the same files. No manual initialization is required.

For a host bind mount, create `CHUTES_STATE_DIR` with owner `1001:1001` and mode `0750` before starting. Preserve that directory when changing configuration.

Setting `CHUTES_LEDGER_ID` or `ENGY_LEDGER_ID` to a ledger's UUID makes a missing or different ledger an error. Without a pin, a deleted ledger is recreated empty at the next start and loses the record of unresolved provider requests. Keep the ledgers on persistent storage; do not delete them, share them between miners or restore an older copy to clear an error. The service detects replacement or rollback while running, but cannot reliably detect an older copy restored across a restart.

## Failover

With two providers in `GENERATION_PROVIDERS`, a request moves once from the first (the primary) to the second (the failover provider) when the primary:

- stalls past the attempt timeout (12 seconds by default with a second provider listed), or drops the connection after the request was sent;
- answers with a server error (`500`, `502`, `503`, `504`) or a rate limit (`429`);
- cannot be reached (connection or TLS failure), or cannot take a new request (every slot busy, or too many unknown outcomes held, see [Failure behaviour](#failure-behaviour-by-design)).

The failover attempt gets the rest of the request's deadline and is the request's only retry. A stalled primary attempt stays pending in the primary's ledger and is never resent. A rejected answer (a `4xx` other than `429`, a mismatched model or missing final content) and a reused request key never fail over. With one provider listed the sidecar behaves as before: one retry on the same provider after a stall, a drop or a `5xx`.

Each failover is logged as one line, with no keys or request content:

```bash
docker compose logs --tail 200 chutes-generation | grep '"generation_failover"'
```

The miner keeps advertising and reporting the primary's model id while a request is served by the failover provider.

Because each provider has its own ledger, unknown outcomes on the primary never block the failover provider. The Chutes ledger admits up to two carried unknown outcomes (spend protection); the Engy ledger admits up to eight, because an Engy call costs a small fraction of a cent. If the primary cannot admit any request but the failover can, `/health/generation` stays ready with the reason `primary unavailable (…); failover serving`.

**A failover provider that cannot be used never blocks the primary.** Failover then stays off, the sidecar logs one `generation_failover_off` line with the reason, and `/health/generation` shows it under `failover`:

| `failover.reason` | What to check |
|---|---|
| `Engy failover: …` / `Chutes failover: …` | That provider's key file, model or ledger, as in the primary's reasons below |

The order is your choice, so the second provider is never promoted: if the **first** provider's key or ledger cannot be used, generation stops as it would with one provider. Fix it, or put the working provider first.

## Verify before advertising

With `GENERATION_ENABLED=false`, start the configured stack and check the sidecar:

```bash
docker compose config --quiet
docker compose up -d
docker compose exec -T chutes-generation python -c "
import urllib.request, urllib.error
try:
    r = urllib.request.urlopen('http://127.0.0.1:19201/health/generation', timeout=5)
    print(r.status, r.read().decode())
except urllib.error.HTTPError as e:
    print(e.code, e.read().decode())"
```

A healthy response is HTTP `200` with `status: ok`, your `provider`, the advertised `model` and a `failover` object (`enabled`, `provider`, `reason`, `ignored`). This checks local configuration and admission capacity; it does not make a provider request or prove that the provider can currently serve the model. Follow the provider test in SETUP.md before enabling `GENERATION_ENABLED`.

A `503` includes a reason:

| Reason | What to check |
|---|---|
| `generation disabled` | Connector or provider selection and `GEN_CHUTES_ENABLED`; the stock profile enables it |
| `hosted configuration invalid` | Exact model ID and credential contents |
| `hosted ledger directory missing; refusing to create it` | The `/state` mount |
| `hosted ledger missing; refusing to create a new one` | A ledger ID is pinned, but the expected file is missing |
| `hosted ledger identity mismatch` | The mount or configured UUID points to a different ledger; do not bypass the pin to clear the error |
| `hosted ledger or journal directory not writable by runtime UID` | Ownership and permissions on the existing ledger directory |
| `CHUTES_LEDGER_ID must be a ledger id (UUID) or left empty` (or `ENGY_LEDGER_ID …`) | Invalid UUID configuration |
| `GENERATION_MAX_CONCURRENT must be a whole number from 1 to 16` | Concurrency setting |
| `hosted deadline unavailable` | Invalid timeout in a custom override |
| `GEN_ACQUIRE_TIMEOUT_SECONDS must be a number of seconds` | Invalid queue timeout in a custom override |
| `hosted request in progress` | All active provider slots are occupied; readiness returns when one is available |
| `unresolved hosted attempt held` | The unresolved-attempt limit is reached; see [recovery](#failure-behaviour-by-design) |
| Other `hosted ledger …` reasons | Unreadable, damaged or replaced storage; preserve it for diagnosis |

Readiness requires a free active slot and permits up to the provider's limit of recent attempts with unknown outcomes. The generation proxy withdraws the capability while this check is unavailable.

## Provider errors

Inspect the provider's status and outcome in the sidecar log:

```bash
docker compose logs --tail 200 chutes-generation | grep generation_transport_v1
```

| Result | Action |
|---|---|
| HTTP `429` | Check account limits and model capacity; reduce concurrency or choose an available model. Without failover the sidecar does not retry it |
| HTTP `401` | Check or rotate the key, then restart the sidecar |
| HTTP `402` | Check provider billing or balance |
| HTTP `5xx` | Check provider status; repeated failures can require a different model |
| `completed_unaccepted` | The response failed local validation, for example a missing or mismatched model identity or missing final content |

A complete provider HTTP error other than `408` is recorded as terminal. It fails that attempt but does not, by itself, make the local health check unavailable. HTTP `408`, a truncated reply or a lost connection after dispatch can leave an unknown outcome in the ledger. Failed requests still affect the miner's service results even if its sidecar remains healthy.

## Deadlines (how a slow completion surfaces)

The default miner budget is 58 seconds (`GENERATION_BACKEND_TIMEOUT_SECONDS`). It forwards the remaining budget minus a 2-second margin to the sidecar. The sidecar uses the smaller of that budget and its own 58-second limit (`GEN_OPENAI_TIMEOUT_SECONDS`). A normal request therefore has about 56 seconds for hosted generation, including queueing and retries.

The Recall API scores a generation answer only if it arrives within 60 seconds (it waits up to 90). The 58-second default keeps every answer, including one from a retry or failover, inside that window with 2 seconds for the network. Raising it lets slow answers through to customers, but API probes do not count answers after 60 seconds.

The first provider attempt has a 25-second limit (12 seconds with a second provider listed; `GEN_ATTEMPT_TIMEOUT_SECONDS` overrides both). A stalled or disconnected attempt can be followed by one new attempt when at least 15 seconds remain, on the failover provider when failover is on. All attempts share the original request deadline. Requests are not streamed and use the provider's default output limit; a slow model can exhaust the budget without returning headers.

The stock Compose profile forwards `GEN_ATTEMPT_TIMEOUT_SECONDS` but not `GEN_OPENAI_TIMEOUT_SECONDS` or `GEN_ACQUIRE_TIMEOUT_SECONDS`. Changing those two requires an explicit Compose override.

## Concurrency

With `GENERATION_MAX_CONCURRENT=N`, the sidecar permits N active generation requests and up to 2×N waiters, whichever provider serves them. Waiters have a 25-second queue limit by default. A full queue returns `503 generation_overloaded`.

The miner separately limits generation requests with `GENERATE_MAX_INFLIGHT` (default `8`). If you increase provider concurrency above 8, account for this miner limit too. Raise limits only when the host and provider can sustain the extra requests.

The older `GEN_MAX_INFLIGHT`, `GEN_MAX_QUEUE`, `HOSTED_MAX_OUTSTANDING`, `HOSTED_MAX_CONCURRENT`, `HOSTED_RECOVERY_POLICY` and `HOSTED_UNKNOWN_AGE_OUT_SECONDS` settings are ignored by the generation sidecar and produce a `setting_ignored` warning. Use `GENERATION_MAX_CONCURRENT`.

## Failure behaviour (by design)

Every provider attempt is recorded in that provider's ledger before dispatch. If its outcome is unknown, its ledger row stays `pending` as a record of possible spend.

After a stalled or disconnected attempt, the sidecar may send one new attempt within the original deadline (to the second provider when one is listed). The first attempt remains pending; both may incur provider charges. Requests refused before dispatch send nothing to the provider.

A caller that disconnects after an attempt is sent (a dropped API connection, or a restart of the miner process) does not stop that attempt. The sidecar reads the reply to the end, or until the request deadline, so the outcome is recorded instead of left unknown. A caller that disconnects before the send sends nothing.

Recent unknown outcomes up to the provider's limit (two for Chutes, eight for Engy) permit new requests; one more blocks new requests on that provider until enough earlier attempts stop counting. The one permitted retry excludes its own stalled first attempt from that count. Each unknown attempt ages out of the admission count after five minutes, but its row remains in the ledger. Aging out does not establish whether the provider completed or billed it.

Inspect a ledger through the service's own mount (`/state/engy-hosted.sqlite` for Engy):

```bash
docker compose --profile generation run --rm --no-deps -u 1001:1001 chutes-generation \
  python hosted_accounting.py status /state/hosted.sqlite
```

To mark an old attempt as reconciled with an unknown outcome:

```bash
docker compose --profile generation run --rm --no-deps -u 1001:1001 chutes-generation \
  python hosted_accounting.py reconcile /state/hosted.sqlite --attempt <attempt-id>
```

The command only accepts attempts at least 300 seconds old. It preserves the attempt and request key, does not resend the request, and records `unknown` rather than a successful provider outcome. You can select by `--request-key` or `--all-pending-older-than` instead. Check provider usage records when reconciling possible spend. Do not edit the SQLite file or reconcile against a restored older copy.

## Switching provider

Changing the first entry of `GENERATION_PROVIDERS` changes the model id your miner advertises (for example from `Qwen/Qwen3.8-27B-TEE` to `engy/qwen3.8-27b`). Set the new provider's model and key directory, then run `docker compose up -d`; Compose recreates the miner, the proxy and the sidecar with matching settings. Each provider keeps its own ledger, so switching back opens the earlier ledger again.

## Rollback

To stop serving generation, set `GENERATION_ENABLED=false` in `.env` and run `docker compose up -d`. Then stop `chutes-generation` and `chutes-genproxy` and remove `generation` (or `chutes`) from `COMPOSE_PROFILES` if they are no longer needed. Keep the ledgers and credential files.

To turn failover off, list one provider in `GENERATION_PROVIDERS` and run `docker compose up -d`.

`GEN_CHUTES_ENABLED` is fixed to `true` by the stock profile, so setting it in `.env` does not disable generation. Storage, embedding and reranking continue independently.
