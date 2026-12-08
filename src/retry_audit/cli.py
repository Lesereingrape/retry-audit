import json
import sys

from .core import collect_stats, scan_paths

USAGE = """usage: retry-audit [-j|--json] [-q|--quiet] [--stats] PATH [PATH...]

Report retry loops that send a POST/PATCH again after the server accepted it because
reading the response failed. Exit code 1 when anything is found.

  --json   print findings as a JSON array on stdout
  -q, --quiet  print nothing, only set the exit code
  -j, --json   print findings as a JSON array on stdout
  --stats  print what the pass saw (files, retry loops, request sites) instead of findings
"""

_OPTIONS = {"-h", "--help", "-j", "--json", "-q", "--quiet", "--stats"}


def _count(value: int, noun: str) -> str:
    return f"{value} {noun}" + ("" if value == 1 else "s")


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if "-h" in args or "--help" in args:
        print(USAGE)
        return 0
    unknown = [a for a in args if a.startswith("-") and a not in _OPTIONS]
    if unknown:
        print(USAGE, file=sys.stderr)
        print(f"retry-audit: unknown option {unknown[0]}", file=sys.stderr)
        return 2
    as_json = "--json" in args or "-j" in args
    quiet = "--quiet" in args or "-q" in args
    paths = [a for a in args if not a.startswith("-")] or ["."]
    if "--stats" in args:
        stats = collect_stats(paths)
        if as_json:
            json.dump(stats.as_dict(), sys.stdout, indent=1, sort_keys=True)
            print()
        elif not quiet:
            label = paths[0] if len(paths) == 1 else f"{len(paths)} paths"
            print(f"{label}: {stats}")
        return 0
    findings = scan_paths(paths)

    if as_json:
        json.dump(
            [
                {
                    "file": f.file,
                    "func": f.func,
                    "call_line": f.call_line,
                    "verb": f.verb,
                    "decode": f.decode,
                    "handler_line": f.handler_line,
                    "caught": list(f.caught),
                    "escaped": f.escaped,
                }
                for f in findings
            ],
            sys.stdout,
            indent=1,
            sort_keys=True,
        )
        print()
    else:
        if not quiet:
            for f in findings:
                print(f)
    if not quiet:
        files = len({f.file for f in findings})
        print(f"{_count(len(findings), 'finding')} in {_count(files, 'file')}", file=sys.stderr)
    return 1 if findings else 0
