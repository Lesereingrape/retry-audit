# retry-audit

Finds retry loops that send a request **again** after the server already accepted it,
because reading the *response* was mistaken for failing to send the *request*.

```python
async def _post(self, url, payload):
    for attempt in range(self._conn_options.max_retry + 1):
        try:
            async with self._session.post(url, json=payload) as response:
                return await response.json()          # the POST landed here
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            await asyncio.sleep(interval)              # ContentTypeError is an ClientError
```

```
api.py:4: _post: POST at line 4 is sent again when `json()` raises aiohttp.ContentTypeError,
retried by `except aiohttp.ClientError, asyncio.TimeoutError` at line 6
```

The provider created the resource on the first attempt. The loop does not know that, so it
creates it again — usually `max_retry + 1` times, which is how a metered avatar session, a
reserved participant, or an issued token gets duplicated by a bad `Content-Type` header.

## Why a linter can see this

Which exceptions a body read can raise is fixed knowledge, not a guess:

| call | what it raises | is that a transport error? |
| --- | --- | --- |
| `await aiohttp_response.json()` | `json.JSONDecodeError` (**ValueError**) | no |
| | `aiohttp.ContentTypeError` (**ClientError**, *not* ValueError) | yes |
| `httpx_response.json()` | `json.JSONDecodeError` | no |
| `requests_response.json()` | `requests.JSONDecodeError` (ValueError **and** RequestException) | yes |
| `json.loads(text)` | `json.JSONDecodeError` | no |

So the two handler families that retry loops actually use — `except (ClientError,
TimeoutError)` and `except Exception` — both swallow the decode failure, and the request
gets re-sent. `aiohttp.ContentTypeError` is the one that surprises people: it is an
`aiohttp.ClientError` but not a `ValueError`, which is why a loop that correctly guards
`except ValueError: raise non_retryable` still re-posts when the body is served as
`text/plain`.

## What counts as a retry

Two spellings: a loop that sleeps and goes again, and a decorator that re-runs the whole
call. The decorator is easier to miss because there is no `except` anywhere in the file:

```python
@backoff.on_exception(backoff.expo, Exception, max_tries=3)
def create_session(url, payload):
    return requests.post(url, json=payload).json()   # the POST is re-run too
```

tenacity retries on *every* exception unless told otherwise, and `backoff.on_exception`
re-runs for any subtype of the type it names — so a bare `@retry`, or one narrowed to
`ValueError`, still re-sends the request when the body will not parse. A decorator narrowed
to connection errors does not, and the tool stays quiet.

## Install

```bash
pip install git+https://github.com/Lesereingrape/retry-audit.git
```

No dependencies beyond the standard library; the analysis is pure `ast`.

## Use

```bash
retry-audit path/to/package              # print findings, exit 1 if any
retry-audit --json src/                  # machine-readable
retry-audit -q .                         # print nothing, only set the exit code
```

Exit code is `0` when nothing was found and `1` when something was, so it drops into a CI
step as-is. Findings are ordered by file and line.

Silence a line that is genuinely safe to repeat (a poll, an idempotency-keyed write) with a
trailing comment on the request:

```python
async with self._session.post(url, json=payload) as response:  # retry-audit: idempotent
```

## What it declines to report

Reporting every `except Exception` around a decode would bury the real ones, so the tool
checks that the clause actually reaches the next iteration, with the failing exception type
bound. A clause that bails for anything that is not a connection error never re-posts:

```python
except Exception as e:
    is_recoverable = False
    if isinstance(e, (aiohttp.ClientConnectionError, asyncio.TimeoutError)):
        is_recoverable = True
    if not is_recoverable:
        break                                  # ContentTypeError is not a connection error
    await asyncio.sleep(1.0)                   # so this line is unreachable for it
```

That shape is `livekit-plugins-ultravox`'s real code, and it is not a bug. Neither is a
request whose success body is never read (`return` on a 2xx, parse in the caller), nor a
`GET`/`DELETE`, nor a loop that takes one attempt per call.

## Validated against livekit/agents

Run over `livekit-plugins/` at `upstream/main`: **13 findings in 8 files**, and those 8 are
the sites confirmed by hand and fixed in
[PR #9069](https://github.com/livekit/agents/pull/9069),
[PR #9070](https://github.com/livekit/agents/pull/9070) and
[PR #9071](https://github.com/livekit/agents/pull/9071). Re-running each branch removes
exactly its own findings and nothing else:

| plugin | file:line | handler | POSTs per failed start (measured) |
| --- | --- | --- | --- |
| avatario | `api.py:118` | `except Exception` | 4 |
| keyframe | `api.py:88` | `except Exception` | 4 |
| lemonslice | `api.py:257` | `except Exception` | 4 |
| liveavatar | `api.py:115` | `except (ClientError, TimeoutError)` | 4 |
| runway | `avatar.py:165` | `except Exception` | 4 |
| anam | `api.py:159` | `except (ClientError, TimeoutError)` | 4 |
| did | `api.py:65` | `except (ClientError, TimeoutError)` | 4 |
| tavus | `api.py:195` | `except (ClientError, TimeoutError)`, after a `ValueError` guard | 4 |

The "measured" column comes from a fake `aiohttp` session that counts requests and always
replies `200` with a body that cannot be decoded — the harness in the PRs above, not an
inference from reading the code. `bey`, `trugen`, `bithuman`, `simli` and `avatartalk` were
checked the same way and are clean; the tool reports them as clean too.

## Sweep beyond livekit

Same analysis, decorator pass on, over twenty-eight other Python trees
(`prefect`, `mlflow`, `huggingface_hub`, `litellm`, `storm`, `nucliadb`, `locust`, `crewai`,
`astrbot`, `deer-flow`, apache/airflow, `snowflake-connector-python`, `databricks-sql-python`,
`clickhouse-connect`, `minio-py`, `opentelemetry-python`, `dagster`, `superset`, plus the
inference track below). Three produced real findings, and reading each one is what makes the
tool worth running rather than just interesting —

* **apache/airflow**: 16 findings, all of them the Dataprep hook's 8 `@retry`-decorated POST
  methods ([PR #78434](https://github.com/apache/airflow/pull/78434)). The rest of that tree has
  97 retry-decorated functions, and the 3 others that send a POST or PATCH are correct code and
  stay quiet: the Snowflake OAuth request retries only through
  `retry_if_exception(_is_retryable_oauth_error)` and never parses the body inside the retried
  call, and the two Cloud SQL PATCH loops wait for a long-running operation to finish rather than
  re-sending the change.
* `src/huggingface_hub/utils/_oauth_device.py:111`: repeats the device-authorization POST on a bad
  body. Device-code polling *is* the design (RFC 8628), so this is the `# retry-audit: idempotent`
  case, not a bug.
* `deer-flow/docs/experiments/task-continuity-20260912/common.py:86` and `:131`: the handler names
  the decode error it just caught as a retryable condition. Experiment code, low value either way.

The rest are true negatives, which is the other half of the answer. `prefect` has 18
retry-decorated functions (12 `@retry`, 6 `@retry_async_fn`) and not one of them sends a POST.
`databricks-sql-python` has no `post`/`patch` call site in the tree at all, and
`snowflake-connector-python`, `clickhouse-connect` and `minio-py` retry inside
urllib3/`HTTPAdapter`, whose default `allowed_methods` excludes POST — a different question, one
this tool does not try to answer.

### The inference track

Ten more trees, each a fresh `codeload` tarball of its default branch, counted the same way:

| tree | `.py` files | `.post` / `.patch` | decorators named like a retry | findings |
| --- | --- | --- | --- | --- |
| `vllm-project/vllm` | 7036 | 892 / 56 | 4 | 1 |
| `sgl-project/sglang` | 10135 | 1006 / 360 | 3 | 4 (3 sites) |
| `ray-project/ray` | 5266 | 404 / 461 | 12 | 0 |
| `huggingface/transformers` | 5303 | 26 / 36 | 9 | 0 |
| `modal-labs/modal-client` | 574 | 15 / 51 | 13 | 0 |
| `celery/celery` | 461 | 0 / 1 | 13 | 0 |
| `docker/docker-py` | 136 | 2 / 40 | 0 | 0 |
| `NVIDIA/TensorRT-LLM` | 345 | 6 / 0 | 0 | 0 |
| `deepspeedai/DeepSpeed` | 1209 | 0 / 7 | 0 | 0 |
| `encode/httpx` | 60 | 33 / 3 | 0 | 0 |

Five records over four sites, every one of them in a test harness or a dev script, and reading
each is what keeps the table honest rather than impressive. `simple_eval_common.py:327` is
counted twice because the handler at line 339 catches both exception types the decode can raise
there (`json.JSONDecodeError` and `requests.JSONDecodeError`), which is the deduplication the
report documents rather than two bugs.

Two of the four sites are deadline-bounded readiness polls against a server the same script
started: `tests/v1/kv_connector/moriio_integration/test_write_dummy_e2e_rocm.py:718`
(`while time.monotonic() < deadline` around a `/v1/completions` probe, `except
requests.RequestException: pass`) and `python/sglang/compile_deep_gemm.py:157` (rank-0 warms
`/generate` inside a `while` with `time.sleep(10)`). That is the `# retry-audit: idempotent`
case. The other two — `python/sglang/test/simple_eval_common.py:327`,
`test/registered/vlm/test_rust_native_mm_mmmu.py:91` — re-POST a *generation* when the body
will not parse, which spends compute and creates nothing, in eval code nobody ships.

`ray`'s zero is the number worth explaining, because it has 404 POST and 461 PATCH call sites
and twelve decorators whose name says retry. They are narrow or aimed at reads:
`python/ray/autoscaler/_private/gcp/node_provider.py:35` retries only on `BrokenPipeError`,
`release/ray_release/cluster_manager/minimal.py:31` passes `exceptions=(ClusterEnvCreateError,)`,
and `.buildkite/copy_files.py:30`'s bare `@retry` wraps a GET. It is also the clearest example
of what this pass cannot see — see [Scope](#scope).

Two candidates were dropped because they were only ever present in a stale local clone:
`browser_use/sync/auth.py` and `litellm/scripts/verify_adaptive_router.py` are both gone from
upstream `main`. **Run this against a fresh checkout.** A finding on a path that no longer exists
is not a finding, it is a closed PR.

## Scope

Static, single-function: it cannot know that a provider deduplicates by `client_request_id`,
that an endpoint is documented as safe to repeat, or that a payload is generated per attempt
so the second request is a different resource. Every finding is a question about a specific
line, not a verdict. `httpx` and `requests` clients are modelled; sync `urllib3`, `gcloud`,
and queue consumers are not.

The decorator pass matches four names (`retry`, `retry_async`, `retry_sync`, `on_exception`) and
does not resolve a project-local one: dd-trace-py's
`@fibonacci_backoff_with_jitter(attempts=5, until=lambda result: isinstance(result, Response))`
on a POST helper is a retry loop it never enters. That one happens to be safe — it stops as soon
as a `Response` comes back, so an accepted request is not re-sent — but a custom name is a blind
spot, not a clean bill of health.

Single-function also means one frame deep, which is how `ray`'s zero stays honest. Its
`create_cluster_env` (`release/ray_release/cluster_manager/minimal.py:31`) is decorated with
`exceptions=(ClusterEnvCreateError,)`, and its body only calls `create_cluster_env_from_image`.
That helper (`release/ray_release/anyscale_util.py:106`) wraps *both* the SDK create and the
`result.result.id` read in `except Exception` and re-raises as `ClusterEnvCreateError` — the
exact type the decorator names. A create the server accepted, whose response carries no id,
therefore does get re-sent, and no single-function pass sees the pair. It is not a bug there
because the helper first searches for a cluster env by a name derived from the image and test,
so the retry normally reuses the one it just made — a fact about that API, not about the loop,
and the reason every finding here ends as a question about a line.

## Tests

```bash
pytest
```

32 tests: each of the shapes above as a reduced client, both retry spellings, the
`catches()` subtype rules they depend on, and the CLI's exit codes and JSON record.

## Prior art

Retrying a non-idempotent request is usually caught at runtime, if at all —
[tracelint](https://github.com/tideworks/tracelint) diffs repeated HTTP calls in a request
trace. This is the static half: no traffic, no instrumentation, and it finds the bug before
the first call.
