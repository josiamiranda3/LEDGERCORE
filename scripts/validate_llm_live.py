"""Live LLM integration probe for the Financial Intelligence Copilot.

This script exercises the **real** Ollama HTTP API through the application's own
provider abstraction, then through the copilot service, and records actual
latencies and responses.

It never modifies financial data: every call goes through read-only tools.

Usage::

    python scripts/validate_llm_live.py
    python scripts/validate_llm_live.py --model qwen2.5:1.5b
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

os.environ.setdefault(
    "LEDGERCORE_DATABASE_URL",
    "postgresql+psycopg://ledgercore:ledgercore_dev@127.0.0.1:55432/ledgercore",
)
os.environ.setdefault("LEDGERCORE_LOG_LEVEL", "ERROR")
os.environ.setdefault("LEDGERCORE_LOG_JSON", "false")

RESULTS: list[tuple[str, str, str]] = []


def record(component: str, status: str, evidence: str) -> None:
    RESULTS.append((component, status, evidence))
    marker = {"PASS": "PASS", "FAIL": "FAIL", "BLOCKED": "BLOCK", "SKIP": "SKIP"}.get(status, status)
    print(f"  [{marker:5}] {component}: {evidence}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default="qwen2.5:1.5b")
    parser.add_argument("--base-url", default="http://127.0.0.1:11434")
    args = parser.parse_args()

    print("\n=== 1. Ollama reachability ===")
    import httpx

    try:
        with httpx.Client(timeout=5.0) as client:
            tags = client.get(f"{args.base_url}/api/tags")
        tags.raise_for_status()
        models = [m["name"] for m in tags.json().get("models", [])]
        record("ollama.service", "PASS", f"reachable, {len(models)} model(s)")
        print(f"          models: {', '.join(models)}")
    except Exception as exc:
        record("ollama.service", "BLOCKED", f"{type(exc).__name__}: {exc}")
        return finish()

    if args.model not in models:
        record("ollama.model", "BLOCKED", f"{args.model} not present locally")
        return finish()
    record("ollama.model", "PASS", args.model)

    print("\n=== 2. Provider abstraction (OllamaProvider) ===")
    from ledgercore.config import Settings
    from ledgercore.modules.intelligence.copilot.llm import LLMMessage, OllamaProvider

    settings = Settings(
        environment="test",
        secret_key="x" * 48,
        ai_enabled=True,
        ai_copilot_enabled=True,
        ai_llm_provider="ollama",
        ai_llm_model=args.model,
        ai_llm_base_url=args.base_url,
        ai_llm_timeout_seconds=120.0,
        ai_llm_max_tokens=128,
    )
    provider = OllamaProvider(settings)
    if not provider.is_available():
        record("provider.is_available", "FAIL", "provider reported unavailable")
        return finish()
    record("provider.is_available", "PASS", "True")

    started = time.perf_counter()
    try:
        response = provider.complete(
            [LLMMessage(role="user", content="Reply with exactly: LEDGERCORE_OK")],
            temperature=0.0,
            max_tokens=32,
        )
        elapsed = (time.perf_counter() - started) * 1000
        text = (response.content or "").strip()
        record(
            "provider.complete",
            "PASS" if text else "FAIL",
            f"{elapsed:.0f} ms, model={response.model}, reply={text[:60]!r}",
        )
        print(f"          full content: {response.content!r}")
    except Exception as exc:
        record("provider.complete", "FAIL", f"{type(exc).__name__}: {exc}")
        return finish()

    print("\n=== 3. Provider timeout handling ===")
    short = OllamaProvider(
        settings.model_copy(update={"ai_llm_timeout_seconds": 0.001})
    )
    started = time.perf_counter()
    try:
        short.complete(
            [LLMMessage(role="user", content="Write a long essay about ledgers")],
            max_tokens=512,
        )
        elapsed = (time.perf_counter() - started) * 1000
        record("provider.timeout", "FAIL", f"no timeout raised after {elapsed:.0f} ms")
    except Exception as exc:
        elapsed = (time.perf_counter() - started) * 1000
        record("provider.timeout", "PASS", f"raised {type(exc).__name__} after {elapsed:.0f} ms")

    print("\n=== 4. Provider failure handling (bad endpoint) ===")
    broken = OllamaProvider(
        settings.model_copy(update={"ai_llm_base_url": "http://127.0.0.1:11435"})
    )
    record("provider.bad_endpoint.available", "PASS" if not broken.is_available() else "FAIL",
           f"is_available={broken.is_available()}")
    try:
        broken.complete([LLMMessage(role="user", content="hi")])
        record("provider.bad_endpoint.complete", "FAIL", "no exception raised")
    except Exception as exc:
        record("provider.bad_endpoint.complete", "PASS", f"raised {type(exc).__name__}")

    print("\n=== 5. build_provider selection ===")
    from ledgercore.modules.intelligence.copilot.llm import build_provider

    selected = build_provider(settings)
    record("build_provider.ollama", "PASS" if selected.name == "ollama" else "FAIL",
           f"selected={selected.name}")

    disabled = build_provider(settings.model_copy(update={"ai_copilot_enabled": False}))
    record("build_provider.disabled", "PASS" if disabled.name == "none" else "FAIL",
           f"selected={disabled.name}")

    unavailable = build_provider(
        settings.model_copy(update={"ai_llm_base_url": "http://127.0.0.1:11435"})
    )
    record("build_provider.fallback", "PASS" if unavailable.name == "none" else "FAIL",
           f"selected={unavailable.name} (expected deterministic fallback)")

    print("\n=== 6. Copilot end-to-end with a live LLM ===")
    from sqlalchemy import select

    from ledgercore.modules.intelligence.adapters import build_reader
    from ledgercore.modules.intelligence.copilot.service import CopilotService
    from ledgercore.modules.organizations.models import Organization
    from ledgercore.shared.database import build_engine, configure_database, session_scope

    engine = build_engine(settings)
    configure_database(engine)

    with session_scope() as session:
        organization = session.execute(select(Organization)).scalars().first()
        if organization is None:
            record("copilot.e2e", "BLOCKED", "no organization in the database; run `cli seed --demo`")
            return finish()
        org_id = organization.id
        print(f"          tenant: {organization.slug}")

        copilot = CopilotService(session, settings)
        conversation = copilot.create_conversation(
            organization_id=org_id, user_id=None, title="LLM validation"
        )
        session.flush()

        reader = build_reader(session)
        started = time.perf_counter()
        answer = copilot.ask(
            organization_id=org_id,
            conversation_id=conversation.id,
            question="How many transactions were completed in the last 7 days? Answer briefly.",
            reader=reader,
            permissions=frozenset(
                {"report:read", "transaction:read", "risk:read", "account:read"}
            ),
        )
        elapsed = (time.perf_counter() - started) * 1000
        session.commit()

        record(
            "copilot.e2e",
            "PASS" if answer.provider == "ollama" and answer.content else "FAIL",
            f"provider={answer.provider} model={answer.model} tools={answer.total_tool_calls} "
            f"latency={elapsed:.0f} ms",
        )
        print(f"          answer ({len(answer.content)} chars): {answer.content[:400]}")
        print(f"          tool_results: {[r.tool for r in answer.tool_results]}")
        print(f"          citations: {answer.citations}")

    print("\n=== 7. Copilot with LLM disabled (deterministic path) ===")
    with session_scope() as session:
        organization = session.execute(select(Organization)).scalars().first()
        org_id = organization.id
        det_settings = settings.model_copy(update={"ai_llm_provider": "none"})
        copilot = CopilotService(session, det_settings)
        conversation = copilot.create_conversation(organization_id=org_id, user_id=None)
        session.flush()
        reader = build_reader(session)
        started = time.perf_counter()
        answer = copilot.ask(
            organization_id=org_id,
            conversation_id=conversation.id,
            question="What is the transaction volume?",
            reader=reader,
            permissions=frozenset({"report:read", "transaction:read"}),
        )
        elapsed = (time.perf_counter() - started) * 1000
        session.commit()
        record(
            "copilot.deterministic",
            "PASS" if answer.provider == "none" and answer.content else "FAIL",
            f"provider={answer.provider} latency={elapsed:.0f} ms",
        )

    print("\n=== 8. Inference latency sample (n=3) ===")
    latencies: list[float] = []
    for index in range(3):
        started = time.perf_counter()
        try:
            provider.complete(
                [LLMMessage(role="user", content=f"Say OK. Attempt {index}.")],
                max_tokens=16,
            )
            latencies.append((time.perf_counter() - started) * 1000)
        except Exception:
            pass
    if latencies:
        mean = sum(latencies) / len(latencies)
        record(
            "llm.latency",
            "PASS",
            f"n={len(latencies)} mean={mean:.0f} ms min={min(latencies):.0f} max={max(latencies):.0f}",
        )

    return finish()


def finish() -> int:
    print("\n===== LLM validation summary =====")
    passed = sum(1 for _, s, _ in RESULTS if s == "PASS")
    failed = sum(1 for _, s, _ in RESULTS if s == "FAIL")
    blocked = sum(1 for _, s, _ in RESULTS if s == "BLOCKED")
    for component, status, evidence in RESULTS:
        print(f"  {status:7} {component:34} {evidence}")
    print(f"\n  PASS={passed}  FAIL={failed}  BLOCKED={blocked}")

    report = Path("var/ai/llm_validation.json")
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(
        json.dumps(
            {"results": [{"component": c, "status": s, "evidence": e} for c, s, e in RESULTS]},
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"  report written to {report}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
