"""Tests for `wave_delivery.verify_run` — the machine-verification executor
(epic: machine-executed verification and dispatch observability, task
T1-executor) — and for `wddctl verify record --task T --run`, the CLI/review
wiring on top of it (task T3-task-verify). Covers `execute()`'s
observed-evidence contract (spec AC-1, AC-4, AC-5, AC-9) and
`reserve_numbered_path()`'s O_EXCL reservation, then the T3 surface: the
single admission-snapshot read, dirty/absent-worktree and empty-command
refusals, the `--run` vs `--status`/`--command` post-parse conflict, the
recorded evidence shape (execution/telemetry/logSha256/results), AC-10's
gate-inertness, and a digest-stability pin left by the merged-foundations
review. Also covers `wddctl finalize verify record --run` (task
T4-final-verify, spec AC-6): the scope-level counterpart -- the resolved
epic head checked out in a dedicated integration worktree (never the
operator's own checkout), global-then-deliverable command ordering, the
`--results` conflict, and the legacy-scope refusal.

Local helpers only (no cross-file imports between test modules, per the
phase-6a/6b test conventions -- see tests/test_execution_surfaces.py).
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path
from typing import Any

import wave_delivery.cli as cli_module
from wave_delivery.cli import main
from wave_delivery.config import (
    default_config,
    effective_config_digest,
    load_config,
    load_layers,
    save_config,
)
from wave_delivery.engine import task_gate
from wave_delivery.errors import ValidationError
from wave_delivery.finalize import finalize_next_actions, finalize_status
from wave_delivery.git import integration_worktree_path
from wave_delivery.schema import derived_phase
from wave_delivery.store import StateStore
from wave_delivery.verify_run import execute, reserve_numbered_path


class ExecuteEmptyCommandListTests(unittest.TestCase):
    def test_empty_command_list_refuses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "verify-1.log"
            with self.assertRaises(ValidationError):
                execute([], cwd=tmp, timeout_seconds=5, log_path=log_path)
            # Refusal happens before anything executes: no log file materializes.
            self.assertFalse(log_path.exists())


class ExecuteHappyPathTests(unittest.TestCase):
    def test_single_passing_command_shape_and_log_hash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = reserve_numbered_path(Path(tmp), "verify-task-", ".log")
            result = execute(
                ["echo hello"], cwd=tmp, timeout_seconds=5, log_path=log_path
            )
            self.assertEqual(list(result.keys()), ["results", "logSha256"])
            self.assertEqual(len(result["results"]), 1)
            entry = result["results"][0]
            self.assertEqual(entry["command"], "echo hello")
            self.assertEqual(entry["status"], "passed")
            self.assertEqual(entry["exitCode"], 0)
            self.assertIsInstance(entry["durationMs"], int)
            self.assertGreaterEqual(entry["durationMs"], 0)
            self.assertEqual(entry["outputSha256"], hashlib.sha256(b"hello\n").hexdigest())
            self.assertEqual(entry["tail"], "hello\n")
            # No fabricated fields on a plain passing entry.
            self.assertEqual(
                set(entry.keys()),
                {"command", "status", "exitCode", "durationMs", "outputSha256", "tail"},
            )
            # logSha256 is over the actual log file bytes on disk.
            self.assertEqual(
                result["logSha256"], hashlib.sha256(log_path.read_bytes()).hexdigest()
            )
            self.assertIn(b"hello", log_path.read_bytes())

    def test_merged_stdout_and_stderr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "verify.log"
            result = execute(
                ["echo out; echo err >&2"], cwd=tmp, timeout_seconds=5, log_path=log_path
            )
            entry = result["results"][0]
            self.assertEqual(entry["status"], "passed")
            self.assertIn("out", entry["tail"])
            self.assertIn("err", entry["tail"])

    def test_runs_in_given_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "marker.txt"
            marker.write_text("present\n", encoding="utf-8")
            log_path = Path(tmp) / "verify.log"
            result = execute(
                ["cat marker.txt"], cwd=tmp, timeout_seconds=5, log_path=log_path
            )
            entry = result["results"][0]
            self.assertEqual(entry["status"], "passed")
            self.assertEqual(entry["tail"], "present\n")


class ExecuteSkippedShapeTests(unittest.TestCase):
    def test_first_failure_stops_sequence_and_skips_have_no_other_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "verify.log"
            result = execute(
                ["echo one", "exit 1", "echo three", "echo four"],
                cwd=tmp,
                timeout_seconds=5,
                log_path=log_path,
            )
            results = result["results"]
            self.assertEqual(len(results), 4)
            self.assertEqual(results[0]["status"], "passed")
            self.assertEqual(results[1]["status"], "failed")
            self.assertEqual(results[1]["exitCode"], 1)
            self.assertEqual(results[2], {"command": "echo three", "status": "skipped"})
            self.assertEqual(results[3], {"command": "echo four", "status": "skipped"})


class ExecuteTimeoutShapeTests(unittest.TestCase):
    def test_timeout_entry_shape_and_sequence_stop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "verify.log"
            result = execute(
                ["sleep 5", "echo never"],
                cwd=tmp,
                timeout_seconds=1,
                log_path=log_path,
            )
            results = result["results"]
            self.assertEqual(len(results), 2)
            timed_out_entry = results[0]
            self.assertEqual(timed_out_entry["command"], "sleep 5")
            self.assertEqual(timed_out_entry["status"], "failed")
            self.assertIsNone(timed_out_entry["exitCode"])
            self.assertTrue(timed_out_entry["timedOut"])
            # Capture fields are still present alongside timedOut.
            self.assertIn("durationMs", timed_out_entry)
            self.assertIn("outputSha256", timed_out_entry)
            self.assertIn("tail", timed_out_entry)
            self.assertEqual(results[1], {"command": "echo never", "status": "skipped"})


def _process_is_dead(pid: int) -> bool:
    """True once `pid` is gone or lingering only as an unreaped zombie.

    A killed grandchild is reparented away from our process (its parent,
    `sh`, died with it), so nothing in this test tree ever calls `wait()`
    on it -- some ancestor (PID 1, or a subreaper) reaps it on its own
    schedule, and that schedule is not something this test controls or
    can assume is slow: on a system with a prompt subreaper (systemd,
    tini, s6, and most container inits, including the one this sandbox
    runs under -- empirically confirmed: `/proc/<pid>/status` is already
    gone on the very first check after every observed group kill here,
    never caught mid-zombie) the grandchild can be fully reaped before
    this test ever gets a chance to look. `FileNotFoundError` -- the pid
    absent from the process table entirely -- is therefore at least as
    strong evidence of "no longer running" as an observed zombie line;
    there is no code path by which a pid we captured as running moments
    ago (via `$!`) reappears as a *different*, still-alive process inside
    this single test's lifetime. So both branches -- zombie or vanished --
    are treated as dead here.

    This check is deliberately Linux-only (the caller below is gated with
    `skipUnless`): on a platform without `/proc` at all, this would report
    "dead" on the very first call regardless of whether the kill has had
    any chance to take effect yet, which is a genuinely vacuous oracle --
    a different failure mode than the reap-timing question above, and the
    one the platform gate exists to rule out.
    """
    try:
        with open(f"/proc/{pid}/status", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("State:"):
                    return "zombie" in line.lower()
        return False
    except FileNotFoundError:
        return True


@unittest.skipUnless(
    sys.platform.startswith("linux"),
    "child-survivor oracle reads /proc/<pid>/status, which is Linux-only",
)
class ExecuteChildSurvivorTests(unittest.TestCase):
    def test_backgrounded_grandchild_is_killed_with_the_group(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pidfile = Path(tmp) / "child.pid"
            log_path = Path(tmp) / "verify.log"
            command = f"sleep 60 & echo $! > {pidfile}; wait"
            started = time.monotonic()
            execute([command], cwd=tmp, timeout_seconds=1, log_path=log_path)
            elapsed = time.monotonic() - started
            # Must return promptly (well under the child's 60s sleep), proving
            # the group was killed rather than waited out.
            self.assertLess(elapsed, 10)
            child_pid = int(pidfile.read_text(encoding="utf-8").strip())
            deadline = time.monotonic() + 2.0
            while not _process_is_dead(child_pid) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(
                _process_is_dead(child_pid),
                f"child pid {child_pid} is still running after group kill",
            )


class ExecuteNaturalExitPipeHolderTests(unittest.TestCase):
    def test_deadline_enforced_when_child_exits_but_grandchild_holds_pipe(self) -> None:
        """Regression test for the probe: `sleep 20 & exit 0` with a 1s
        timeout used to return after the full 20s with status "passed".

        Unlike `ExecuteChildSurvivorTests` (where `sh` blocks on `wait` and
        so never exits on its own before the group kill), here `sh`
        backgrounds the sleep and exits immediately -- `process.poll()` on
        the direct child goes non-None almost at once, while the
        grandchild still holds the write end of the stdout pipe open. The
        old code treated the direct child's exit as proof the pipe was
        fully drained and fell into an unbounded blocking read; the fix
        keeps waiting on EOF-or-deadline and only trusts the pipe is done
        once every holder -- including the grandchild -- is confirmed dead
        via a group kill.
        """
        with tempfile.TemporaryDirectory() as tmp:
            pidfile = Path(tmp) / "child.pid"
            log_path = Path(tmp) / "verify.log"
            command = f"sleep 20 & echo $! > {pidfile}; exit 0"
            started = time.monotonic()
            result = execute([command], cwd=tmp, timeout_seconds=1, log_path=log_path)
            elapsed = time.monotonic() - started
            self.assertLess(
                elapsed,
                3,
                "execute() must enforce the deadline instead of waiting out "
                "the backgrounded grandchild",
            )
            entry = result["results"][0]
            self.assertEqual(entry["status"], "failed")
            self.assertNotEqual(entry["status"], "passed")
            self.assertTrue(entry.get("timedOut"))
            if sys.platform.startswith("linux"):
                child_pid = int(pidfile.read_text(encoding="utf-8").strip())
                deadline = time.monotonic() + 2.0
                while not _process_is_dead(child_pid) and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(
                    _process_is_dead(child_pid),
                    f"grandchild pid {child_pid} is still running after the "
                    "deadline-triggered group kill",
                )


@unittest.skipUnless(
    sys.platform.startswith("linux"),
    "child-survivor oracle reads /proc/<pid>/status, which is Linux-only",
)
class ExecuteSigtermImmuneGrandchildTests(unittest.TestCase):
    def test_deadline_enforced_past_a_sigterm_ignoring_grandchild(self) -> None:
        """Regression test for the review finding: `_kill_process_group`
        used to decide whether to escalate to SIGKILL by calling
        `process.wait()` on the DIRECT child only. When that direct child
        (the outer `sh`) has already exited -- as here, where it
        backgrounds the grandchild and exits immediately -- that wait()
        returned instantly and looked like "handled", so the SIGKILL
        escalation never ran. A grandchild that ignores SIGTERM (`trap ''
        TERM`) then held the pipe open forever, and the post-timeout
        drain blocked for as long as it lived (its full 30s sleep here).
        The fix always escalates to SIGKILL once the grace window elapses,
        regardless of the direct child's own exit status.
        """
        with tempfile.TemporaryDirectory() as tmp:
            pidfile = Path(tmp) / "child.pid"
            log_path = Path(tmp) / "verify.log"
            command = (
                f"sh -c 'trap \"\" TERM; echo $$ > {pidfile}; sleep 30' & exit 0"
            )
            started = time.monotonic()
            result = execute([command], cwd=tmp, timeout_seconds=1, log_path=log_path)
            elapsed = time.monotonic() - started
            # Pre-fix this hung for the full 30s. Post-fix it's bounded by
            # the 1s command timeout plus the spec-mandated 5s SIGTERM
            # grace (AC-5, .wdd/epics/machine-verification/spec.md:37)
            # before the SIGKILL escalation fires -- ~6s expected. 8s
            # leaves comfortable scheduling margin while still failing
            # loudly on any regression back toward the 30s hang.
            self.assertLess(elapsed, 8)
            entry = result["results"][0]
            self.assertEqual(entry["status"], "failed")
            self.assertTrue(entry.get("timedOut"))
            child_pid = int(pidfile.read_text(encoding="utf-8").strip())
            deadline = time.monotonic() + 2.0
            while not _process_is_dead(child_pid) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(
                _process_is_dead(child_pid),
                f"SIGTERM-ignoring grandchild pid {child_pid} is still "
                "running after the deadline-triggered group kill",
            )


@unittest.skipUnless(
    sys.platform.startswith("linux"),
    "child-survivor oracle reads /proc/<pid>/status, which is Linux-only",
)
class ExecuteKillDrainLogWriteFailureTests(unittest.TestCase):
    def test_log_write_oserror_during_kill_drain_still_kills_group_and_records_failure(
        self,
    ) -> None:
        """Regression test for the review finding: `_kill_process_group`'s
        grace-window drain calls `consume`, which writes each drained
        chunk straight to the shared log file with no try/finally around
        the SIGKILL escalation below it. An OSError there (ENOSPC/EIO)
        used to propagate straight out of `_kill_process_group`, skipping
        `killpg(pgid, SIGKILL)` entirely and leaking the process group.
        The fix wraps the drain in try/finally so SIGKILL always fires
        before the error is re-raised, and `_run_one` converts that
        re-raised error into a recorded failed entry (mirroring the
        Popen-OSError precedent) instead of letting it crash `execute()`
        mid-run.

        The command traps SIGTERM to emit output (`caught`) and exit
        cleanly, without ever backgrounding a grandchild -- so the only
        process in the group is the direct child itself, and that output
        is what reaches `consume` inside `_kill_process_group`'s grace
        window (the command produces nothing before the timeout, so the
        first and only chunk write happens there, not in the main read
        loop or the caller's post-kill safety drain).
        """
        real_fdopen = os.fdopen

        class _FailAfterNWrites:
            def __init__(self, real_file: Any, allowed: int) -> None:
                self._real = real_file
                self._allowed = allowed
                self._calls = 0

            def write(self, data: bytes) -> int:
                self._calls += 1
                if self._calls > self._allowed:
                    raise OSError(28, "No space left on device")
                return self._real.write(data)

            def __getattr__(self, name: str) -> Any:
                return getattr(self._real, name)

            def __enter__(self) -> "_FailAfterNWrites":
                return self

            def __exit__(self, *exc_info: Any) -> None:
                self._real.__exit__(*exc_info)

        def fake_fdopen(fd: int, mode: str) -> Any:
            # allowed=1 lets the per-command "$ <command>\n" framing
            # write through untouched; the next write -- the "caught\n"
            # chunk drained inside `_kill_process_group` -- is the one
            # that must fail.
            return _FailAfterNWrites(real_fdopen(fd, mode), allowed=1)

        with tempfile.TemporaryDirectory() as tmp:
            pidfile = Path(tmp) / "child.pid"
            log_path = Path(tmp) / "verify.log"
            command = f"trap 'echo caught; exit 0' TERM; echo $$ > {pidfile}; sleep 5"
            with unittest.mock.patch(
                "wave_delivery.verify_run.os.fdopen", side_effect=fake_fdopen
            ):
                result = execute(
                    [command], cwd=tmp, timeout_seconds=1, log_path=log_path
                )

            entry = result["results"][0]
            self.assertEqual(entry["status"], "failed")
            self.assertIsNone(entry["exitCode"])
            self.assertTrue(entry.get("timedOut"))
            self.assertIn("error draining output during kill", entry["tail"])

            child_pid = int(pidfile.read_text(encoding="utf-8").strip())
            deadline = time.monotonic() + 2.0
            while not _process_is_dead(child_pid) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(
                _process_is_dead(child_pid),
                f"pid {child_pid} is still running after a log-write OSError "
                "during the kill drain -- SIGKILL escalation was skipped",
            )


class ExecutePostEofWaitTimeoutTests(unittest.TestCase):
    def test_deadline_enforced_when_pipe_closes_but_process_keeps_running(self) -> None:
        """Regression test for the review finding: once the read loop saw
        EOF (every write-end holder of the pipe gone), the old code called
        `process.wait()` with no timeout at all -- fine for the common
        case where the process that closed the pipe has also exited, but
        wrong when a process closes its own stdout/stderr via `exec` and
        then keeps running: `exec 1>/dev/null 2>/dev/null; sleep 15`
        returns EOF on the pipe almost instantly while `sh` (now running
        `sleep 15` in the same process image) keeps running for the full
        15s. The old unbounded `wait()` blocked for all 15s and recorded
        "passed". The fix bounds that wait by the remaining deadline and
        falls into the timeout+group-kill path on expiry.
        """
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "verify.log"
            command = "exec 1>/dev/null 2>/dev/null; sleep 15"
            started = time.monotonic()
            result = execute([command], cwd=tmp, timeout_seconds=1, log_path=log_path)
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 5)
            entry = result["results"][0]
            self.assertEqual(entry["status"], "failed")
            self.assertIsNone(entry["exitCode"])
            self.assertTrue(entry.get("timedOut"))


class ExecuteTailBoundTests(unittest.TestCase):
    def test_tail_bounded_to_last_4096_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "verify.log"
            result = execute(
                ["printf '%0.sa' $(seq 1 10000)"],
                cwd=tmp,
                timeout_seconds=5,
                log_path=log_path,
            )
            entry = result["results"][0]
            self.assertEqual(entry["status"], "passed")
            tail_bytes = entry["tail"].encode("utf-8")
            self.assertEqual(len(tail_bytes), 4096)
            self.assertEqual(tail_bytes, b"a" * 4096)
            # The tail is bounded, but the hash (and capture) still cover
            # all 10000 bytes -- truncation to 4096 is display-only.
            self.assertEqual(
                entry["outputSha256"], hashlib.sha256(b"a" * 10000).hexdigest()
            )
            self.assertNotIn("truncated", entry)


class ExecutePopenFailureTests(unittest.TestCase):
    def test_popen_oserror_recorded_as_schema_valid_failed_entry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing_cwd = Path(tmp) / "does-not-exist"
            log_path = Path(tmp) / "verify.log"
            result = execute(
                ["echo hi"], cwd=missing_cwd, timeout_seconds=5, log_path=log_path
            )
            entry = result["results"][0]
            # Full executed-failure shape (T2's `_validate_result_entry`,
            # wave_delivery/schema.py, spec AC-1/AC-9): a Popen OSError
            # never produces a real exit code (the process never
            # started), but the executed-entry contract requires an int
            # `exitCode` whenever `timedOut` is not true -- `exitCode:
            # null` is reserved for the timeout shape only. 127 is the
            # shell "command not found" convention, used here as an
            # explicitly synthetic marker for "never executed", not an
            # observed value.
            self.assertEqual(
                set(entry.keys()),
                {"command", "status", "exitCode", "durationMs", "outputSha256", "tail"},
            )
            self.assertEqual(entry["command"], "echo hi")
            self.assertEqual(entry["status"], "failed")
            self.assertEqual(entry["exitCode"], 127)
            self.assertIsInstance(entry["durationMs"], int)
            self.assertGreaterEqual(entry["durationMs"], 0)
            self.assertEqual(entry["outputSha256"], hashlib.sha256(b"").hexdigest())
            self.assertIn("does-not-exist", entry["tail"])
            # "No fabricated fields" doctrine: timedOut/truncated are
            # optional and must be absent when they don't apply.
            self.assertNotIn("timedOut", entry)
            self.assertNotIn("truncated", entry)

    def test_popen_oserror_shape_pins_t2_validator_contract_fields(self) -> None:
        """Cross-check against T2's `_validate_result_entry` contract
        (wave_delivery/schema.py, spec AC-1/AC-9). T2's schema changes
        live on another task's branch (T2-config-schema) and are not
        importable from this worktree, so this pins the exact rules that
        validator enforces for a non-skipped, non-timedOut entry rather
        than importing it directly:
          - required keys: command, status, exitCode, durationMs,
            outputSha256, tail (`_EXECUTED_ENTRY_REQUIRED_KEYS`)
          - status must be "passed" or "failed" (never bare "skipped"
            fields mixed in)
          - exitCode must be a real int (not None, not bool) whenever
            timedOut is not true (`_validate_result_entry`)
          - durationMs must be a non-negative int
          - outputSha256 and tail must be strings
        """
        with tempfile.TemporaryDirectory() as tmp:
            missing_cwd = Path(tmp) / "does-not-exist"
            log_path = Path(tmp) / "verify.log"
            result = execute(
                ["echo hi"], cwd=missing_cwd, timeout_seconds=5, log_path=log_path
            )
            entry = result["results"][0]
            required = {
                "command", "status", "exitCode", "durationMs", "outputSha256", "tail",
            }
            self.assertEqual(set(entry) - {"timedOut", "truncated"}, required)
            self.assertIn(entry["status"], {"passed", "failed"})
            self.assertIsInstance(entry["exitCode"], int)
            self.assertNotIsInstance(entry["exitCode"], bool)
            self.assertIsInstance(entry["durationMs"], int)
            self.assertNotIsInstance(entry["durationMs"], bool)
            self.assertGreaterEqual(entry["durationMs"], 0)
            self.assertIsInstance(entry["outputSha256"], str)
            self.assertIsInstance(entry["tail"], str)


class ExecuteLogFilePermissionTests(unittest.TestCase):
    def test_log_file_created_at_0600_when_not_pre_reserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Deliberately not created via reserve_numbered_path, to cover
            # the caller path that used to fall through to a plain
            # open(..., "wb") at the umask-derived default mode.
            log_path = Path(tmp) / "verify.log"
            execute(["echo hi"], cwd=tmp, timeout_seconds=5, log_path=log_path)
            mode = log_path.stat().st_mode & 0o777
            self.assertEqual(mode, 0o600)


class ExecuteTruncationTests(unittest.TestCase):
    def test_truncation_marker_recorded_when_output_exceeds_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "verify.log"
            with unittest.mock.patch("wave_delivery.verify_run._CAPTURE_CAP_BYTES", 16):
                result = execute(
                    ["printf '%0.saaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'"],
                    cwd=tmp,
                    timeout_seconds=5,
                    log_path=log_path,
                )
            entry = result["results"][0]
            self.assertEqual(entry["status"], "passed")
            self.assertTrue(entry["truncated"])
            # The hash and tail only ever cover the capped bytes.
            self.assertEqual(len(entry["tail"].encode("utf-8")), 16)

    def test_no_truncation_field_when_under_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "verify.log"
            result = execute(["echo small"], cwd=tmp, timeout_seconds=5, log_path=log_path)
            self.assertNotIn("truncated", result["results"][0])


class ReserveNumberedPathTests(unittest.TestCase):
    def test_sequential_reservation_and_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            first = reserve_numbered_path(directory, "packet-worker-", ".md")
            second = reserve_numbered_path(directory, "packet-worker-", ".md")
            self.assertEqual(first.name, "packet-worker-1.md")
            self.assertEqual(second.name, "packet-worker-2.md")
            self.assertTrue(first.exists())
            self.assertTrue(second.exists())
            mode = first.stat().st_mode & 0o777
            self.assertEqual(mode, 0o600)

    def test_skips_over_a_preexisting_numbered_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / "verify-t-1.log").touch()
            reserved = reserve_numbered_path(directory, "verify-t-", ".log")
            self.assertEqual(reserved.name, "verify-t-2.log")

    def test_distinct_prefixes_number_independently(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            a = reserve_numbered_path(directory, "verify-a-", ".log")
            b = reserve_numbered_path(directory, "verify-b-", ".log")
            self.assertEqual(a.name, "verify-a-1.log")
            self.assertEqual(b.name, "verify-b-1.log")


# ---------------------------------------------------------------------------
# `wddctl verify record --task T --run` (task T3-task-verify).
#
# Local CLI/git test helpers, deliberately duplicated rather than imported
# from tests/test_wave_delivery.py or tests/test_execution_surfaces.py (see
# module docstring: no cross-file imports between test modules). Mirrors
# test_execution_surfaces.py's `_bootstrap_ready_scope`/`_mark_legacy`
# idiom: a real `wddctl init`-produced config.json (so `--run` has a real
# admission snapshot to resolve commands and timeoutSeconds from) with the
# intake ladder short-circuited via `intake.legacy` -- these tests exercise
# --run's cli.py/review.py wiring, not the intake ladder.
# ---------------------------------------------------------------------------


def _git(repo: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *arguments],
        check=True,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ).stdout.strip()


def _git_repo(tmp: str) -> Path:
    root = Path(tmp) / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    (root / "seed.txt").write_text("seed\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(
        root, "-c", "user.email=t@t", "-c", "user.name=t", "-c", "commit.gpgsign=false",
        "commit", "-qm", "seed",
    )
    return root


def _cli(state: str, *argv: str) -> tuple[int, str]:
    stdout = io.StringIO()
    with contextlib.redirect_stdout(stdout):
        code = main(["--state", state, *argv])
    return code, stdout.getvalue()


def _cli_full(state: str, *argv: str) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = main(["--state", state, *argv])
    return code, stdout.getvalue(), stderr.getvalue()


def _plan(scope_overrides: dict | None = None) -> dict:
    plan = {
        "schemaVersion": 1,
        "kind": "wdd_plan",
        "scope": {
            "id": "SCOPE-x",
            "baseRef": "wdd/scope-x",
            "maxConcurrent": 3,
            "reviewPolicy": "risk_based",
            "reconcileEveryNMerges": 3,
        },
        "tasks": [
            {
                "id": "T1",
                "title": "T1",
                "specPath": "tasks/T1.md",
                "risk": "normal",
                "dependsOn": [],
                "conflictDomains": ["src/t1/**"],
            }
        ],
    }
    if scope_overrides:
        plan["scope"].update(scope_overrides)
    return plan


def _mark_legacy(state: str) -> None:
    store = StateStore(Path(state))
    current = store.read()
    current["intake"] = {"legacy": True}
    store.write(current)


def _bootstrap_scope(
    tmp: str,
    *,
    commands: list[str] | None = None,
    timeout_seconds: int | None = None,
    scope_overrides: dict | None = None,
) -> tuple[Path, str]:
    """A real config.json (so `--run` resolves commands/timeoutSeconds from
    a genuine admission snapshot) with the intake ladder short-circuited,
    scope `SCOPE-x` applied with one admissible task `T1`. `scope_overrides`
    (e.g. `{"reviewPolicy": "always"}`) passes straight through to `_plan`,
    for tests that need `submit` to land T1 somewhere other than the
    default risk_based/normal-risk `in_progress`."""
    root = _git_repo(tmp)
    wdd = root / ".wdd"
    state = str(wdd / "state.json")
    assert _cli(state, "init", "--repo", str(root))[0] == 0
    assert _cli(state, "config", "set", "merge.surface", "local")[0] == 0
    assert (
        _cli(
            state, "config", "set", "models",
            '{"planning": null, "implementation": {"default": null, "highRisk": null}, '
            '"review": null}',
        )[0]
        == 0
    )
    if commands is not None:
        assert _cli(state, "config", "set", "verification.commands", json.dumps(commands))[0] == 0
    if timeout_seconds is not None:
        assert (
            _cli(state, "config", "set", "verification.timeoutSeconds", str(timeout_seconds))[0]
            == 0
        )
    assert _cli(state, "constitution", "ratify", "--by", "tester")[0] == 0
    _mark_legacy(state)
    (wdd / "tasks" / "T1.md").write_text("# T1\n\nBrief.\n", encoding="utf-8")
    plan_path = root / "plan.json"
    plan_path.write_text(json.dumps(_plan(scope_overrides)), encoding="utf-8")
    code, out = _cli(state, "plan", "apply", "--plan", str(plan_path), "--repo", str(root))
    assert code == 0, out
    return root, state


def _start_commit_submit(state: str, root: Path, task_id: str = "T1") -> Path:
    code, out = _cli(state, "start", "--task", task_id, "--repo", str(root))
    assert code == 0, out
    worktree = Path(json.loads(out)["worktree"])
    (worktree / "change.txt").write_text("work\n", encoding="utf-8")
    _git(worktree, "add", "-A")
    _git(
        worktree, "-c", "user.email=t@t", "-c", "user.name=t", "-c", "commit.gpgsign=false",
        "commit", "-qm", "do work",
    )
    code, out = _cli(state, "submit", "--task", task_id, "--repo", str(root))
    assert code == 0, out
    return worktree


class VerifyRunFlagConflictTests(unittest.TestCase):
    """AC-3: `--run` refuses post-parse alongside `--status`/`--command`,
    with a message naming the conflict -- checked before the CLI ever
    touches the store, so no bootstrapped scope is needed here."""

    def test_run_with_status_refuses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = str(Path(tmp) / "state.json")
            code, _out, err = _cli_full(
                state, "verify", "record", "--task", "T1", "--run", "--status", "passed"
            )
            self.assertNotEqual(code, 0)
            self.assertIn("--run", err)
            self.assertIn("--status", err)

    def test_run_with_command_refuses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = str(Path(tmp) / "state.json")
            code, _out, err = _cli_full(
                state, "verify", "record", "--task", "T1", "--run", "--command", "pytest"
            )
            self.assertNotEqual(code, 0)
            self.assertIn("--run", err)
            self.assertIn("--command", err)

    def test_neither_status_nor_run_refuses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = str(Path(tmp) / "state.json")
            code, _out, err = _cli_full(state, "verify", "record", "--task", "T1")
            self.assertNotEqual(code, 0)
            self.assertIn("--status", err)
            self.assertIn("--run", err)


class VerifyRunEmptyCommandListTests(unittest.TestCase):
    """AC-4: an empty effective command list refuses `--run` outright, with
    no command ever executed and no dispatch log left behind."""

    def test_empty_verification_commands_refuses_before_executing_anything(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, state = _bootstrap_scope(tmp, commands=[])
            _start_commit_submit(state, root)
            code, _out, err = _cli_full(state, "verify", "record", "--task", "T1", "--run", "--repo", str(root))
            self.assertNotEqual(code, 0)
            self.assertIn("verification.commands is empty", err)
            dispatch_dir = root / ".wdd" / "dispatch"
            self.assertFalse(list(dispatch_dir.glob("verify-*.log")))
            self.assertIsNone(StateStore(Path(state)).read()["tasks"]["T1"].get("verification"))


class VerifyRunAbsentWorktreeTests(unittest.TestCase):
    """AC-2: `--run` refuses when the task's worktree is absent, naming
    start's reattach remedy -- checked before any dirtiness check or
    execution. A never-started (`todo`) task no longer reaches this check
    (the P1-2 fix round hoisted status legality and the recorded-headSha
    check ahead of the worktree-exists check, and `todo` is illegal for
    `--run`, with no headSha yet, on its own), so this test now takes the
    task through `start`/commit/`submit` -- landing it in the legal
    `in_progress` status with a recorded headSha -- then deletes the
    worktree `start` created, to isolate this refusal from those two."""

    def test_absent_worktree_refuses_naming_the_reattach_remedy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, state = _bootstrap_scope(tmp, commands=["true"])
            worktree = _start_commit_submit(state, root)
            shutil.rmtree(worktree)
            code, _out, err = _cli_full(state, "verify", "record", "--task", "T1", "--run", "--repo", str(root))
            self.assertNotEqual(code, 0)
            self.assertIn("worktree is missing", err)
            self.assertIn("wddctl start --task T1 --repo .", err)
            self.assertEqual(StateStore(Path(state)).read()["tasks"]["T1"]["status"], "in_progress")


class VerifyRunDirtyWorktreeTests(unittest.TestCase):
    """AC-2: `--run` refuses on an uncommitted worktree, naming the files --
    evidence binds committed bytes only."""

    def test_dirty_worktree_refuses_naming_the_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, state = _bootstrap_scope(tmp, commands=["true"])
            worktree = _start_commit_submit(state, root)
            (worktree / "uncommitted.txt").write_text("dirty\n", encoding="utf-8")
            code, _out, err = _cli_full(state, "verify", "record", "--task", "T1", "--run", "--repo", str(root))
            self.assertNotEqual(code, 0)
            self.assertIn("uncommitted changes", err)
            self.assertIn("uncommitted.txt", err)
            dispatch_dir = root / ".wdd" / "dispatch"
            self.assertFalse(list(dispatch_dir.glob("verify-*.log")))
            self.assertIsNone(StateStore(Path(state)).read()["tasks"]["T1"].get("verification"))


class VerifyRunStaleWorktreeHeadTests(unittest.TestCase):
    """P1-1 (opus review): `--run` bound evidence to state's recorded
    task["headSha"] without ever checking the worktree's ACTUAL HEAD. A
    commit landed in the worktree after 'submit' last pinned that headSha
    (or any other way HEAD moved without going through 'submit'/'refresh')
    must refuse by name -- naming 'submit' to re-pin the new head, or
    'refresh' if the base moved -- before anything executes."""

    def test_commit_after_recorded_head_refuses_by_name_with_no_execution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, state = _bootstrap_scope(tmp, commands=["true"])
            worktree = _start_commit_submit(state, root)
            recorded_head = StateStore(Path(state)).read()["tasks"]["T1"]["headSha"]

            (worktree / "extra.txt").write_text("more\n", encoding="utf-8")
            _git(worktree, "add", "-A")
            _git(
                worktree, "-c", "user.email=t@t", "-c", "user.name=t",
                "-c", "commit.gpgsign=false", "commit", "-qm", "extra work",
            )
            actual_head = _git(worktree, "rev-parse", "HEAD")
            self.assertNotEqual(actual_head, recorded_head)

            code, _out, err = _cli_full(state, "verify", "record", "--task", "T1", "--run", "--repo", str(root))
            self.assertNotEqual(code, 0)
            self.assertIn("does not match its recorded headSha", err)
            self.assertIn("submit", err)
            self.assertIn("refresh", err)
            dispatch_dir = root / ".wdd" / "dispatch"
            self.assertFalse(list(dispatch_dir.glob("verify-*.log")))
            self.assertIsNone(StateStore(Path(state)).read()["tasks"]["T1"].get("verification"))


class VerifyRunIllegalStatusTests(unittest.TestCase):
    """P1-2 (opus review): status legality for `verification.recorded`
    (engine.transition's `_require_status(task, {"in_progress"}, ...)`)
    previously only fired from inside `apply_event`, AFTER
    `verify_run.execute` had already run every configured command and
    written a log -- a refusal that only exists post-execution does not
    satisfy AC-2. A task sitting in `review` (the smallest status this
    module's fixtures can reach via a `reviewPolicy: always` scope) must
    now refuse `--run` before touching the worktree at all."""

    def test_task_in_review_status_refuses_before_executing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, state = _bootstrap_scope(
                tmp, commands=["true"], scope_overrides={"reviewPolicy": "always"}
            )
            _start_commit_submit(state, root)
            self.assertEqual(StateStore(Path(state)).read()["tasks"]["T1"]["status"], "review")

            code, _out, err = _cli_full(state, "verify", "record", "--task", "T1", "--run", "--repo", str(root))
            self.assertNotEqual(code, 0)
            self.assertIn("not legal", err)
            self.assertIn("review", err)
            dispatch_dir = root / ".wdd" / "dispatch"
            self.assertFalse(list(dispatch_dir.glob("verify-*.log")))
            self.assertIsNone(StateStore(Path(state)).read()["tasks"]["T1"].get("verification"))


class VerifyRunFailThenSkipEndToEndTests(unittest.TestCase):
    """P2: a two-command `--run` where the first command fails and the
    second is never reached (AC-4's stop-on-first-failure), exercised
    through the real CLI record path end to end -- not `verify_run.execute`
    directly (that shape is already pinned by ExecuteSkippedShapeTests)."""

    def test_first_command_fails_second_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, state = _bootstrap_scope(tmp, commands=["false", "true"])
            _start_commit_submit(state, root)
            code, out = _cli(state, "verify", "record", "--task", "T1", "--run", "--repo", str(root))
            self.assertEqual(code, 0, out)
            verification = StateStore(Path(state)).read()["tasks"]["T1"]["verification"]
            self.assertEqual(verification["status"], "failed")
            results = verification["results"]
            self.assertEqual(len(results), 2)
            self.assertEqual(results[0]["command"], "false")
            self.assertEqual(results[0]["status"], "failed")
            self.assertEqual(results[1], {"command": "true", "status": "skipped"})
            self.assertEqual(
                StateStore(Path(state)).read()["tasks"]["T1"]["status"], "in_progress"
            )


class VerifyRunIdempotencyKeyReplayTests(unittest.TestCase):
    """P3: an already-applied `--idempotency-key` must be inert BEFORE
    execution. Previously the dedupe only lived inside `apply_mutation`,
    reached AFTER `verify_run.execute` already ran every command and wrote
    a fresh log -- a replay was cheap for the STATE but not for the
    worktree. A second `--run` with the same key must return the duplicate
    without a second log ever being created."""

    def test_replayed_idempotency_key_does_not_re_execute(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, state = _bootstrap_scope(tmp, commands=["true"])
            _start_commit_submit(state, root)
            dispatch_dir = root / ".wdd" / "dispatch"

            code, out = _cli(
                state, "verify", "record", "--task", "T1", "--run", "--repo", str(root),
                "--idempotency-key", "verify-once",
            )
            self.assertEqual(code, 0, out)
            self.assertFalse(json.loads(out)["duplicate"])
            self.assertEqual(len(list(dispatch_dir.glob("verify-*.log"))), 1)

            code, out = _cli(
                state, "verify", "record", "--task", "T1", "--run", "--repo", str(root),
                "--idempotency-key", "verify-once",
            )
            self.assertEqual(code, 0, out)
            self.assertTrue(json.loads(out)["duplicate"])
            self.assertEqual(len(list(dispatch_dir.glob("verify-*.log"))), 1)


class VerifyRunSingleLoadLayersCallTests(unittest.TestCase):
    """Pin: `--run` resolves commands from the admission snapshot the
    chokepoint already read (`_governed_config`), never a second
    `load_layers` call of its own."""

    def test_run_calls_load_layers_exactly_once_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, state = _bootstrap_scope(tmp, commands=["true"])
            _start_commit_submit(state, root)
            calls: list[int] = []
            real_load_layers = cli_module.load_layers

            def counting(*args: Any, **kwargs: Any) -> Any:
                calls.append(1)
                return real_load_layers(*args, **kwargs)

            with unittest.mock.patch.object(cli_module, "load_layers", side_effect=counting):
                code, out = _cli(state, "verify", "record", "--task", "T1", "--run", "--repo", str(root))
            self.assertEqual(code, 0, out)
            self.assertEqual(len(calls), 1)


class VerifyRunHappyPathTests(unittest.TestCase):
    """AC-1/AC-7/AC-9: a successful `--run` records execution: "wddctl",
    per-command results from `verify_run.execute`, `logSha256` over the
    actual log bytes, and an auto-filled `telemetry.durationMs`."""

    def test_single_passing_command_is_recorded_as_machine_observed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, state = _bootstrap_scope(tmp, commands=["true"])
            _start_commit_submit(state, root)
            code, out = _cli(state, "verify", "record", "--task", "T1", "--run", "--repo", str(root))
            self.assertEqual(code, 0, out)
            verification = StateStore(Path(state)).read()["tasks"]["T1"]["verification"]
            self.assertEqual(verification["status"], "passed")
            self.assertEqual(verification["execution"], "wddctl")
            self.assertIsNone(verification["command"])
            self.assertEqual(len(verification["results"]), 1)
            entry = verification["results"][0]
            self.assertEqual(entry["command"], "true")
            self.assertEqual(entry["status"], "passed")
            self.assertEqual(entry["exitCode"], 0)
            self.assertIsInstance(verification["telemetry"]["durationMs"], int)
            self.assertGreaterEqual(verification["telemetry"]["durationMs"], 0)
            dispatch_dir = root / ".wdd" / "dispatch"
            logs = list(dispatch_dir.glob("verify-T1-*.log"))
            self.assertEqual(len(logs), 1)
            self.assertEqual(
                verification["logSha256"], hashlib.sha256(logs[0].read_bytes()).hexdigest()
            )
            self.assertEqual(
                StateStore(Path(state)).read()["tasks"]["T1"]["status"], "merge_ready"
            )

    def test_failing_command_is_recorded_failed_with_its_real_exit_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, state = _bootstrap_scope(tmp, commands=["false"])
            _start_commit_submit(state, root)
            code, out = _cli(state, "verify", "record", "--task", "T1", "--run", "--repo", str(root))
            self.assertEqual(code, 0, out)
            verification = StateStore(Path(state)).read()["tasks"]["T1"]["verification"]
            self.assertEqual(verification["status"], "failed")
            self.assertEqual(verification["execution"], "wddctl")
            self.assertEqual(verification["results"][0]["exitCode"], 1)
            self.assertEqual(
                StateStore(Path(state)).read()["tasks"]["T1"]["status"], "in_progress"
            )


class VerifyRunEndToEndOracleTests(unittest.TestCase):
    """Independent oracle (brief): drives a scratch repo through the real
    epic/intake ladder (not the `intake.legacy` shortcut the other tests in
    this section use) to `start` -> commit-in-worktree -> `verify record
    --run`, first against a command that really fails (`false`) then, after
    reconfiguring, one that really passes (`true`). The expected exitCodes
    (1, then 0) come from what `sh` itself returns for those commands, not
    from anything this test asserts about the implementation's internals.
    """

    def test_run_records_exit_codes_sh_actually_returned_across_a_config_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = _git_repo(tmp)
            wdd = root / ".wdd"
            state = str(wdd / "state.json")
            self.assertEqual(_cli(state, "init", "--repo", str(root))[0], 0)
            self.assertEqual(_cli(state, "config", "set", "merge.surface", "local")[0], 0)
            self.assertEqual(
                _cli(
                    state, "config", "set", "models",
                    '{"planning": null, "implementation": {"default": null, "highRisk": null}, '
                    '"review": null}',
                )[0],
                0,
            )
            self.assertEqual(
                _cli(state, "config", "set", "verification.commands", '["false"]')[0], 0
            )
            self.assertEqual(_cli(state, "constitution", "ratify", "--by", "tester")[0], 0)

            self.assertEqual(_cli(state, "epic", "new", "--slug", "demo")[0], 0)
            epic_dir = wdd / "epics" / "demo"
            self.assertEqual(
                _cli(state, "intake", "configure", "--use-defaults", "--by", "tester")[0], 0
            )
            (epic_dir / "spec.md").write_text(
                "# Spec\n\n## Goal\n\nShip it.\n\n## In scope\n\n- x\n\n"
                "## Out of scope\n\n- y\n\n## Acceptance criteria\n\n- [ ] AC-1: it works\n",
                encoding="utf-8",
            )
            self.assertEqual(_cli(state, "intake", "spec", "--approved-by", "tester")[0], 0)
            self.assertEqual(
                _cli(
                    state, "intake", "research", "--skip", "--by", "tester",
                    "--reason", "no external contracts",
                )[0],
                0,
            )
            (epic_dir / "design.md").write_text(
                "# Design\n\n## Components\n\n- core\n\n## Interfaces\n\n"
                "- core: consumes nothing, produces lib\n\n"
                "## Integration surfaces\n\n- `src/core.py` — owned by: core task\n\n"
                "## Epic deliverable\n\nThe lib imports.\n",
                encoding="utf-8",
            )
            self.assertEqual(
                _cli(
                    state, "intake", "design", "--approved-by", "tester",
                    "--deliverable-command", "true",
                )[0],
                0,
            )

            plan = _plan({"id": "SCOPE-demo", "baseRef": "wdd/demo"})
            plan_path = root / "plan.json"
            plan_path.write_text(json.dumps(plan), encoding="utf-8")
            (epic_dir / "tasks").mkdir(exist_ok=True)
            for task in plan["tasks"]:
                (epic_dir / task.get("specPath", f"tasks/{task['id']}.md")).write_text(
                    f"# {task['id']}\n\nBrief.\n", encoding="utf-8"
                )
            code, out = _cli(
                state, "plan", "apply", "--plan", str(plan_path), "--repo", str(root),
                "--approved-by", "tester",
            )
            self.assertEqual(code, 0, out)

            code, out = _cli(state, "start", "--task", "T1", "--repo", str(root))
            self.assertEqual(code, 0, out)
            worktree = Path(json.loads(out)["worktree"])
            (worktree / "change.txt").write_text("work\n", encoding="utf-8")
            _git(worktree, "add", "-A")
            _git(
                worktree, "-c", "user.email=t@t", "-c", "user.name=t",
                "-c", "commit.gpgsign=false", "commit", "-qm", "do work",
            )
            self.assertEqual(_cli(state, "submit", "--task", "T1", "--repo", str(root))[0], 0)

            code, out = _cli(state, "verify", "record", "--task", "T1", "--run", "--repo", str(root))
            self.assertEqual(code, 0, out)
            failed_verification = StateStore(Path(state)).read()["tasks"]["T1"]["verification"]
            self.assertEqual(failed_verification["status"], "failed")
            self.assertEqual(failed_verification["results"][0]["command"], "false")
            self.assertEqual(failed_verification["results"][0]["exitCode"], 1)

            self.assertEqual(
                _cli(state, "config", "set", "verification.commands", '["true"]')[0], 0
            )
            self.assertEqual(_cli(state, "constitution", "amend", "--by", "tester")[0], 0)
            self.assertEqual(
                _cli(state, "intake", "configure", "--use-defaults", "--by", "tester")[0], 0
            )
            # Re-approving the configure rung cascades and clears the plan's
            # own composite approval (spec: a rung re-approval clears every
            # downstream rung) -- re-stamp it before any governed verb.
            code, out = _cli(
                state, "plan", "apply", "--plan", str(plan_path), "--repo", str(root),
                "--approved-by", "tester",
            )
            self.assertEqual(code, 0, out)

            code, out = _cli(state, "verify", "record", "--task", "T1", "--run", "--repo", str(root))
            self.assertEqual(code, 0, out)
            passed_verification = StateStore(Path(state)).read()["tasks"]["T1"]["verification"]
            self.assertEqual(passed_verification["status"], "passed")
            self.assertEqual(passed_verification["results"][0]["command"], "true")
            self.assertEqual(passed_verification["results"][0]["exitCode"], 0)


class VerifyRunTelemetryGateInertnessTests(unittest.TestCase):
    """AC-10: a `telemetry` object on a verification record is stored but
    provably ignored by the merge gate -- flipping it leaves `task_gate`'s
    outcome unchanged.

    P3 (opus review): a test that only ever exercises the "nothing changed"
    branch cannot distinguish "this field is inert" from "this test cannot
    detect a change at all" -- so `test_...` first flips something task_gate
    IS documented to key off (`verification["status"]`, engine.py's own
    `task_gate` merge_ready branch: "Re-check evidence, not just freshness")
    and asserts the gate DOES move, before repeating the same flip-and-check
    shape on telemetry to show it does not. That positive control is what
    makes the telemetry assertions below mean anything.

    Extending this to the handoff gate: `finalize.py`'s `finalize_next_actions`
    is the handoff-readiness equivalent of `task_gate`, but it is scope-level,
    not task-level -- it reads `state["finalize"]` (a single scope-wide
    review/verification/handoff record keyed to the scope's base branch
    head), not any individual `task["verification"]`, and takes `state` plus
    a live repo (it calls `resolve_ref`), not a `(state, task)` pair the way
    `task_gate` does. `finalize.py` DOES have its own verification
    `--run`/telemetry surface -- `record_final_verification_run` (the
    `finalize verify record --run` path) writes `telemetry: {"durationMs":
    ...}` onto `state["finalize"]["verification"]` unconditionally, same as
    the task-level `--run` path above. See
    `VerifyRunTelemetryHandoffGateInertnessTests` below for the same
    positive-control-then-telemetry shape applied to that surface.
    """

    def test_flipping_recorded_telemetry_does_not_change_the_merge_gate_outcome(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, state = _bootstrap_scope(tmp, commands=["true"])
            _start_commit_submit(state, root)
            code, out = _cli(state, "verify", "record", "--task", "T1", "--run", "--repo", str(root))
            self.assertEqual(code, 0, out)
            recorded = StateStore(Path(state)).read()
            gate_before = task_gate(recorded, recorded["tasks"]["T1"])
            # No freshness has been recorded yet, so the gate isn't fully
            # "merge_ready" -- it's still evidence-gated on verification's
            # own status, which is exactly what the positive control below
            # needs.
            self.assertEqual(gate_before, "needs_freshness")

            # Positive control: task_gate DOES move when the evidence it
            # actually keys off changes -- proves the harness below can
            # detect a real difference, so telemetry's non-difference means
            # something.
            status_flipped = copy.deepcopy(recorded)
            status_flipped["tasks"]["T1"]["verification"]["status"] = "failed"
            gate_on_status_flip = task_gate(status_flipped, status_flipped["tasks"]["T1"])
            self.assertNotEqual(gate_before, gate_on_status_flip)
            self.assertEqual(gate_on_status_flip, "needs_verification")

            flipped = copy.deepcopy(recorded)
            flipped["tasks"]["T1"]["verification"]["telemetry"] = {
                "model": "a-completely-different-model",
                "durationMs": 999999999,
                "tokens": 123456,
            }
            gate_after = task_gate(flipped, flipped["tasks"]["T1"])
            self.assertEqual(gate_before, gate_after)

            stripped = copy.deepcopy(recorded)
            del stripped["tasks"]["T1"]["verification"]["telemetry"]
            gate_without = task_gate(stripped, stripped["tasks"]["T1"])
            self.assertEqual(gate_before, gate_without)


class VerifyRunTelemetryHandoffGateInertnessTests(unittest.TestCase):
    """AC-10 extended to the handoff gate (see the now-corrected docstring
    on `VerifyRunTelemetryGateInertnessTests` above): `finalize.py`'s
    `finalize_next_actions` picks the next finalize rung
    (`final_verification` vs `prepare_handoff`) by reading
    `state["finalize"]["verification"]["status"]` plus `headSha` freshness,
    never `telemetry`. `record_final_verification_run` (`finalize verify
    record --run`) is the write path that puts telemetry on that record --
    this mirrors `VerifyRunTelemetryGateInertnessTests`'s
    positive-control-then-telemetry structure one level up: first prove the
    harness can detect a real change (flipping `status` moves the rung back
    to `final_verification`), then show telemetry does not move it."""

    def test_flipping_recorded_telemetry_does_not_change_the_handoff_gate_outcome(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, state = _run_to_finalize_v5(tmp)
            assert (
                _cli(
                    state, "finalize", "review", "record", "--reviewer", "t",
                    "--findings", "[]", "--repo", str(root),
                )[0]
                == 0
            )
            code, out = _cli(state, "finalize", "verify", "record", "--run", "--repo", str(root))
            self.assertEqual(code, 0, out)

            recorded = StateStore(Path(state)).read()
            wdd_dir = Path(state).parent
            self.assertIn("telemetry", recorded["finalize"]["verification"])

            def rung(candidate: dict[str, Any]) -> str:
                return finalize_next_actions(candidate, wdd_dir, str(root))["actions"][0]["action"]

            rung_before = rung(recorded)
            self.assertEqual(rung_before, "prepare_handoff")

            # Positive control: the handoff gate DOES move when the evidence
            # it actually keys off changes -- proves the harness below can
            # detect a real difference, so telemetry's non-difference means
            # something.
            status_flipped = copy.deepcopy(recorded)
            status_flipped["finalize"]["verification"]["status"] = "failed"
            rung_on_status_flip = rung(status_flipped)
            self.assertNotEqual(rung_before, rung_on_status_flip)
            self.assertEqual(rung_on_status_flip, "final_verification")

            flipped = copy.deepcopy(recorded)
            flipped["finalize"]["verification"]["telemetry"] = {
                "model": "a-completely-different-model",
                "durationMs": 999999999,
                "tokens": 123456,
            }
            self.assertEqual(rung_before, rung(flipped))

            stripped = copy.deepcopy(recorded)
            del stripped["finalize"]["verification"]["telemetry"]
            self.assertEqual(rung_before, rung(stripped))


class FinalizeStatusExecutionProvenanceTests(unittest.TestCase):
    """P3 (final review): `schema.normalize_execution` existed and was unit
    tested (schema.py's own docstring: "render/status can never see null")
    but nothing on the actual status/render read surface ever called it --
    `finalize.finalize_status` (the payload behind both `wddctl status` and
    `wddctl finalize status` once a scope reaches finalize/delivered, per
    cli.py) returned `state["finalize"]` verbatim, so a verification record
    that predates `--run` -- or was never touched by it -- surfaced with no
    `execution` key at all rather than the documented `"reported"` default.
    This exercises both branches through the real CLI: a `--run` record
    reads back as `"wddctl"`, an agent-reported `--status`/`--command`
    record (which never writes the key) reads back as `"reported"`."""

    def test_finalize_status_normalizes_execution_for_both_evidence_contracts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, state = _run_to_finalize_v5(tmp)
            assert (
                _cli(
                    state, "finalize", "review", "record", "--reviewer", "t",
                    "--findings", "[]", "--repo", str(root),
                )[0]
                == 0
            )
            code, out = _cli(state, "finalize", "verify", "record", "--run", "--repo", str(root))
            self.assertEqual(code, 0, out)

            recorded = StateStore(Path(state)).read()
            # Positive control: the raw stored record really does carry the
            # literal `--run` sets, so normalization below is provably doing
            # something rather than coincidentally matching an already-equal
            # value.
            self.assertEqual(recorded["finalize"]["verification"]["execution"], "wddctl")
            run_status = finalize_status(recorded)
            self.assertEqual(run_status["finalize"]["verification"]["execution"], "wddctl")

        with tempfile.TemporaryDirectory() as tmp:
            root, state = _run_to_finalize_legacy_scope(tmp)
            assert (
                _cli(
                    state, "finalize", "review", "record", "--reviewer", "t",
                    "--findings", "[]", "--repo", str(root),
                )[0]
                == 0
            )
            code, out = _cli(
                state, "finalize", "verify", "record", "--status", "passed",
                "--command", "true", "--repo", str(root),
            )
            self.assertEqual(code, 0, out)

            recorded = StateStore(Path(state)).read()
            # Positive control: the reported contract genuinely never writes
            # the key at all.
            self.assertNotIn("execution", recorded["finalize"]["verification"])
            reported_status = finalize_status(recorded)
            self.assertEqual(
                reported_status["finalize"]["verification"]["execution"], "reported"
            )


class ConfigDigestBackfillStabilityTests(unittest.TestCase):
    """Reconciliation addendum: a backfill-only config write -- setting
    `verification.timeoutSeconds` explicitly to the exact value hydration
    already supplies for its absence -- must leave the effective config
    digest unchanged. Exercises config.py's existing hydration (T2), not
    anything this task implements; pinned here per the merged-foundations
    review addenda."""

    def test_backfilling_the_hydrated_default_leaves_the_effective_digest_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wdd = Path(tmp) / ".wdd"
            wdd.mkdir()
            legacy_config = default_config()
            del legacy_config["verification"]["timeoutSeconds"]
            save_config(wdd, legacy_config)
            before = effective_config_digest(load_layers(wdd, None)["effective"])

            raw = load_config(wdd)
            self.assertNotIn("timeoutSeconds", raw["verification"])
            raw["verification"]["timeoutSeconds"] = default_config()["verification"]["timeoutSeconds"]
            save_config(wdd, raw)

            after = effective_config_digest(load_layers(wdd, None)["effective"])
            self.assertEqual(before, after)


# ---------------------------------------------------------------------------
# T4-final-verify: `wddctl finalize verify record --run`. A v5 (non-legacy)
# scope needs the full intake ladder walked before `plan apply` is legal, so
# these helpers duplicate test_intake.py's `_ratified_repo`/`_walk_intake`/
# `_apply_ladder_and_plan`/`_run_to_finalize` idiom rather than importing it
# (module convention above: no cross-file imports between test modules).
# ---------------------------------------------------------------------------


def _ratified_v5_repo(tmp: str, *, commands: list[str] | None = None) -> tuple[Path, str]:
    """A fresh ratified repo with no `intake.legacy` marker and no scope yet
    -- the v5 ladder's starting point. `commands`, when given, overrides the
    default single-command `verification.commands` list -- the failed/
    skipped overall-status fixture (P2) needs more than one global command
    so a first-command failure has something to skip ahead of the
    deliverable command."""
    root = _git_repo(tmp)
    wdd = root / ".wdd"
    state = str(wdd / "state.json")
    assert _cli(state, "init", "--repo", str(root))[0] == 0
    assert _cli(state, "config", "set", "merge.surface", "local")[0] == 0
    assert (
        _cli(
            state, "config", "set", "models",
            '{"planning": null, "implementation": {"default": null, "highRisk": null}, '
            '"review": null}',
        )[0]
        == 0
    )
    assert _cli(
        state, "config", "set", "verification.commands", json.dumps(commands or ["true"])
    )[0] == 0
    assert _cli(state, "constitution", "ratify", "--by", "t")[0] == 0
    return root, state


def _finalize_spec_text() -> str:
    return (
        "# Spec\n\n"
        "## Goal\n\nShip it.\n\n"
        "## In scope\n\n- x\n\n"
        "## Out of scope\n\n- y\n\n"
        "## Acceptance criteria\n\n- [ ] AC-1: the thing works\n"
    )


def _finalize_design_text() -> str:
    return (
        "# Design\n\n"
        "## Components\n\n- core\n\n"
        "## Interfaces\n\n- core: consumes nothing, produces lib\n\n"
        "## Integration surfaces\n\n- `src/core.py` — owned by: core task\n\n"
        "## Epic deliverable\n\nThe lib imports.\n"
    )


def _walk_v5_intake(
    state: str, wdd: Path, approver: str = "t", *, deliverable_command: str = "true",
    slug: str = "demo",
) -> None:
    """Canonical ladder walk: epic new -> configure -> spec -> research
    skip -> design (mirrors test_intake.py's `_walk_intake`)."""
    assert _cli(state, "epic", "new", "--slug", slug)[0] == 0
    assert _cli(state, "intake", "configure", "--use-defaults", "--by", approver)[0] == 0
    epic_dir = wdd / "epics" / slug
    (epic_dir / "spec.md").write_text(_finalize_spec_text(), encoding="utf-8")
    assert _cli(state, "intake", "spec", "--approved-by", approver)[0] == 0
    assert _cli(
        state, "intake", "research", "--skip", "--by", approver,
        "--reason", "no external contracts",
    )[0] == 0
    (epic_dir / "design.md").write_text(_finalize_design_text(), encoding="utf-8")
    assert _cli(
        state, "intake", "design", "--approved-by", approver,
        "--deliverable-command", deliverable_command,
    )[0] == 0


def _run_to_finalize_v5(
    tmp: str,
    *,
    deliverable_command: str = "true",
    slug: str = "demo",
    commands: list[str] | None = None,
) -> tuple[Path, str]:
    """Drive a non-legacy (v5), composite-approved scope through one local
    task to the finalize phase -- the fixture `finalize verify record --run`
    needs, since it requires a real deliverable command and refuses on
    legacy scopes (mirrors test_intake.py's `_run_to_finalize`). `commands`
    forwards to `_ratified_v5_repo` to override the default single-command
    global `verification.commands` list."""
    root, state = _ratified_v5_repo(tmp, commands=commands)
    wdd = root / ".wdd"
    _walk_v5_intake(state, wdd, deliverable_command=deliverable_command, slug=slug)
    epic_dir = wdd / "epics" / slug
    (epic_dir / "tasks").mkdir(exist_ok=True)
    (epic_dir / "tasks" / "T1.md").write_text("# T1\n\nBrief.\n", encoding="utf-8")
    plan_path = root / "plan.json"
    plan_path.write_text(
        json.dumps(_plan({"id": f"SCOPE-{slug}", "reviewPolicy": "always"})),
        encoding="utf-8",
    )
    code, out = _cli(
        state, "plan", "apply", "--plan", str(plan_path), "--repo", str(root),
        "--approved-by", "t",
    )
    assert code == 0, out
    _start_commit_submit(state, root)
    assert _cli(
        state, "review", "record", "--task", "T1", "--reviewer", "t", "--findings", "[]"
    )[0] == 0
    assert _cli(state, "verify", "record", "--task", "T1", "--status", "passed")[0] == 0
    assert _cli(state, "freshness", "record", "--task", "T1", "--repo", str(root))[0] == 0
    assert _cli(state, "merge", "--task", "T1", "--repo", str(root))[0] == 0

    scope_state = StateStore(Path(state)).read()
    assert derived_phase(scope_state) == "finalize", scope_state
    return root, state


def _run_to_finalize_legacy_scope(tmp: str) -> tuple[Path, str]:
    """Drive a legacy (`intake.legacy`) scope through one local task to the
    finalize phase -- `--run`'s legacy-refusal fixture."""
    root, state = _bootstrap_scope(
        tmp, commands=["true"], scope_overrides={"reviewPolicy": "always"}
    )
    _start_commit_submit(state, root)
    assert _cli(
        state, "review", "record", "--task", "T1", "--reviewer", "t", "--findings", "[]"
    )[0] == 0
    assert _cli(state, "verify", "record", "--task", "T1", "--status", "passed")[0] == 0
    assert _cli(state, "freshness", "record", "--task", "T1", "--repo", str(root))[0] == 0
    assert _cli(state, "merge", "--task", "T1", "--repo", str(root))[0] == 0

    scope_state = StateStore(Path(state)).read()
    assert derived_phase(scope_state) == "finalize", scope_state
    return root, state


class FinalVerificationRunResultsConflictTest(unittest.TestCase):
    """AC-6: `--run` refuses when combined with `--results`, naming the
    conflict, before the CLI ever touches the store -- no bootstrapped
    scope is needed here (mirrors VerifyRunFlagConflictTests above)."""

    def test_run_with_results_refuses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = str(Path(tmp) / "state.json")
            code, _out, err = _cli_full(
                state, "finalize", "verify", "record", "--run",
                "--results", '[{"command": "true", "status": "passed"}]',
            )
            self.assertNotEqual(code, 0)
            self.assertIn("--run", err)
            self.assertIn("--results", err)


class FinalVerificationRunLegacyRefusalTest(unittest.TestCase):
    """AC-6: `--run` refuses on a legacy scope, naming the reported-only
    single-command contract it must use instead -- checked before any Git
    worktree is touched or any command executes."""

    def test_legacy_scope_refuses_run_naming_the_legacy_contract(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, state = _run_to_finalize_legacy_scope(tmp)
            code, _out, err = _cli_full(
                state, "finalize", "verify", "record", "--run", "--repo", str(root)
            )
            self.assertNotEqual(code, 0)
            self.assertIn("legacy scope", err)
            self.assertIn("--status", err)
            self.assertIn("--command", err)
            self.assertIsNone(
                (StateStore(Path(state)).read().get("finalize") or {}).get("verification")
            )
            # No command execution happened: refusal fires before
            # `verify_run.execute` is ever reached (a legacy scope's
            # `merge` step already leaves an integration worktree behind
            # from the ordinary merge -- its mere existence proves
            # nothing here, but no --run log does).
            dispatch_dir = root / ".wdd" / "dispatch"
            self.assertFalse(list(dispatch_dir.glob("verify-final-*.log")))


class FinalVerificationRunHappyPathTest(unittest.TestCase):
    """AC-6/AC-7/AC-9: a successful `--run` executes the ordered required
    commands (global verification.commands then the deliverable command)
    and records `execution: "wddctl"`, `logSha256`, and per-command
    observed evidence."""

    def test_run_executes_and_records_observed_results(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, state = _run_to_finalize_v5(tmp, deliverable_command="true")
            assert _cli(
                state, "finalize", "review", "record", "--reviewer", "t",
                "--findings", "[]", "--repo", str(root),
            )[0] == 0
            code, out = _cli(state, "finalize", "verify", "record", "--run", "--repo", str(root))
            self.assertEqual(code, 0, out)
            verification = StateStore(Path(state)).read()["finalize"]["verification"]
            self.assertEqual(verification["status"], "passed")
            self.assertEqual(verification["execution"], "wddctl")
            self.assertIsInstance(verification["logSha256"], str)
            results = verification["results"]
            self.assertEqual([entry["command"] for entry in results], ["true", "true"])
            for entry in results:
                self.assertEqual(entry["status"], "passed")
                self.assertIsInstance(entry["outputSha256"], str)


class FinalVerificationRunOrderedResultsTest(unittest.TestCase):
    """DoD: ordered results match global+deliverable order -- distinct
    commands make reordering observable."""

    def test_results_are_ordered_global_then_deliverable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, state = _run_to_finalize_v5(tmp, deliverable_command="echo deliverable")
            assert _cli(
                state, "finalize", "review", "record", "--reviewer", "t",
                "--findings", "[]", "--repo", str(root),
            )[0] == 0
            code, out = _cli(state, "finalize", "verify", "record", "--run", "--repo", str(root))
            self.assertEqual(code, 0, out)
            results = StateStore(Path(state)).read()["finalize"]["verification"]["results"]
            self.assertEqual([entry["command"] for entry in results], ["true", "echo deliverable"])


class FinalVerificationRunIntegrationWorktreeOracleTest(unittest.TestCase):
    """Spec AC-6 / reconciliation addendum 3: `--run` executes in a
    dedicated integration worktree checked out at the resolved epic head,
    never the operator's own checkout. Independent oracle (per the brief):
    a deliverable command that records its own `pwd` must observe the
    integration worktree's path, never the operator checkout's.

    Records to an ABSOLUTE path outside the integration worktree (a sibling
    tmp dir), not a marker file inside the worktree's own cwd: the P1 fix
    (`_remove_finalize_integration_worktree`) tears that worktree down as
    soon as `--run` completes, so a marker left inside it would no longer be
    observable by the time this test asserts -- proving that removal is
    exactly the point, not a test bug."""

    def test_deliverable_command_runs_in_integration_worktree_not_operator_checkout(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            marker_dir = Path(tmp) / "marker"
            marker_dir.mkdir()
            cwd_marker = marker_dir / "cwd.txt"
            root, state = _run_to_finalize_v5(
                tmp, deliverable_command=f"pwd > {cwd_marker}"
            )
            assert _cli(
                state, "finalize", "review", "record", "--reviewer", "t",
                "--findings", "[]", "--repo", str(root),
            )[0] == 0
            code, out = _cli(state, "finalize", "verify", "record", "--run", "--repo", str(root))
            self.assertEqual(code, 0, out)

            scope_state = StateStore(Path(state)).read()
            scope_id = scope_state["scope"]["id"]
            base_ref = scope_state["scope"]["baseRef"]
            integration_dir = integration_worktree_path(root, scope_id)

            recorded_cwd = cwd_marker.read_text(encoding="utf-8").strip()
            self.assertEqual(recorded_cwd, str(integration_dir))
            self.assertNotEqual(recorded_cwd, str(root))

            # P1: the integration worktree used above must not survive --run.
            self.assertFalse(integration_dir.exists())

            epic_head = _git(root, "rev-parse", base_ref)
            self.assertEqual(
                scope_state["finalize"]["verification"]["headSha"], epic_head
            )


class FinalVerificationRunIdempotencyKeyReplayTest(unittest.TestCase):
    """Reconciliation addendum 2: an already-applied `--idempotency-key`
    must be inert BEFORE execution -- a replayed `finalize verify record
    --run` must return the duplicate without a second log or a second
    integration-worktree checkout ever happening (mirrors
    VerifyRunIdempotencyKeyReplayTests at scope granularity)."""

    def test_replayed_idempotency_key_does_not_re_execute(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, state = _run_to_finalize_v5(tmp)
            assert _cli(
                state, "finalize", "review", "record", "--reviewer", "t",
                "--findings", "[]", "--repo", str(root),
            )[0] == 0
            dispatch_dir = root / ".wdd" / "dispatch"

            code, out = _cli(
                state, "finalize", "verify", "record", "--run", "--repo", str(root),
                "--idempotency-key", "finalize-verify-once",
            )
            self.assertEqual(code, 0, out)
            self.assertFalse(json.loads(out)["duplicate"])
            self.assertEqual(len(list(dispatch_dir.glob("verify-final-*.log"))), 1)

            code, out = _cli(
                state, "finalize", "verify", "record", "--run", "--repo", str(root),
                "--idempotency-key", "finalize-verify-once",
            )
            self.assertEqual(code, 0, out)
            self.assertTrue(json.loads(out)["duplicate"])
            self.assertEqual(len(list(dispatch_dir.glob("verify-final-*.log"))), 1)


class FinalVerificationRunSingleLoadLayersCallTest(unittest.TestCase):
    """Pin: `finalize verify record --run` resolves its required command
    list from the admission snapshot the chokepoint already read
    (`_governed_config`), never a second `load_layers` call of its own
    (mirrors VerifyRunSingleLoadLayersCallTests at scope granularity)."""

    def test_run_calls_load_layers_exactly_once_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, state = _run_to_finalize_v5(tmp)
            assert _cli(
                state, "finalize", "review", "record", "--reviewer", "t",
                "--findings", "[]", "--repo", str(root),
            )[0] == 0
            calls: list[int] = []
            real_load_layers = cli_module.load_layers

            def counting(*args: Any, **kwargs: Any) -> Any:
                calls.append(1)
                return real_load_layers(*args, **kwargs)

            with unittest.mock.patch.object(cli_module, "load_layers", side_effect=counting):
                code, out = _cli(state, "finalize", "verify", "record", "--run", "--repo", str(root))
            self.assertEqual(code, 0, out)
            self.assertEqual(len(calls), 1)


class FinalVerificationRunCleansUpIntegrationWorktreeTest(unittest.TestCase):
    """P1 (reviewer-reproduced finding): `--run`'s detached integration
    worktree must not survive the invocation. Left in place at
    `integration_worktree_path`, it collides with `merge.py`'s own
    `_integration_dir`/`ensure_worktree` call at that SAME path --
    `ensure_worktree` reuses an existing worktree only on an exact branch
    match and raises for the detached one `--run` left behind (sees
    `branch: None`), wedging `assign_final_fixes` -> merge whenever the
    operator is not already on `baseRef` (the fixture's own operator
    checkout stays on `main`, never `baseRef` -- exactly that common case)."""

    def test_run_removes_its_integration_worktree_on_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, state = _run_to_finalize_v5(tmp)
            assert _cli(
                state, "finalize", "review", "record", "--reviewer", "t",
                "--findings", "[]", "--repo", str(root),
            )[0] == 0
            code, out = _cli(state, "finalize", "verify", "record", "--run", "--repo", str(root))
            self.assertEqual(code, 0, out)

            scope_state = StateStore(Path(state)).read()
            scope_id = scope_state["scope"]["id"]
            base_ref = scope_state["scope"]["baseRef"]
            integration_dir = integration_worktree_path(root, scope_id)

            self.assertFalse(integration_dir.exists())
            self.assertNotIn(str(integration_dir), _git(root, "worktree", "list"))

            # Prove the fix, not just the absence: merge.py's own
            # ensure_worktree-based path must now succeed at the same path
            # a leftover detached worktree used to wedge.
            from wave_delivery.merge import _integration_dir as merge_integration_dir

            merge_dir = merge_integration_dir(root, scope_state, base_ref)
            self.assertEqual(merge_dir, integration_dir)
            self.assertEqual(_git(merge_dir, "rev-parse", "--abbrev-ref", "HEAD"), base_ref)

    def test_run_removes_its_integration_worktree_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, state = _run_to_finalize_v5(tmp)
            assert _cli(
                state, "finalize", "review", "record", "--reviewer", "t",
                "--findings", "[]", "--repo", str(root),
            )[0] == 0
            current_revision = StateStore(Path(state)).read()["revision"]

            # Commands execute (the worktree gets used) but recording the
            # evidence then raises RevisionConflict -- exercising the
            # failure path of the try/finally, not just the happy path.
            code, _out, err = _cli_full(
                state, "finalize", "verify", "record", "--run", "--repo", str(root),
                "--expected-revision", str(current_revision + 1),
            )
            self.assertNotEqual(code, 0)
            self.assertIn("expected revision", err)

            scope_state = StateStore(Path(state)).read()
            integration_dir = integration_worktree_path(root, scope_state["scope"]["id"])
            self.assertFalse(integration_dir.exists())
            self.assertNotIn(str(integration_dir), _git(root, "worktree", "list"))


class FinalVerificationRunFailedOverallStatusGatesHandoffTest(unittest.TestCase):
    """P2: the failed/skipped `overall_status` path of
    `record_final_verification_run` is gate-consumed
    (`_require_current_finalize_evidence`) but was untested end-to-end.
    When the FIRST global command fails, the executor stops the sequence
    (T1's contract): every remaining command, including the scope's own
    deliverable command, records `skipped`. Recorded evidence's overall
    `status` must be `failed`, and `finalize handoff` must refuse on it."""

    def test_run_records_failed_status_and_handoff_refuses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, state = _run_to_finalize_v5(
                tmp, commands=["false", "true"], deliverable_command="true",
            )
            assert _cli(
                state, "finalize", "review", "record", "--reviewer", "t",
                "--findings", "[]", "--repo", str(root),
            )[0] == 0

            code, out = _cli(state, "finalize", "verify", "record", "--run", "--repo", str(root))
            self.assertEqual(code, 0, out)

            verification = StateStore(Path(state)).read()["finalize"]["verification"]
            self.assertEqual(verification["status"], "failed")
            results = verification["results"]
            self.assertEqual(
                [entry["command"] for entry in results], ["false", "true", "true"]
            )
            self.assertEqual(
                [entry["status"] for entry in results], ["failed", "skipped", "skipped"]
            )

            code, _out, err = _cli_full(state, "finalize", "handoff", "--repo", str(root))
            self.assertNotEqual(code, 0)
            self.assertIn("passed final verification", err)


if __name__ == "__main__":
    unittest.main()
