"""Each case is the real shape of a provider client, kept to the lines that decide the answer."""

from __future__ import annotations

import textwrap

import pytest

from retry_audit import catches, core, scan_source, stats_source


def found(source: str) -> list[str]:
    return [f.escaped for f in scan_source(textwrap.dedent(source))]


def one(source: str):
    findings = scan_source(textwrap.dedent(source))
    assert len(findings) == 1, [str(f) for f in findings]
    return findings[0]


def test_content_type_error_is_not_a_value_error() -> None:
    """The whole rule hangs on this: a guard on ValueError does not cover a wrong Content-Type."""
    assert catches("ValueError", "json.JSONDecodeError")
    assert not catches("ValueError", "aiohttp.ContentTypeError")
    assert catches("aiohttp.ClientError", "aiohttp.ContentTypeError")
    assert catches("Exception", "aiohttp.ContentTypeError")
    assert catches("aiohttp.ClientConnectionError", "aiohttp.ServerDisconnectedError")
    assert not catches("aiohttp.ClientConnectionError", "aiohttp.ContentTypeError")


def test_transport_handler_catches_the_decode_error() -> None:
    """Anam / D-ID: sleep and post again for anything an aiohttp call can raise."""
    finding = one(
        """
        async def _post(self, url, payload):
            for attempt in range(self._conn_options.max_retry + 1):
                try:
                    async with self._session.post(url, json=payload) as response:
                        return await response.json()
                except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                    if attempt >= self._conn_options.max_retry:
                        raise APIConnectionError("failed") from e
                    await asyncio.sleep(self._conn_options.retry_interval)
        """
    )
    assert finding.escaped == "aiohttp.ContentTypeError"
    assert finding.caught == ("aiohttp.ClientError", "asyncio.TimeoutError")
    assert finding.verb == "post"
    assert finding.decode == "json"


def test_broad_except_retries_too() -> None:
    """Keyframe / LemonSlice: `except Exception` logs and keeps going."""
    assert found(
        """
        async def _post(self, url, payload):
            for i in range(self._conn_options.max_retry + 1):
                try:
                    async with self._session.post(url, json=payload) as response:
                        return await response.json()
                except Exception as e:
                    logger.exception("failed")
                    if i < self._conn_options.max_retry:
                        await asyncio.sleep(self._conn_options.retry_interval)
        """
    ) == ["aiohttp.ContentTypeError", "json.JSONDecodeError"]


def test_value_error_guard_leaves_the_other_shape() -> None:
    """Tavus: the named guard works, and the unnamed one still falls to the transport handler."""
    finding = one(
        """
        async def _post(self, url, payload):
            for attempt in range(max_retry + 1):
                try:
                    async with self._session.post(url, json=payload) as response:
                        try:
                            return await response.json()
                        except ValueError as e:
                            raise APIConnectionError("invalid", retryable=False) from e
                except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                    await asyncio.sleep(interval)
        """
    )
    assert finding.escaped == "aiohttp.ContentTypeError"


def test_guarded_decode_is_not_reported() -> None:
    """The shape the fix produces: nothing reaches a retrying clause."""
    assert (
        found(
            """
        async def _post(self, url, payload):
            for attempt in range(max_retry + 1):
                try:
                    async with self._session.post(url, json=payload) as response:
                        try:
                            return await response.json()
                        except (ValueError, aiohttp.ContentTypeError) as e:
                            raise APIConnectionError("invalid", retryable=False) from e
                except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                    await asyncio.sleep(interval)
        """
        )
        == []
    )


def test_body_never_read_is_not_reported() -> None:
    """Bey / TruGen / Bithuman: a 2xx is returned without decoding anything."""
    assert (
        found(
            """
        async def _start(self, url, payload):
            for attempt in range(max_retry + 1):
                try:
                    async with self._session.post(url, json=payload) as response:
                        if not response.ok:
                            raise APIStatusError("err", status_code=response.status)
                        return
                except APIStatusError as e:
                    if not e.retryable:
                        raise
                    await asyncio.sleep(interval)
        """
        )
        == []
    )


def test_error_body_read_does_not_imply_a_success_decode() -> None:
    """Simli: `text()` in the failure branch, parsed by the caller outside the loop."""
    assert (
        found(
            """
        async def _call(self, url, payload):
            for attempt in range(max_retry + 1):
                try:
                    async with self._session.post(url, json=payload) as response:
                        body = await response.text()
                        if not response.ok:
                            raise APIStatusError("err", status_code=response.status)
                        return body
                except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                    await asyncio.sleep(interval)
        """
        )
        == []
    )


def test_clause_that_always_raises_is_not_a_retry() -> None:
    assert (
        found(
            """
        async def _post(self, url, payload):
            for attempt in range(max_retry + 1):
                try:
                    async with self._session.post(url, json=payload) as response:
                        return json.loads(await response.text())
                except ValueError:
                    raise APIConnectionError("invalid", retryable=False)
        """
        )
        == []
    )


@pytest.mark.parametrize("method", ["get", "get_task", "delete"])
def test_idempotent_verbs_are_left_alone(method: str) -> None:
    assert (
        found(
            f"""
        async def _poll(self, url):
            for attempt in range(max_retry + 1):
                try:
                    async with self._session.{method}(url) as response:
                        return await response.json()
                except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                    await asyncio.sleep(interval)
        """
        )
        == []
    )


def test_patch_is_a_side_effect() -> None:
    assert (
        found(
            """
        async def _update(self, url, payload):
            for attempt in range(max_retry + 1):
                try:
                    async with self._session.patch(url, json=payload) as response:
                        return await response.json()
                except Exception as e:
                    await asyncio.sleep(interval)
        """
        )
        != []
    )


def test_mock_patch_is_not_an_http_patch() -> None:
    """54 of pip's 55 `.patch(` sites are `mock.patch`, which sends nothing."""
    assert (
        found(
            """
        import unittest.mock

        async def _apply(response):
            for attempt in range(max_retry + 1):
                try:
                    with unittest.mock.patch("clock"):
                        return await response.json()
                except Exception as e:
                    await asyncio.sleep(interval)
        """
        )
        == []
    )
    assert (
        found(
            """
        from unittest import mock

        async def _apply(response):
            for attempt in range(max_retry + 1):
                try:
                    with mock.patch("client.timeout"):
                        return await response.json()
                except Exception as e:
                    await asyncio.sleep(interval)
        """
        )
        == []
    )


def test_bare_patch_imported_from_mock_is_not_an_http_patch() -> None:
    assert (
        found(
            """
        import json
        from unittest.mock import patch

        def _apply(body):
            for attempt in range(max_retry + 1):
                try:
                    with patch("time.sleep"):
                        return json.loads(body)
                except Exception as e:
                    time.sleep(interval)
        """
        )
        == []
    )


def test_real_patch_survives_a_mock_import_in_the_same_file() -> None:
    """The exclusion keys on the receiver, so a client PATCH in a test-shaped file is still sent."""
    assert (
        found(
            """
        from unittest import mock

        async def _update(self, url, payload):
            for attempt in range(max_retry + 1):
                try:
                    async with self._session.patch(url, json=payload) as response:
                        return await response.json()
                except Exception as e:
                    await asyncio.sleep(interval)
        """
        )
        != []
    )


def test_sync_json_is_not_an_aiohttp_content_type_failure() -> None:
    """httpx parses the body synchronously, so its failures are the ValueError family only."""
    assert found(
        """
        import httpx

        async def _poll(client):
            for attempt in range(max_retry + 1):
                try:
                    response = client.post(url, data=payload)
                    return response.json()
                except Exception as e:
                    await asyncio.sleep(interval)
        """
    ) == ["json.JSONDecodeError"]


def test_requests_wraps_a_decode_failure_in_its_own_error() -> None:
    """A transport handler for requests also eats a body it could not parse."""
    finding = one(
        """
        import requests

        def _post(url, payload):
            for attempt in range(max_retry + 1):
                try:
                    return requests.post(url, json=payload).json()
                except requests.RequestException:
                    time.sleep(interval)
        """
    )
    assert finding.escaped == "requests.JSONDecodeError"
    assert finding.caught == ("requests.RequestException",)
    assert finding.decode == "json"


def test_bail_that_catches_the_decode_error_is_not_a_retry() -> None:
    """Ultravox: the clause is broad, but a non-connection failure breaks out of the loop."""
    assert (
        found(
            """
        async def _main_task(self):
            while not self._msg_ch.closed:
                try:
                    async with self._session.post(create_call_url, json=payload) as resp:
                        return await resp.json()
                except Exception as e:
                    is_recoverable = False
                    if isinstance(e, (aiohttp.ClientConnectionError, asyncio.TimeoutError)):
                        is_recoverable = True
                    if not is_recoverable or self._msg_ch.closed:
                        break
                    await asyncio.sleep(1.0)
        """
        )
        == []
    )


def test_bail_the_decode_error_slips_past_is_still_a_retry() -> None:
    """Same clause, but `ClientError` covers the content-type failure, so it sleeps."""
    assert found(
        """
        async def _main_task(self):
            while not self._msg_ch.closed:
                try:
                    async with self._session.post(create_call_url, json=payload) as resp:
                        return await resp.json()
                except Exception as e:
                    is_recoverable = False
                    if isinstance(e, (aiohttp.ClientError, asyncio.TimeoutError)):
                        is_recoverable = True
                    if not is_recoverable:
                        break
                    await asyncio.sleep(1.0)
        """
    ) == ["aiohttp.ContentTypeError"]


def test_bail_guarded_on_an_unmodelled_type_is_still_a_retry() -> None:
    """LemonSlice / Keyframe: the non-retryable bail only ever covers the provider's own error."""
    assert found(
        """
        async def _post(self, url, payload):
            for i in range(max_retry + 1):
                try:
                    async with self._session.post(url, json=payload) as response:
                        return await response.json()
                except Exception as e:
                    if isinstance(e, APIStatusError) and not e.retryable:
                        raise
                    logger.exception("failed")
                    if i < max_retry:
                        await asyncio.sleep(interval)
        """
    ) == ["aiohttp.ContentTypeError", "json.JSONDecodeError"]


def test_bail_guarded_on_an_otherwise_type_is_still_a_retry() -> None:
    """A `break` for timeouts does not cover a wrong Content-Type."""
    finding = one(
        """
        async def _post(self, url, payload):
            for attempt in range(max_retry + 1):
                try:
                    async with self._session.post(url, json=payload) as response:
                        return await response.json()
                except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                    if isinstance(e, asyncio.TimeoutError):
                        break
                    await asyncio.sleep(interval)
        """
    )
    assert finding.escaped == "aiohttp.ContentTypeError"


def test_loop_without_retry_shape_is_not_reported() -> None:
    """One attempt per call: a decode error there cannot duplicate anything."""

    assert (
        found(
            """
        async def _post(self, url, payload):
            for page in range(count):
                async with self._session.post(url, json=payload) as response:
                    await response.json()
        """
        )
        == []
    )


def test_nested_def_is_not_attributed_to_the_loop() -> None:
    assert (
        found(
            """
        async def _post(self, url, payload):
            for attempt in range(max_retry + 1):
                async def parse():
                    return json.loads(await self._session.post(url).json())
                await asyncio.sleep(interval)
        """
        )
        == []
    )


def test_line_comment_marks_an_intentionally_idempotent_post() -> None:
    assert (
        found(
            """
        async def _post(self, url, payload):
            for attempt in range(max_retry + 1):
                try:
                    async with self._session.post(url, json=payload) as response:  # retry-audit: idempotent
                        return await response.json()
                except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                    await asyncio.sleep(interval)
        """
        )
        == []
    )


def test_a_bare_retry_decorator_re_runs_the_post() -> None:
    """tenacity's default retries on every exception, including a body it could not parse."""
    finding = one(
        """
        import httpx
        from tenacity import retry

        @retry
        def _create(client, url, payload):
            response = client.post(url, json=payload)
            return response.json()
        """
    )
    assert finding.clause == "@retry"
    assert finding.escaped == "json.JSONDecodeError"
    assert finding.call_line == 7
    assert finding.handler_line == 5


def test_a_retry_decorator_on_a_narrower_type_is_not_a_retry() -> None:
    assert (
        found(
            """
        import aiohttp
        from tenacity import retry, retry_if_exception_type

        @retry(retry=retry_if_exception_type((aiohttp.ClientConnectionError,)), reraise=True)
        async def _create(session, url, payload):
            async with session.post(url, json=payload) as response:
                return await response.json()
        """
        )
        == []
    )


def test_backoff_list_of_types_re_runs_the_post() -> None:
    finding = one(
        """
        import backoff, httpx

        @backoff.on_exception(backoff.expo, ValueError, max_tries=3)
        def _create(client, url, payload):
            return client.post(url, json=payload).json()
    """
    )
    assert finding.clause == "@backoff.on_exception"
    assert finding.verb == "post"


def test_retry_decorator_on_a_get_is_not_reported() -> None:
    assert (
        found(
            """
        import httpx
        from tenacity import retry

        @retry
        def _poll(client, url):
            return client.get(url).json()
        """
        )
        == []
    )


def test_message_names_the_line_to_fix() -> None:
    source = """
        async def _post(self, url, payload):
            for attempt in range(max_retry + 1):
                try:
                    async with self._session.post(url, json=payload) as response:
                        return await response.json()
                except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                    await asyncio.sleep(interval)
    """
    finding = one(source)
    assert finding.call_line == 5
    assert str(finding).startswith("<string>:5: _post: ")
    assert finding.message == (
        "POST at line 5 is sent again when `json()` raises aiohttp.ContentTypeError, retried by "
        "`except aiohttp.ClientError, asyncio.TimeoutError` at line 7"
    )


MOCK_LOOP = """
from unittest import mock

async def _apply(self, response):
    for attempt in range(max_retry + 1):
        try:
            with mock.patch("client.timeout"):
                return await response.json()
        except Exception as e:
            await asyncio.sleep(interval)
"""


def test_stats_separates_a_mock_patcher_from_an_http_patch() -> None:
    """The published tables are the tool's own counts now, so these have to be exact."""
    stats = stats_source(MOCK_LOOP)
    assert (stats.files, stats.loops, stats.mock_patches, stats.patches, stats.findings) == (
        1,
        1,
        1,
        0,
        0,
    )


def test_stats_counts_an_unparsable_file_instead_of_failing_the_tree() -> None:
    stats = stats_source("def broken(:")
    assert (stats.files, stats.unparsed) == (0, 1)


READ_LOOP = """
import aiohttp


async def create(session):
    for _ in range(3):
        try:
            resp = await session.post(URL, json=body)
            return await resp.{method}()
        except aiohttp.ClientError:
            await asyncio.sleep(1)
"""


def test_only_json_is_modelled_as_a_body_read() -> None:
    """Scope says a truncated `.text()` is invisible here; that sentence is this test.

    `aiohttp.ClientPayloadError` is a `ClientError`, so the clause below does catch a body
    that stops arriving -- but the pass only knows the `.json()` spelling can fail at all, so
    the re-post goes unreported. Five livekit plugin sites sit behind this line.
    """
    assert found(READ_LOOP.format(method="text")) == []
    assert found(READ_LOOP.format(method="read")) == []
    assert found(READ_LOOP.format(method="json")) == ["aiohttp.ContentTypeError"]


def test_payload_error_is_not_an_escape_of_a_json_read() -> None:
    """The other half of the same gap: widening the raise set, not the read spellings."""
    assert "aiohttp.ClientPayloadError" not in core.ASYNC_JSON_RAISES
    assert catches("aiohttp.ClientError", "aiohttp.ClientPayloadError")


CT_LOOP = """
import aiohttp


async def create(session):
    for _ in range(3):
        try:
            resp = await session.post(URL, json=body)
            return await resp.{call}
        except aiohttp.ClientError:
            await asyncio.sleep(1)
"""


def test_content_type_none_drops_only_the_mimetype_error() -> None:
    """`ClientResponse.json` guards its mimetype check with `if content_type:`, so a literal
    `None` removes `ContentTypeError` and nothing else.

    That spelling is how openai-agents reads the Cloudflare sandbox replies; reporting the
    mimetype error there turns a deliberate opt-out into a finding, which is why the pass
    reads the keyword instead of the method name alone.
    """
    assert found(CT_LOOP.format(call="json()")) == ["aiohttp.ContentTypeError"]
    assert found(CT_LOOP.format(call="json(loads=json.loads)")) == ["aiohttp.ContentTypeError"]
    assert found(CT_LOOP.format(call="json(content_type=None)")) == []
    assert found(CT_LOOP.format(call="json(content_type='')")) == []
