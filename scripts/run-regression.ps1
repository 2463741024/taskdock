#Requires -Version 5.1
[CmdletBinding(DefaultParameterSetName = 'Full')]
param(
    [Parameter(Mandatory, ParameterSetName = 'Target')]
    [ValidateNotNullOrEmpty()]
    [string]$Target,

    [Parameter(Mandatory, ParameterSetName = 'LastFailed')]
    [switch]$LastFailed
)

# Keep this script ASCII for Windows PowerShell 5.1; JSON carries Unicode to the console.
$runner = @'
import json
import os
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path


def brief(text, limit=220):
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 3] + "..."


def run():
    started = time.monotonic()
    mode, *targets = sys.argv[1:]
    work = Path(".tmp")
    work.mkdir(exist_ok=True)
    log_path = work / "regression-latest.log"
    baseline = work / "last-failures.txt"
    previous = set(baseline.read_text(encoding="utf-8-sig").splitlines()) if baseline.exists() else set()
    passed, skipped, failures = set(), set(), {}
    problems = []
    code = 1

    with log_path.open("wb") as log, os.fdopen(os.dup(1), "w", encoding="ascii") as summary:
        os.dup2(log.fileno(), 1)
        os.dup2(log.fileno(), 2)
        try:
            import pytest

            class Reports:
                def pytest_sessionstart(self, session):
                    self.cached = session.config.cache.get("cache/lastfailed", {})

                def pytest_collection_finish(self, session):
                    if mode == "LastFailed":
                        # --lf falls back to all items if its cached node IDs no longer match.
                        selected = [item for item in session.items if item.nodeid in self.cached
                                    or item.nodeid.split("::", 1)[0] in self.cached]
                        selected_ids = {item.nodeid for item in selected}
                        removed = [item for item in session.items if item.nodeid not in selected_ids]
                        if removed:
                            session.items[:] = selected
                            session.config.hook.pytest_deselected(items=removed)

                def pytest_runtest_logreport(self, report):
                    if report.failed:
                        failures.setdefault(report.nodeid, []).append(report.longreprtext)
                    elif report.skipped:
                        skipped.add(report.nodeid)
                    elif report.when == "call":
                        passed.add(report.nodeid)

                def pytest_collectreport(self, report):
                    if report.failed:
                        failures.setdefault(report.nodeid, []).append(report.longreprtext)

            args = ["-q", "-s", "--tb=short", "--color=no", "--rootdir=.", "--ignore=tests/output",
                    "-o", "cache_dir=.tmp/pytest-cache"]
            if mode == "LastFailed":
                args += ["--lf", "--last-failed-no-failures=none"]
            args += ["--", *(targets or ["tests"])]
            print("pytest:", subprocess.list2cmdline(args))
            code = int(pytest.main(args, plugins=[Reports()]))
            if mode == "LastFailed" and code == pytest.ExitCode.NO_TESTS_COLLECTED:
                code = 0
            elif code and not failures:
                problems.append(f"pytest exit {code}")

            if mode == "Full" and code == 0:
                with tempfile.TemporaryDirectory(prefix="regression-", dir=work) as temp:
                    checks = [
                        ("app entry point", ["project/app.py", "--help"]),
                        ("candidate package", ["project/scripts/build_redeploy_candidate.py",
                                               str(Path(temp) / "candidate.tar.gz")]),
                        ("publish consistency", ["project/scripts/check_publish_repo.py"]),
                    ]
                    for label, arguments in checks:
                        command = [sys.executable, "-X", "utf8", "-B", *arguments]
                        print("\n>", subprocess.list2cmdline(command))
                        result = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT)
                        if result.returncode:
                            problems.append(f"{label} exit {result.returncode}")
                            code = 1
        except ModuleNotFoundError as error:
            traceback.print_exc()
            problems.append(f"Missing Python module: {error.name}")
            code = 1
        except Exception:
            traceback.print_exc()
            problems.append("Regression runner error")
            code = 1

        failed = set(failures)
        passed -= skipped | failed
        skipped -= failed
        repaired, new, recurring = previous & passed, failed - previous, failed & previous
        remaining = (previous - repaired) | failed if code else set()
        baseline.write_text("".join(f"{node}\n" for node in sorted(remaining)), encoding="utf-8")

        status = "FAIL" if code else "PASS"
        lines = [
            f"{status} | passed {len(passed)} | failed {len(failed)} | skipped {len(skipped)}"
            f" | {time.monotonic() - started:.2f}s",
            f"Log: {log_path.resolve()}",
            f"Delta | \u5df2\u4fee\u590d {len(repaired)} | \u65b0\u589e\u5931\u8d25 {len(new)}"
            f" | \u4ecd\u5931\u8d25 {len(recurring)}",
        ]
        if repaired:
            lines.append("  " + brief(", ".join(sorted(repaired))))
        lines.extend(problems)
        for node in sorted(failures):
            parts = [" | ".join(trace.splitlines()[-3:]) for trace in failures[node]]
            category = "\u65b0\u589e\u5931\u8d25" if node in new else "\u4ecd\u5931\u8d25"
            lines.append(f"  {category} {brief(node)}: {brief(' | '.join(parts))}")
        print(json.dumps(lines), file=summary)
    return code


sys.exit(run())
'@

$arguments = @($PSCmdlet.ParameterSetName)
if ($PSCmdlet.ParameterSetName -eq 'Target') {
    $arguments += $Target
}

$projectRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $projectRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    $python = 'python'
}

Push-Location -LiteralPath $projectRoot
try {
    $result = $runner | & $python -X utf8 -u -B - @arguments
    $code = $LASTEXITCODE
    if ($result) {
        ConvertFrom-Json -InputObject $result | Write-Output
    }
    else {
        Write-Output 'FAIL | Regression runner did not return a summary'
        if (-not $code) { $code = 1 }
    }
}
finally {
    Pop-Location
}
exit $code
