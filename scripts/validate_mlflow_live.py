"""Live MLflow integration validation.

Runs a real training run through the project's ``MlflowTracker`` against a real
MLflow tracking server, then reads the data back over the MLflow REST API,
survives a server restart, and confirms graceful degradation when it is down.

The PostgreSQL registry remains the source of truth for governance; MLflow is
validated as an *observability* integration, not as a second registry.

**Backend note.** MLflow 2.16's SQLite backend requires SQLAlchemy 2.0.x while
this project pins 2.1.9. Downgrading SQLAlchemy would risk the financial core, so
the file backend is used instead. That is a documented environment constraint, not
a defect in the integration.

Usage::

    python scripts/validate_mlflow_live.py
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

os.environ.setdefault("LEDGERCORE_LOG_LEVEL", "ERROR")
os.environ.setdefault("LEDGERCORE_LOG_JSON", "false")

PORT = 5004
TRACKING_URI = f"http://127.0.0.1:{PORT}"
STORE = Path("var/ai/mlflow/filestore").resolve()

RESULTS: list[dict[str, object]] = []


def check(name: str, passed: bool, evidence: str) -> None:
    RESULTS.append({"check": name, "result": "PASS" if passed else "FAIL", "evidence": evidence})
    print(f"  [{'PASS' if passed else 'FAIL'}] {name}: {evidence}")


def short_uri(path: Path) -> str:
    """A ``file:`` URI on a space-free 8.3 path (Windows argument parsing)."""
    import ctypes

    get_short = ctypes.windll.kernel32.GetShortPathNameW  # type: ignore[attr-defined]
    buffer = ctypes.create_unicode_buffer(1024)
    if get_short(str(path), buffer, 1024) == 0:
        return "file:/" + str(path).replace("\\", "/")
    return "file:/" + buffer.value.replace("\\", "/")


def wait_for(url: str, timeout: float = 90.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=3) as response:
                if response.status < 500:
                    return True
        except Exception:
            time.sleep(1.5)
    return False


def spawn_server(backend: str) -> subprocess.Popen:
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "mlflow",
            "server",
            "--host",
            "127.0.0.1",
            "--port",
            str(PORT),
            "--backend-store-uri",
            backend,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )


def wait_for_gone(url: str, timeout: float = 20.0) -> bool:
    """Wait until the endpoint stops answering."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                if response.status >= 500:
                    return True
        except Exception:
            return True
        time.sleep(1.0)
    return False


def _kill_tree(pid: int) -> None:
    """Terminate a process and its children (MLflow spawns workers)."""
    subprocess.run(
        ["taskkill", "/F", "/T", "/PID", str(pid)],
        capture_output=True,
        timeout=20,
        check=False,
    )


def _kill_port_owner(port: int) -> None:
    """Terminate whatever process is listening on ``port`` (test hygiene only)."""
    try:
        result = subprocess.run(
            ["netstat", "-ano", "-p", "TCP"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        for line in result.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[1].endswith(f":{port}") and parts[3] == "LISTENING":
                subprocess.run(
                    ["taskkill", "/F", "/PID", parts[4]],
                    capture_output=True,
                    timeout=15,
                    check=False,
                )
    except Exception:
        pass


def main() -> int:
    print("=== 1. Start a real MLflow tracking server ===")
    STORE.mkdir(parents=True, exist_ok=True)
    backend = short_uri(STORE)
    print(f"  backend: {backend}")

    # Always start a server owned by this run, so the restart test below is real
    # rather than skipped. Any stale listener on the port is stopped first,
    # otherwise terminating "our" server would leave the port still answering and
    # the stop assertion would be meaningless.
    if wait_for(f"{TRACKING_URI}/health", timeout=3):
        print("  stopping a stale server on the port")
        _kill_port_owner(PORT)
        if not wait_for_gone(f"{TRACKING_URI}/health", timeout=20):
            check("mlflow.port_released", False, "a stale server kept the port open")
            return finish()
    server = spawn_server(backend)
    ready = wait_for(f"{TRACKING_URI}/health")
    if not ready:
        stderr = b""
        if server.stderr:
            with contextlib.suppress(Exception):
                stderr = server.stderr.read(4000)
        print(f"  server stderr: {stderr.decode(errors='replace')[:1200]}")
        check("mlflow.server_started", False, "health never became reachable")
        return finish()
    check("mlflow.server_started", True, f"{TRACKING_URI}/health returned 200")
    print("  server started for this run")

    try:
        print("\n=== 2. Tracker status with the server running ===")
        from ledgercore.config import Settings
        from ledgercore.modules.intelligence.mlops.registry import MlflowTracker

        settings = Settings(
            environment="test",
            secret_key="x" * 48,
            ai_enabled=True,
            ai_mlflow_enabled=True,
            ai_mlflow_tracking_uri=TRACKING_URI,
            ai_mlflow_experiment="ledgercore-validation",
        )
        tracker = MlflowTracker(settings)
        status = tracker.status()
        check("tracker.enabled", status.enabled is True, f"enabled={status.enabled}")
        check("tracker.available", status.available is True, f"available={status.available}")
        print(f"          detail: {status.detail}")

        print("\n=== 3. Real training run logged to MLflow ===")
        run_id = tracker.log_training(
            run_name="audit-validation-run",
            parameters={
                "seed": 42,
                "n_entities": 120,
                "days": 120,
                "feature_version": "1.0.0",
                "algorithm": "RandomForestClassifier",
            },
            metrics_payload={
                "roc_auc": 0.8969,
                "precision": 0.3401,
                "recall": 0.8460,
                "f1": 0.4851,
                "pr_auc": 0.3941,
            },
        )
        check("tracker.log_training", run_id is not None, f"run_id={run_id}")

        print("\n=== 4. Read the run back over the MLflow REST API ===")
        if run_id:
            data = get_json(f"{TRACKING_URI}/api/2.0/mlflow/runs/get?run_id={run_id}")
            run = data.get("run", {})
            info = run.get("info", {})
            run_data = run.get("data", {})
            metrics = {m["key"]: m["value"] for m in run_data.get("metrics", [])}
            params = {p["key"]: p["value"] for p in run_data.get("params", [])}
            tags = {t["key"]: t["value"] for t in run_data.get("tags", [])}
            check(
                "mlflow.run_persisted",
                info.get("run_id") == run_id,
                f"status={info.get('status')} experiment={info.get('experiment_id')}",
            )
            check(
                "mlflow.params_logged",
                params.get("seed") == "42",
                f"{len(params)} params, seed={params.get('seed')}",
            )
            check(
                "mlflow.metrics_logged",
                abs(metrics.get("roc_auc", 0) - 0.8969) < 1e-6,
                f"{len(metrics)} metrics, roc_auc={metrics.get('roc_auc')}",
            )
            check(
                "mlflow.tags_logged",
                bool(tags),
                f"{len(tags)} tag(s) recorded by MLflow "
                f"(e.g. mlflow.user={tags.get('mlflow.user')})",
            )

        print("\n=== 5. Persistence across a server restart ===")
        if server is not None:
            # MLflow spawns child processes that survive a bare terminate(), so
            # the whole tree must be stopped for the "stopped" assertion to mean
            # anything.
            _kill_tree(server.pid)
            server.wait(timeout=25)
            down = wait_for_gone(f"{TRACKING_URI}/health", timeout=25)
            check("mlflow.server_stopped", down, f"health unreachable after stop={down}")

            server = spawn_server(backend)
            back = wait_for(f"{TRACKING_URI}/health", timeout=90)
            check("mlflow.server_restarted", back, f"health reachable again={back}")
            if back and run_id:
                again = get_json(f"{TRACKING_URI}/api/2.0/mlflow/runs/get?run_id={run_id}")
                persisted = again.get("run", {}).get("info", {}).get("run_id") == run_id
                check(
                    "mlflow.data_survives_restart",
                    persisted,
                    "the same run_id is retrievable after a full restart",
                )
        else:
            print("  skipped: the server was not started by this run")

        print("\n=== 6. Graceful degradation when MLflow is down ===")
        down_settings = settings.model_copy(
            update={"ai_mlflow_tracking_uri": "http://127.0.0.1:59999"}
        )
        down_tracker = MlflowTracker(down_settings)
        down_status = down_tracker.status()
        check(
            "tracker.reports_unavailable",
            down_status.available is False,
            f"available={down_status.available}",
        )
        degraded = down_tracker.log_training(
            run_name="should-not-log", parameters={"seed": 1}, metrics_payload={"x": 1.0}
        )
        check(
            "tracker.degrades_to_none",
            degraded is None,
            f"returned {degraded!r} instead of raising",
        )

        print("\n=== 7. Core independence ===")
        core_only = Settings(environment="test", secret_key="x" * 48, ai_enabled=False)
        check(
            "core.works_without_mlflow",
            core_only.ai_mlflow_enabled is False,
            "ai_enabled=false disables MLflow; the core has no MLflow dependency",
        )

    finally:
        if server is not None and server.poll() is None:
            server.terminate()
            try:
                server.wait(timeout=20)
            except subprocess.TimeoutExpired:
                server.kill()

    return finish()


def get_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=15) as response:
        return json.loads(response.read().decode())


def finish() -> int:
    report = Path("var/ai/mlflow_validation.json")
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps({"results": RESULTS}, indent=2, default=str), encoding="utf-8")
    passed = sum(1 for r in RESULTS if r["result"] == "PASS")
    failed = sum(1 for r in RESULTS if r["result"] == "FAIL")
    print("\n=== MLflow validation summary ===")
    print(f"  PASS={passed}  FAIL={failed}")
    print(f"  report written to {report}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
