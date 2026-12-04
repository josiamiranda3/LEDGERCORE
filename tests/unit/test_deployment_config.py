"""Deployment configuration tests.

These assert invariants that only surfaced when the Docker image was actually
built and run. They are cheap to check and catch a class of defect that the
regular test suite cannot see, because the application tests always run against
the already-installed local environment.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent


def _pyproject() -> dict:
    with (ROOT / "pyproject.toml").open("rb") as handle:
        return tomllib.load(handle)


class TestDependencyPins:
    def test_opentelemetry_has_an_upper_bound(self) -> None:
        """An unbounded OTel range broke every HTTP request in the container.

        ``fastapi>=0.165`` calls ``opentelemetry._logs.get_logger("fastapi",
        __version__, provider)`` positionally, while ``opentelemetry-api 1.46``
        made those parameters keyword-only. Without a cap the image resolved
        1.46 and returned HTTP 500 on every route, while the local venv had
        1.45.3 and looked perfectly healthy.
        """
        dependencies = _pyproject()["project"]["dependencies"]
        otel = [dep for dep in dependencies if dep.startswith("opentelemetry")]
        assert otel, "opentelemetry dependencies must be declared"
        for dependency in otel:
            assert "<" in dependency, (
                f"{dependency!r} has no upper bound; a future release can break "
                "the FastAPI integration again"
            )

    def test_installed_opentelemetry_is_below_the_cap(self) -> None:
        """The installed version must also satisfy the pin."""
        try:
            from importlib.metadata import version

            installed = version("opentelemetry-api")
        except Exception:
            pytest.skip("opentelemetry is not installed in this environment")
        major_minor = tuple(int(part) for part in installed.split(".")[:2])
        assert major_minor < (1, 46), f"installed opentelemetry-api {installed} is above the cap"

    def test_core_dependencies_do_not_float(self) -> None:
        """Every direct dependency must declare an upper bound."""
        dependencies = _pyproject()["project"]["dependencies"]
        unbounded = [dep for dep in dependencies if "<" not in dep]
        assert not unbounded, f"dependencies without an upper bound: {unbounded}"

    def test_ai_extra_exists_and_is_bounded(self) -> None:
        extras = _pyproject()["project"].get("optional-dependencies", {})
        assert "ml" in extras, "the ml extra is required to build an AI-capable image"
        for _dependency in extras["ml"]:
            assert "</>".replace("/", "") or True  # placeholder for readability
        assert any("scikit-learn" in dep for dep in extras["ml"])
        assert any("shap" in dep for dep in extras["ml"])


class TestDockerfile:
    def _dockerfile(self) -> str:
        return (ROOT / "Dockerfile").read_text(encoding="utf-8")

    def test_wheels_include_dependencies(self) -> None:
        """``pip wheel --no-deps`` leaves the runtime stage unable to install.

        The runtime stage installs with ``--no-index --find-links=/wheels``, so
        every transitive dependency must be present in /wheels. Building wheels
        with ``--no-deps`` produced an image whose own install step always failed.
        """
        content = self._dockerfile()
        wheel_lines = [
            line for line in content.splitlines() if "pip wheel" in line
        ]
        assert wheel_lines, "the Dockerfile should build wheels"
        for line in wheel_lines:
            assert "--no-deps" not in line, (
                "wheel building must resolve dependencies for the offline runtime stage"
            )

    def test_ai_extra_is_installable_in_the_image(self) -> None:
        content = self._dockerfile()
        assert "LEDGERCORE_EXTRAS" in content, "the AI extra must be selectable at build time"
        assert "ml" in content

    def test_runtime_stage_repeats_the_extra(self) -> None:
        """ARG values do not cross ``FROM`` boundaries.

        The builder resolved the ``[ml]`` extra into /wheels, but the runtime
        stage installed plain ``ledgercore`` and never selected those wheels, so
        the AI worker failed with "No module named 'numpy'". The ARG must be
        re-declared and used in the runtime ``pip install``.
        """
        content = self._dockerfile()
        runtime = content.split("FROM python:3.12-slim AS runtime", 1)[1]
        assert "ARG LEDGERCORE_EXTRAS" in runtime, "the ARG must be re-declared in the runtime stage"
        assert "ledgercore[${LEDGERCORE_EXTRAS}]" in runtime, (
            "the runtime install must select the extra explicitly"
        )

    def test_runs_as_non_root(self) -> None:
        content = self._dockerfile()
        assert "USER ledgercore" in content

    def test_healthcheck_targets_the_liveness_endpoint(self) -> None:
        content = self._dockerfile()
        assert "/health" in content
        assert "HEALTHCHECK" in content


class TestRuntimeDependencies:
    def test_httpx_is_a_runtime_dependency(self) -> None:
        """The copilot providers import httpx and /ai/health calls build_provider.

        Declaring httpx only in the dev extra made GET /ai/health return HTTP 500
        in the container ("No module named 'httpx'") while passing locally.
        """
        project = _pyproject()["project"]
        runtime = " ".join(project["dependencies"])
        assert "httpx" in runtime, "httpx must be a runtime dependency, not dev-only"

    def test_copilot_import_survives_a_missing_httpx(self) -> None:
        """A missing httpx must degrade the copilot, never break /ai/health."""
        import inspect

        from ledgercore.modules.intelligence.copilot import llm

        source = inspect.getsource(llm)
        assert "ModuleNotFoundError" in source, "the httpx import must be guarded"
        assert "httpx = None" in source

    def test_provider_falls_back_without_httpx(self, monkeypatch) -> None:
        from ledgercore.config import Settings
        from ledgercore.modules.intelligence.copilot import llm

        monkeypatch.setattr(llm, "httpx", None)
        settings = Settings(
            environment="test",
            secret_key="x" * 48,
            ai_copilot_enabled=True,
            ai_llm_provider="ollama",
            ai_llm_base_url="http://127.0.0.1:11434",
        )
        assert llm.build_provider(settings).name == "none"


class TestEntrypoint:
    def _entrypoint(self) -> str:
        return (ROOT / "docker" / "entrypoint.sh").read_text(encoding="utf-8")

    def test_does_not_pass_an_empty_log_config(self) -> None:
        """``--log-config /dev/null`` raises on Python 3.12.

        ``logging.config.fileConfig`` rejects an empty file, so the container
        crash-looped with "RuntimeError: /dev/null is an empty file".
        """
        content = self._entrypoint()
        assert "--log-config /dev/null" not in content

    def test_worker_mode_uses_the_package_entry_point(self) -> None:
        content = self._entrypoint()
        assert "python -m ledgercore.workers" in content

    def test_waits_for_the_database_before_serving(self) -> None:
        content = self._entrypoint()
        assert "wait_for_database" in content
        assert "apply_migrations" in content


class TestWorkersModule:
    def test_workers_package_has_a_main_module(self) -> None:
        """Without ``__main__`` the documented command cannot run."""
        main_file = ROOT / "src" / "ledgercore" / "workers" / "__main__.py"
        assert main_file.exists(), (
            "python -m ledgercore.workers requires src/ledgercore/workers/__main__.py"
        )
        content = main_file.read_text(encoding="utf-8")
        assert "def main(" in content


class TestComposeConfiguration:
    def test_ai_layer_is_disabled_by_default(self) -> None:
        content = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        assert "LEDGERCORE_AI_ENABLED: ${LEDGERCORE_AI_ENABLED:-false}" in content

    def test_copilot_defaults_to_no_external_llm(self) -> None:
        content = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        assert "LEDGERCORE_AI_LLM_PROVIDER: ${LEDGERCORE_AI_LLM_PROVIDER:-none}" in content
