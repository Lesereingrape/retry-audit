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
caught by the retrying `except aiohttp.ClientError, asyncio.TimeoutError` at line 6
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

## Scope

Static, single-function: it cannot know that a provider deduplicates by `client_request_id`,
that an endpoint is documented as safe to repeat, or that a payload is generated per attempt
so the second request is a different resource. Every finding is a question about a specific
line, not a verdict. `httpx` and `requests` clients are modelled; sync `urllib3`, `gcloud`,
and queue consumers are not.

## Tests

```bash
pytest
```

28 tests: each of the shapes above as a reduced client, the `catches()` subtype rules they
depend on, and the CLI's exit codes and JSON record.

## Prior art

Retrying a non-idempotent request is usually caught at runtime, if at all —
[tracelint](https://github.com/tideworks/tracelint) diffs repeated HTTP calls in a request
trace. This is the static half: no traffic, no instrumentation, and it finds the bug before
the first call.
