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
retry-audit --stats ./vllm-main          # what the pass saw, not what it found
```

`--stats` is the counter behind every number in the sweep tables below: files read, retry
constructs, `post`/`patch` sites, the `mock.patch` sites it refuses to count as requests, and
findings. It always exits `0`, so it is a measuring tool rather than a gate.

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

### `mock.patch` is not an HTTP PATCH

Side effects are matched by attribute name, which means `mock.patch("…")` looks like a PATCH.
Running the checker across the sweep's test suites made that concrete: `livekit/agents` has 168
`.patch(` call sites and **none** of them sends anything — they are `mock.patch` in the plugin
tests. Same for `docker-py` (2 `post`, 0 `patch`, 40 `mock.patch`), and `vllm` counts 1030
`mock.patch` against 26 real PATCH sites.

The matcher now resolves the receiver before it believes the verb: a `patch` call is skipped when
the leftmost name is `mock` or `mocker`, when any part of the receiver chain is a name imported
from `unittest.mock`, or when `patch` itself came from a mocking module (the bare
`with patch("clock")` spelling). `post` is never skipped, and a client `PATCH` in a file that
imports `mock` is still reported — both are test cases. `--stats` prints the two counts apart so a
reader can see what was set aside.

Re-running the sweep with the fix moved no published finding, because none of the trees above had
a retry construct wrapped around a mock. That is the lucky part of the story: a checker that
reports `mock.patch` as a duplicate write is one you learn to run with `src/` only, which is
exactly how a real finding in a test harness gets filtered out by hand and lost.

The same name hazard survives one library over: `responses.post(…)` and `aioresponses(…).post(…)`
*register* a mocked route, and the matcher still reads them as requests. It is measured rather than
fixed, and the measurement is itself name-based — one pass over the sweep counted three such sites, a
wider pattern set (adding `requests_mock.post` and `httpretty`) finds 38: 32 in airflow's
`providers/apache/druid/tests/unit/apache/druid/hooks/test_druid.py`, 6 in dagster's
`python_modules/libraries/dagster-airbyte/dagster_airbyte_tests/test_resources.py`. Neither number
changes the tables: airflow's 16 records are all in `hooks/dataprep.py`, and dagster reports 0
findings, so no row below contains a route registration. If a tree starts producing them, the
receiver rule is where the fix belongs — and an exact count of them is not worth publishing, because
that is the same guess that produced the false positives above.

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
checked the same way and are clean; the tool reports them as clean too. Read that as "no decode
failure re-posts", not "nothing re-posts": four of those five would appear if a truncated body
counted as a failed send, which is the open question in [Scope](#scope).

## Sweep beyond livekit

Same analysis, decorator pass on, over forty-two trees beyond livekit/agents — 84,238 `.py` files;
counting livekit once makes forty-three trees and 85,570 files, and those forty-three are where the
61,493 `mock.patch` sites in [the false-positive section](#mockpatch-is-not-an-http-patch)
are counted. Every number in this section is the printed output of one `retry-audit --stats` call on
that tree, not a number kept in a notebook: `prefect`, `mlflow`, `huggingface_hub`, `litellm`, `storm`,
`nucliadb`, `locust`, `crewai`, `astrbot`, `deer-flow`, apache/airflow, `snowflake-connector-python`,
`databricks-sql-python`, `clickhouse-connect`, `minio-py`, `opentelemetry-python`, `dagster`,
`superset`, `pip`, `ansible`, `transformers`, `openai-python`, `botocore`, `distributed`,
`streamlit`, `uvicorn`, `nats.py`, `client_python`, `deepeval`, `dd-trace-py`, `conan`,
`poetry`, `langchain`, `ragflow`, `sentry-python`, `elasticsearch-py`, `prompt-layer`, `facebook-wda`,
plus the inference track below. Three produced real findings, and reading each one is what makes the
tool worth running rather than just interesting —

* **apache/airflow**: 16 findings, all of them the Dataprep hook's 8 `@retry`-decorated POST
  methods ([PR #78434](https://github.com/apache/airflow/pull/78434)). `--stats` counts 44 functions
  in that tree whose decorator name is one of the four the pass matches, and sets 18239 `mock.patch`
  sites aside; the 3 retry-decorated senders outside Dataprep are correct code and stay quiet: the
  Snowflake OAuth request retries only through
  `retry_if_exception(_is_retryable_oauth_error)` and never parses the body inside the retried
  call, and the two Cloud SQL PATCH loops wait for a long-running operation to finish rather than
  re-sending the change.
* `src/huggingface_hub/utils/_oauth_device.py:111`: repeats the device-authorization POST on a bad
  body. Device-code polling *is* the design (RFC 8628), so this is the `# retry-audit: idempotent`
  case, not a bug.
* `deer-flow/docs/experiments/task-continuity-20260912/common.py:86` and `:131`: the handler names
  the decode error it just caught as a retryable condition. Experiment code, low value either way.

The rest are true negatives, which is the other half of the answer. `prefect` (3924 files, 556 retry
loops) has 12 functions carrying one of the four decorator names the pass matches, and not one of
them sends a POST. The pass misses a shape there entirely: `@retry_async_fn` is project-local, appears
on 5 files, and none of those files contains a `post` or `patch` call either — checked by hand, because
the pass would not have looked. That is the blind spot in [Scope](#scope), not a clean bill of health.
`databricks-sql-python` has no `post`/`patch` call site in the tree at all, and
`snowflake-connector-python`, `clickhouse-connect` and `minio-py` retry inside
urllib3/`HTTPAdapter`, whose default `allowed_methods` excludes POST — a different question, one
this tool does not try to answer.

### The inference track

Ten more trees, each a fresh `codeload` tarball of its default branch, counted by `retry-audit --stats`
(the whole table is the transcribed output of ten `--stats` calls, so a column cannot drift from the tool):

| tree | `.py` files | retry loops | `post` / `patch` | `mock.patch` ignored | findings |
| --- | --- | --- | --- | --- | --- |
| `vllm-project/vllm` | 7005 | 372 | 926 / 26 | 1030 | 1 |
| `sgl-project/sglang` | 10041 | 462 | 1022 / 28 | 3092 | 4 (3 sites) |
| `ray-project/ray` | 5249 | 794 | 403 / 14 | 1685 | 0 |
| `huggingface/transformers` | 5300 | 30 | 26 / 6 | 282 | 0 |
| `modal-labs/modal-client` | 574 | 69 | 15 / 0 | 67 | 0 |
| `celery/celery` | 461 | 56 | 0 / 0 | 908 | 0 |
| `docker/docker-py` | 136 | 5 | 2 / 0 | 40 | 0 |
| `NVIDIA/TensorRT-LLM` | 311 | 35 | 4 / 4 | 62 | 0 |
| `deepspeedai/DeepSpeed` | 1209 | 12 | 0 / 3 | 57 | 0 |
| `encode/httpx` | 60 | 2 | 33 / 3 | 0 | 0 |

The `patch` column is small almost everywhere because most of what an attribute-name match calls a PATCH
is `mock.patch`: sglang sets aside 3092 of 3120, celery all 908 of its 908, docker-py all 40. Two earlier
drafts of this table listed the merged counts (`1006 / 360`, `0 / 1`, `2 / 40`) and were wrong in the
direction that makes a checker look busier than it is.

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

`ray`'s zero is the number worth explaining, because it has 403 POST and 14 PATCH call sites
across 794 retry loops and seven decorators whose name says retry (and 1685 `mock.patch` sites the
pass now sets aside). They are narrow or aimed at reads:
`python/ray/autoscaler/_private/gcp/node_provider.py:35` retries only on `BrokenPipeError`,
`release/ray_release/cluster_manager/minimal.py:31` passes `exceptions=(ClusterEnvCreateError,)`,
and `.buildkite/copy_files.py:30`'s bare `@retry` wraps a GET. That last one is not even inside the
seven: the walker skips any path component starting with a dot, so `--stats` never reads
`.buildkite/`. Scanning that file on its own gives `files=1 retry_loops=1 retry_decorators=1 post=1
findings=0`, which is the whole difference between the table's 794 loops and the 795 a plain `rglob`
sees. It is also the clearest example of what this pass cannot see — see [Scope](#scope).

Seven more infrastructure trees, each fetched as a fresh tarball the same day, produced nothing worth
a pull request. They are listed so nobody sweeps them twice on the way to a number:

| tree | `.py` files | retry loops | `post` / `patch` | `mock.patch` ignored | findings |
| --- | --- | --- | --- | --- | --- |
| `streamlit/streamlit` | 1317 | 68 | 143 / 0 | 2350 | 0 |
| `openai/openai-python` | 2624 | 49 | 198 / 0 | 76 | 0 |
| `nats-io/nats.py` | 226 | 94 | 0 / 0 | 4 | 0 |
| `dask/distributed` | 334 | 640 | 3 / 3 | 28 | 0 |
| `boto/botocore` | 292 | 21 | 0 / 0 | 216 | 0 |
| `encode/uvicorn` | 84 | 14 | 1 / 0 | 7 | 0 |
| `prometheus/client_python` | 50 | 3 | 0 / 0 | 3 | 0 |

`openai-python` is the one a reader would expect to appear, and the reason it does not is a good
design rather than luck: its retries go through `retry_request`, which re-runs a request only after an
`APIStatusError` was chosen from the response's *status and headers* (`_should_retry` reads
`x-should-retry`), and the body is parsed by `_process_response` after the retry loop has already
returned — so a decode failure cannot re-open the request. `botocore` and `client_python` are quiet for
a duller reason: neither builds a request with a `.post(` attribute (`0` sites), so this pass has
nothing to say about them either way. Streamlit's 143 POSTs are `page.request.post` in Playwright e2e
files plus one `requests.post` in `credentials.py`, none inside a retry region. A zero here is the tool
agreeing with a library's design, which is the outcome to want.

### Six agent-framework trees

The same `--stats` run, six more trees, each a fresh tarball fetched the day the table below was
transcribed. These are not in the 84,238-file count above — that figure was taken before they were
pulled, and this section exists so the difference is visible instead of quietly edited away.

| tree | `.py` files | retry loops | `post` / `patch` | `mock.patch` ignored | findings |
| --- | --- | --- | --- | --- | --- |
| `google/adk-python` | 2207 | 112 | 206 / 12 | 1772 | 0 |
| `microsoft/autogen` | 546 | 25 | 19 / 2 | 64 | 0 |
| `langchain-ai/langgraph` | 485 | 46 | 52 / 10 | 43 | 0 |
| `modelcontextprotocol/python-sdk` | 869 | 15 | 253 / 1 | 10 | 0 |
| `pydantic/pydantic-ai` | 3009 | 372 | 467 / 7 | 463 | 0 |
| `openai/openai-agents-python` | 1022 | 72 | 23 / 0 | 212 | 2 |

Five zeroes, and one pair of records that a reader should see explained rather than filed. Both live
in `src/agents/extensions/sandbox/cloudflare/sandbox.py`, both under the same shape:
`_persist_workspace_via_http` (`@retry_async` at 1445, POST at 1464) and `_post_workspace_archive`
(`@retry_async` at 1516, POST at 1526) — two of the 11 decorators the pass matched. Each does
`body = await resp.json(content_type=None)` inside `try/except Exception: pass` (1467–1470, 1534–1537),
then raises a typed error carrying
`retryable=_cloudflare_retryability_for_status(resp.status)`. A handler whose body is just `pass` falls
through to the next attempt as far as this analyzer is concerned, which is why the pair is reported at all.
It is not a re-send decision: the decode is swallowed there, and the exception that reaches `retry_if`
(1447, 1517 — `isinstance(exc, aiohttp.ClientError) or _is_transient_workspace_error(exc)`) is the typed
one, whose retryability `_is_transient_workspace_error` (sandbox.py:202) reads off the HTTP status alone.
The upload comment at 1513 ("Each upload attempt sends the same validated bytes") is the other half: the
repeat posts the same archive. Declined as correct code the pass cannot model, in the same family as
openai-python's `retry_request` above.

Two of those four were, though, never real. This table's openai-agents column read `4` until the rule
described in [Scope](#scope) shipped: the tool was naming an exception that `content_type=None` makes
impossible. Re-running the six trees after the fix changes no other row, and of the four trees whose
numbers this file publishes, only the twelve-file check above moved — so livekit's 14, airflow's 16,
litellm's 1 and nucliadb's 0 stand as written.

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

The file walk skips any path component starting with a dot (plus `node_modules` and `build`), which is
what keeps `.git` internals out of a repo-wide run — and, less comfortably, what keeps `.buildkite`,
`.github` and `.circleci` out too. Those are exactly the directories where "retry the deploy call"
lives, so a clean tree-wide number does not mean the CI helpers are clean. Point the tool at one of
them explicitly to see it.

The 14th site in livekit/agents is the proof, and it is not one of the PRs: `livekit-agents`'
own gateway client (`livekit/agents/inference/avatar.py:435`) POSTs `/avatar/sessions` inside
`for i in range(max_retry + 1)` with `except aiohttp.ClientError` around it. It is correct —
one `Idempotency-Key` is generated per `start()` before the loop and sent on every attempt, so
a retried create replays the first result instead of paying for a second session. Nothing in
that function's own text says the gateway honours the key, so the tool cannot know it either.

The decorator pass matches four names (`retry`, `retry_async`, `retry_sync`, `on_exception`) and
does not resolve a project-local one: dd-trace-py's
`@fibonacci_backoff_with_jitter(attempts=5, until=lambda result: isinstance(result, Response))`
on a POST helper is a retry loop it never enters. That one happens to be safe — it stops as soon
as a `Response` comes back, so an accepted request is not re-sent — but a custom name is a blind
spot, not a clean bill of health.

Two more gaps are measured rather than guessed, and one of them is deliberately still open.
`@backoff.on_exception(expo, RETRIABLE_EXCEPTIONS, ...)` names a tuple built at module scope, which the
pass reads as an unresolvable class name and therefore matches against nothing. Inlining those
assignments from the file's own module level changes no verdict anywhere it was run — 0 new findings
across thirteen trees, including nucliadb, which has 47 retry-named decorators and 689 POST sites.
So the resolution is not shipped: a model change that buys nothing on real code is noise risk without
evidence, and the gap is written here instead.

The other one is a question about the exception table at the top of this file. `await resp.json()` and
`await resp.text()` can also fail as *transfer* errors — `aiohttp.ClientPayloadError`, a
`ClientError` that `except (ClientError, TimeoutError)` catches and a narrow `except ValueError` does
not. Seeing that takes two changes: the payload error has to join what an awaited body read raises, and
`.text()` and `.read()` have to count as body reads at all. Together they move livekit/agents from 14
records over 9 sites to 28 over **14**, and the five new sites are `bey/avatar.py:128`,
`bithuman/avatar.py:656`, `hamming/_transport.py:98`, `simli/avatar.py:293`, `trugen/avatar.py:138` —
all of them POSTs whose success body is read inside a clause that catches `ClientError`, which is why
the "clean" row in the validation table above is narrower than it sounds. The same two changes move
nothing in apache/airflow (16 records over the same 8 Dataprep sites, before and after) or litellm (1
record, 1 site): those bodies already fail as an exception their clause catches, so neither the record
count nor the site count can grow. Only the first change, without the second, takes livekit to 23
records and still names no new site — the missing body reads are what hide the five.

Precision cuts the other way too, and one example is fixed in the code rather than documented as a gap.
`await resp.json(content_type=None)` cannot fail as `aiohttp.ContentTypeError`: aiohttp guards the
mimetype check with a truthiness test on that argument (`if content_type:`), so a literal `None` — or an
empty string — removes that failure mode from the call. The released analyzer read the callee's name and
not its keywords, so it reported ContentTypeError re-posts for exactly the spelling that prevents them.
Twelve files across livekit/agents, apache/airflow, litellm, nucliadb and openai-agents use the keyword;
scanning those twelve with the rule and without it moves exactly one record set — openai-agents'
`sandbox.py`, 4 records to 2 — and leaves livekit/agents (14 records over 9 sites), apache/airflow (16 over
8), litellm (1) and nucliadb (0) exactly as published. Of the six trees in the table above, only
openai-agents contains the call at all, which is why five of the six rows are identical before and after.
`tests/test_core.py` pins both halves:
bare `json()` and `json(loads=json.loads)` still raise ContentTypeError, `json(content_type=None)` and
`json(content_type='')` no longer do. A record that a library makes structurally impossible is a false
positive of the same kind as `mock.patch`, found a week later and in a corner nobody thought to look in.

Records are not sites, and holding them apart is the point. An earlier draft of this paragraph quoted
airflow 16 → 24 and litellm 1 → 2; those came from a probe that edited the shipped raise-tables in
place, so the baseline it compared against already contained the change being measured. Deep-copying
the tables per model is what produces the numbers above. None of the five is published as a finding
here: a truncated body from a provider that already returned 200 is a different probability from a
wrong `Content-Type`, and four of those five files are already under review in the PRs above. It would
still not reach nucliadb, where both gaps compound — an unresolved alias hides a payload-error retry
whether or not the payload error is modelled, and the tree reports 0 records under either change.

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

42 tests: each of the shapes above as a reduced client, both retry spellings, the
`catches()` subtype rules they depend on, the `mock.patch` exclusion in both of its spellings
(plus the case that a real client PATCH still reports in a file that imports `mock`), the two
statements in [Scope](#scope) about what a body read is allowed to fail as, the one about what
`content_type=None` removes, the `--stats` counters, and the CLI's exit codes and JSON record.

## Prior art

Retrying a non-idempotent request is usually caught at runtime, if at all —
[tracelint](https://github.com/tideworks/tracelint) diffs repeated HTTP calls in a request
trace. This is the static half: no traffic, no instrumentation, and it finds the bug before
the first call.
