import json

import pytest

from retry_audit.cli import main

BAD = """
import aiohttp, asyncio

async def _post(self, url, payload):
    for attempt in range(max_retry + 1):
        try:
            async with self._session.post(url, json=payload) as response:
                return await response.json()
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            await asyncio.sleep(interval)
"""

CLEAN = """
import aiohttp, asyncio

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


@pytest.fixture
def target(tmp_path):
    def write(source: str) -> str:
        module = tmp_path / "client.py"
        module.write_text(source.lstrip("\n"), encoding="utf-8")
        return str(tmp_path)

    return write


def test_findings_go_to_stdout_and_exit_one(target, capsys) -> None:
    assert main([target(BAD)]) == 1
    out, err = capsys.readouterr()
    assert "client.py:6: _post:" in out.replace("\\", "/")
    assert "1 finding in 1 file" in err


def test_clean_tree_exits_zero(target, capsys) -> None:
    assert main([target(CLEAN)]) == 0
    out, err = capsys.readouterr()
    assert out == ""
    assert "0 findings in 0 files" in err


def test_quiet_prints_only_the_exit_code(target, capsys) -> None:
    assert main(["--quiet", target(BAD)]) == 1
    assert capsys.readouterr().out == ""


def test_unknown_option_is_an_error_not_a_silent_scan(capsys) -> None:
    assert main(["--jsonn", "/nonexistent"]) == 2
    assert "unknown option --jsonn" in capsys.readouterr().err


def test_help_exits_zero(capsys) -> None:
    assert main(["--help"]) == 0
    assert "usage: retry-audit" in capsys.readouterr().out


def test_json_carries_the_clause_and_the_type_that_reached_it(target, capsys) -> None:
    assert main(["--json", "--quiet", target(BAD)]) == 1
    record = json.loads(capsys.readouterr().out)[0]
    assert record["escaped"] == "aiohttp.ContentTypeError"
    assert record["call_line"] == 6
    assert record["handler_line"] == 8
    assert record["caught"] == ["aiohttp.ClientError", "asyncio.TimeoutError"]


MOCKED = """
import unittest.mock

async def _apply(response):
    for attempt in range(max_retry + 1):
        try:
            with unittest.mock.patch("clock"):
                return await response.json()
        except Exception as e:
            await asyncio.sleep(interval)
"""


def test_stats_prints_what_the_pass_saw_instead_of_findings(target, capsys) -> None:
    assert main(["--stats", target(MOCKED)]) == 0
    out, err = capsys.readouterr()
    assert err == ""
    assert (
        "files=1 unparsed=0 retry_loops=1 retry_decorators=0 post=0 patch=0 "
        "mock_patch=1 findings=0" in out
    )


def test_stats_json_uses_the_field_names(capsys, tmp_path) -> None:
    (tmp_path / "client.py").write_text(BAD.lstrip(chr(10)), encoding="utf-8")
    assert main(["--stats", "--json", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "files": 1,
        "unparsed": 0,
        "loops": 1,
        "decorators": 0,
        "posts": 1,
        "patches": 0,
        "mock_patches": 0,
        "findings": 1,
    }
