import asyncio
import json
import multiprocessing
import sqlite3
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from pydantic import ValidationError

from src.config import Settings, settings
from src.services import embedding_budget as budget
from src.services import embeddings


def test_concurrent_processes_and_restart_share_one_allowance(tmp_path):
    path = tmp_path / "usage.sqlite3"
    budget.init_ledger(path, {"migration": 6})
    # Spawn only the ledger method. Importing the test module in a child
    # would load application settings outside the pytest environment.
    ledger = budget.BudgetLedger(path, "migration", 6)
    with ProcessPoolExecutor(2, mp_context=multiprocessing.get_context("spawn")) as workers:
        calls = [workers.submit(ledger.reserve, 4) for _ in range(2)]
        errors = [call.exception(timeout=15) for call in calls]
        assert errors.count(None) == 1
        assert sum(isinstance(e, budget.EmbeddingBudgetError) for e in errors) == 1

    ledger_after_restart = budget.BudgetLedger(path, "migration", 6)
    with pytest.raises(budget.EmbeddingBudgetError, match="cannot cover"):
        ledger_after_restart.reserve(3)
    ledger_after_restart.reserve(2)
    with pytest.raises(budget.EmbeddingBudgetError, match="cannot cover"):
        ledger_after_restart.reserve(1)


def test_missing_corrupt_or_unenrolled_db_cannot_admit(tmp_path):
    path = tmp_path / "usage.sqlite3"
    ledger = budget.BudgetLedger(path, "migration", 6)
    with pytest.raises(budget.EmbeddingBudgetError, match="unavailable"):
        ledger.reserve(1)
    assert not path.exists()
    path.write_bytes(b"bad database")
    with pytest.raises(budget.EmbeddingBudgetError, match="unavailable"):
        ledger.reserve(1)
    assert path.read_bytes() == b"bad database"

    path.unlink()
    budget.init_ledger(path, {"weekly": 10, "migration": 7})
    with pytest.raises(budget.EmbeddingBudgetError, match="enrollment"):
        ledger.reserve(1)
    with pytest.raises(FileExistsError):
        budget.init_ledger(path, {"migration": 6})
    with pytest.raises(budget.EmbeddingBudgetError, match="enrollment"):
        ledger.reserve(1)


def test_fleet_switch_retires_old_workers_and_preserves_every_reservation(tmp_path):
    path = tmp_path / "usage.sqlite3"
    budget.init_ledger(path, {"migration": 20, "weekly": 10})
    old = budget.BudgetLedger(path, "migration", 20)
    new = budget.BudgetLedger(path, "weekly", 10)
    pending = old.reserve(6)
    with pytest.raises(budget.EmbeddingBudgetError, match="enrollment"):
        new.reserve(1)
    budget.activate_weekly(path)
    new.reserve(10)
    old.reconcile(pending, _usage(3), 6)
    assert _spent(path) == 3
    budget.activate_weekly(path)
    for worker in (old, budget.BudgetLedger(path, "migration", 20)):
        with pytest.raises(budget.EmbeddingBudgetError, match="enrollment"):
            worker.reserve(1)
    with pytest.raises(budget.EmbeddingBudgetError, match="cannot cover"):
        new.reserve(1)


def test_migration_only_enrollment_cannot_switch_or_reset(tmp_path):
    path = tmp_path / "usage.sqlite3"
    budget.init_ledger(path, {"migration": 4})
    old = budget.BudgetLedger(path, "migration", 4)
    old.reserve(4)
    with pytest.raises(budget.EmbeddingBudgetError, match="no weekly"):
        budget.activate_weekly(path)
    with pytest.raises(budget.EmbeddingBudgetError, match="cannot cover"):
        old.reserve(1)


def test_weekly_uses_madrid_mondays_and_migration_never_resets(tmp_path, monkeypatch, caplog):
    # The summer reset is 22:00 UTC on Sunday. The Monday after the
    # autumn clock change starts an hour later in UTC.
    class Clock(datetime):
        current = datetime(2026, 10, 18, 21, 59, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz):
            return cls.current.astimezone(tz)

    monkeypatch.setattr(budget, "datetime", Clock)
    path = tmp_path / "usage.sqlite3"
    budget.init_ledger(path, {"migration": 2, "weekly": 10})
    one_off = budget.BudgetLedger(path, "migration", 2)
    weekly = budget.BudgetLedger(path, "weekly", 10)
    one_off.reserve(2)
    budget.activate_weekly(path)
    reservation = weekly.reserve(5)
    weekly.reserve(5)
    with pytest.raises(budget.EmbeddingBudgetError, match="Monday"):
        weekly.reserve(1)
    assert caplog.text.count("reached 50%") == 1

    Clock.current = Clock.current.replace(hour=22, minute=0)
    assert budget._weekly_period() == "weekly:2026-10-19"
    weekly.reserve(10)
    assert caplog.text.count("reached 50%") == 2

    # A previous-week reconciliation gives the current week no headroom.
    weekly.reconcile(reservation, _usage(1), 5)
    weekly.reconcile(reservation, _usage(1), 5)
    with pytest.raises(budget.EmbeddingBudgetError, match="cannot cover"):
        weekly.reserve(1)

    Clock.current = datetime(2026, 10, 25, 22, 59, tzinfo=timezone.utc)
    assert budget._weekly_period() == "weekly:2026-10-19"
    with pytest.raises(budget.EmbeddingBudgetError, match="cannot cover"):
        weekly.reserve(1)
    Clock.current = Clock.current.replace(hour=23, minute=0)
    assert budget._weekly_period() == "weekly:2026-10-26"
    weekly.reserve(10)
    with pytest.raises(budget.EmbeddingBudgetError, match="enrollment"):
        one_off.reserve(1)


def _usage(tokens, model=budget.SMALL):
    return {"model": model, "usage": {"prompt_tokens": tokens, "total_tokens": tokens}}


def _response(inputs, usage):
    return httpx.Response(200, json={
        "data": [{"index": n, "embedding": [1.0]} for n in range(len(inputs))],
        **usage,
    })


@pytest.fixture
def configured(tmp_path, monkeypatch):
    path = tmp_path / "usage.sqlite3"
    for field, value in {
        "embedding_provider": "openai",
        "openai_api_key": "test-key",
        "openai_base_url": budget.BASE_URL,
        "openai_embedding_model": budget.SMALL,
        "embedding_dimensions": 1,
        "openai_embedding_budget_db": path,
        "openai_embedding_budget_mode": "migration",
        "embedding_query_instruction": "é",
    }.items():
        monkeypatch.setattr(settings, field, value)
    monkeypatch.setattr(embeddings.OpenAIProvider, "BASE_DELAY", 0)

    def enroll(tokens, mode="migration"):
        monkeypatch.setattr(settings, "openai_embedding_budget_mode", mode)
        monkeypatch.setattr(settings, "openai_embedding_budget_usd", Decimal(tokens) / 50_000_000)
        budget.init_ledger(path, {mode: tokens})
        return path

    return enroll


def _spent(path):
    with closing(sqlite3.connect(path)) as db:
        return db.execute("SELECT spent FROM periods WHERE period='migration'").fetchone()[0]


async def test_query_and_index_batches_share_reservations_then_reconcile(configured, monkeypatch):
    path = configured(7)
    sent = []

    async def fake_provider(request):
        inputs = json.loads(request.content)["input"]
        sent.append(inputs)
        # Observe the committed reservation from a different connection
        # while the attempted network operation is in flight.
        assert _spent(path) == (3 if len(sent) == 1 else 7)
        return _response(inputs, _usage(len(inputs)))

    async with httpx.AsyncClient(transport=httpx.MockTransport(fake_provider)) as client:
        monkeypatch.setattr(embeddings, "_openai_client", lambda: client)
        assert await embeddings.get_embedding("q", kind="query") == [1.0]
        assert _spent(path) == 1
        assert await embeddings.get_embeddings_batch(["abc", "def"], kind="document") == [[1.0], [1.0]]
        assert _spent(path) == 3
        with pytest.raises(budget.EmbeddingBudgetError, match="Keyword search"):
            await embeddings.get_embedding("abc", kind="query")
        assert sent == [["éq"], ["abc", "def"]]


async def test_multiple_slices_must_fit_before_an_unusable_first_post(configured, monkeypatch):
    path = configured(4)
    monkeypatch.setattr(embeddings.OpenAIProvider, "OPENAI_BATCH_LIMIT", 2)
    provider = Mock(side_effect=AssertionError("partial work should never reach the provider"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        monkeypatch.setattr(embeddings, "_openai_client", lambda: client)
        for _ in range(2):
            with pytest.raises(budget.EmbeddingBudgetError, match="cannot cover"):
                await embeddings.get_embeddings_batch(["aa", "é", "abc"], kind="document")
    provider.assert_not_called()
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT COUNT(*) FROM reservations").fetchone()[0] == 0


@pytest.mark.parametrize("concurrent", [False, True])
async def test_each_slice_still_reserves_its_own_attempt(configured, monkeypatch, concurrent):
    path = configured(7)
    monkeypatch.setattr(embeddings.OpenAIProvider, "OPENAI_BATCH_LIMIT", 2)
    sent = []

    async def record(request):
        inputs = json.loads(request.content)["input"]
        sent.append(inputs)
        assert _spent(path) == (4 if len(sent) == 1 else 5)
        if concurrent:
            # Another worker reserves the balance before this response settles.
            budget.BudgetLedger(path, "migration", 7).reserve(3)
        return _response(inputs, _usage(len(inputs)))

    async with httpx.AsyncClient(transport=httpx.MockTransport(record)) as client:
        monkeypatch.setattr(embeddings, "_openai_client", lambda: client)
        texts = ["aa", "é", "abc"]
        if concurrent:
            for _ in range(2):
                with pytest.raises(budget.EmbeddingBudgetError, match="cannot cover"):
                    await embeddings.get_embeddings_batch(texts, kind="document")
            assert sent == [texts[:2]]
            assert _spent(path) == 5
        else:
            assert len(await embeddings.get_embeddings_batch(texts, kind="document")) == 3
            assert sent == [texts[:2], texts[2:]]
            assert _spent(path) == 3


async def test_unavailable_ledger_or_changed_model_cannot_post(configured, monkeypatch):
    path = configured(40)
    provider = Mock(side_effect=AssertionError("a refused request reached the provider"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        monkeypatch.setattr(embeddings, "_openai_client", lambda: client)
        with monkeypatch.context() as change:
            change.setattr(settings, "openai_embedding_model", "other-model")
            with pytest.raises(budget.EmbeddingBudgetError, match="price"):
                await embeddings.get_embedding("query", kind="query")
        # A lost ledger must never be recreated implicitly as a fresh allowance.
        path.rename(path.with_suffix(".offline"))
        with pytest.raises(budget.EmbeddingBudgetError, match="unavailable"):
            await embeddings.get_embedding("query", kind="query")
        assert not path.exists()
        provider.assert_not_called()


@pytest.mark.parametrize("first_result", ["timeout", "429", "500"])
async def test_each_retry_reserves_and_keeps_uncertain_attempt(configured, monkeypatch, first_result):
    path = configured(9)
    attempts = 0

    async def fake_provider(request):
        nonlocal attempts
        attempts += 1
        assert _spent(path) == 4 * attempts
        if attempts == 1:
            if first_result == "timeout":
                raise httpx.ReadTimeout("fake ambiguous timeout", request=request)
            return httpx.Response(int(first_result))
        return _response(["abcd"], _usage(2))

    async with httpx.AsyncClient(transport=httpx.MockTransport(fake_provider)) as client:
        monkeypatch.setattr(embeddings, "_openai_client", lambda: client)
        assert await embeddings.get_embeddings_batch(["abcd"], kind="document") == [[1.0]]
        with pytest.raises(budget.EmbeddingBudgetError, match="cannot cover"):
            await embeddings.get_embeddings_batch(["abcd"], kind="document")
    assert attempts == 2
    assert _spent(path) == 6


async def test_retry_cannot_post_when_only_first_attempt_fits(configured, monkeypatch):
    path = configured(4)
    attempts = 0

    async def fake_provider(request):
        nonlocal attempts
        attempts += 1
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(fake_provider)) as client:
        monkeypatch.setattr(embeddings, "_openai_client", lambda: client)
        with pytest.raises(budget.EmbeddingBudgetError, match="cannot cover"):
            await embeddings.get_embeddings_batch(["abcd"], kind="document")
    assert attempts == 1
    assert _spent(path) == 4


@pytest.mark.parametrize("usage", [
    {"model": budget.SMALL},
    _usage(0),
    _usage(True),
    _usage(1.0),
    _usage(5),
    {"model": budget.SMALL, "usage": {"prompt_tokens": 1, "total_tokens": 2}},
])
async def test_invalid_usage_never_releases_the_reservation(configured, monkeypatch, usage):
    path = configured(4)
    transport = httpx.MockTransport(lambda request: _response(["abcd"], usage))
    async with httpx.AsyncClient(transport=transport) as client:
        monkeypatch.setattr(embeddings, "_openai_client", lambda: client)
        assert await embeddings.get_embeddings_batch(["abcd"], kind="document") == [[1.0]]
    assert _spent(path) == 4


async def test_cancellation_keeps_reservation_after_restart(configured, monkeypatch):
    path = configured(4)
    started = asyncio.Event()

    async def fake_provider(request):
        started.set()
        await asyncio.Future()

    async with httpx.AsyncClient(transport=httpx.MockTransport(fake_provider)) as client:
        monkeypatch.setattr(embeddings, "_openai_client", lambda: client)
        attempt = asyncio.create_task(embeddings.get_embeddings_batch(["abcd"], kind="document"))
        await asyncio.wait_for(started.wait(), 2)
        attempt.cancel()
        with pytest.raises(asyncio.CancelledError):
            await attempt
    assert _spent(path) == 4
    with pytest.raises(budget.EmbeddingBudgetError, match="cannot cover"):
        budget.BudgetLedger(path, "migration", 4).reserve(1)


async def test_index_recovers_at_weekly_reset(configured, monkeypatch, caplog):
    path = configured(40, "weekly")
    period = "weekly:2026-10-19"
    monkeypatch.setattr(budget, "_weekly_period", lambda: period)
    budget.BudgetLedger(path, "weekly", 40).reserve(40)
    note = SimpleNamespace(
        id=1, title="Example", tags=[], file_path="example.md",
        content_hash="new", embedded_content_hash="old",
    )
    session = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(scalar=lambda: None)),
        add=Mock(),
        flush=AsyncMock(),
    )
    provider = Mock(side_effect=lambda request: _response(
        json.loads(request.content)["input"], _usage(5)
    ))

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        monkeypatch.setattr(embeddings, "_openai_client", lambda: client)
        refused = await embeddings.embed_note(session, note, "Synthetic note content")
        assert refused.outcome == embeddings.NoteEmbedOutcome.PROVIDER_FAILED
        assert refused.failure.budget_paused
        assert note.file_path not in caplog.text
        assert note.embedded_content_hash == "old"
        session.execute.assert_not_awaited()
        provider.assert_not_called()

        period = "weekly:2026-10-26"
        completed = await embeddings.embed_note(session, note, "Synthetic note content")
        assert completed.outcome == embeddings.NoteEmbedOutcome.EMBEDDED
        assert note.embedded_content_hash == "new"
        session.add.assert_called_once()
        provider.assert_called_once()


@pytest.mark.parametrize("overrides", [
    {"openai_embedding_budget_mode": None},
    {"openai_embedding_budget_db": Path("relative.sqlite3")},
    {"openai_embedding_budget_usd": Decimal("0.000000001")},
    {"openai_embedding_model": "different-model"},
    {"openai_base_url": "https://example.test/v1"},
])
def test_config_refuses_partial_or_unpriced_mode(tmp_path, overrides):
    fields = {
        "embedding_provider": "openai",
        "openai_api_key": "test-key",
        "openai_embedding_budget_db": tmp_path / "usage.sqlite3",
        "openai_embedding_budget_mode": "weekly",
        "openai_embedding_budget_usd": Decimal("1.2"),
    }
    with pytest.raises(ValidationError, match="(?i)(embedding budget|EMBEDDING_BUDGET)"):
        Settings(**(fields | overrides))


def test_mixed_models_preserve_v2_charges_and_cannot_release_another_rate(tmp_path):
    path = tmp_path / "ledger"
    budget.init_ledger(path, {"migration": 100})
    small = budget.BudgetLedger(path, "migration", 100)
    large = budget.BudgetLedger(path, "migration", 100, budget.LARGE)
    original = small.reserve(35)
    current = large.reserve(10)
    assert _spent(path) == 100
    with pytest.raises(budget.EmbeddingBudgetError, match="cannot cover"):
        small.reserve(1)
    small.reconcile(current, _usage(1), 10)
    large.reconcile(original, _usage(1, budget.LARGE), 35)
    large.reconcile(current, _usage(1), 10)
    large.reconcile(current, _usage(1, budget.LARGE), 11)
    assert _spent(path) == 100
    # A late Small reply, then a late Large reply with an odd token count.
    small.reconcile(original, _usage(5), 35)
    large.reconcile(current, _usage(3, budget.LARGE), 10)
    large.reconcile(current, _usage(3, budget.LARGE), 10)
    assert _spent(path) == 5 + 20
    budget.BudgetLedger(path, "migration", 100).reserve(75)
    assert _spent(path) == 100


def test_large_weekly_limit_rounds_down_and_warns_once(tmp_path, caplog):
    path = tmp_path / "ledger"
    limit = budget.allowance_units(Decimal("0.20"))
    budget.init_ledger(path, {"weekly": limit})
    ledger = budget.BudgetLedger(path, "weekly", limit, budget.LARGE)
    ledger.reserve(769_230)
    assert "reached 50%" not in caplog.text
    ledger.reserve(1)
    ledger.reserve(769_230)
    assert caplog.text.count("reached 50%") == 1
    with pytest.raises(budget.EmbeddingBudgetError, match="Monday"):
        ledger.reserve(1)
    assert caplog.messages.count("embedding_budget_refused local") == 1


def test_concurrent_models_cannot_exceed_one_limit(tmp_path):
    path = tmp_path / "usage.sqlite3"
    budget.init_ledger(path, {"migration": 13})
    small = budget.BudgetLedger(path, "migration", 13)
    large = budget.BudgetLedger(path, "migration", 13, budget.LARGE)
    with ProcessPoolExecutor(2, mp_context=multiprocessing.get_context("spawn")) as workers:
        calls = [workers.submit(ledger.reserve, 2) for ledger in (small, large)]
        errors = [call.exception(timeout=15) for call in calls]
    assert errors.count(None) == 1
    assert sum(isinstance(e, budget.EmbeddingBudgetError) for e in errors) == 1
    assert _spent(path) == (2 if errors[0] is None else 13)


async def test_large_multibatch_rounds_each_slice_before_first_purchase(configured, monkeypatch):
    configured(20)
    monkeypatch.setattr(settings, "openai_embedding_model", budget.LARGE)
    monkeypatch.setattr(embeddings.OpenAIProvider, "OPENAI_BATCH_LIMIT", 1)
    provider = Mock(side_effect=AssertionError("partial work"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        monkeypatch.setattr(embeddings, "_openai_client", lambda: client)
        with pytest.raises(budget.EmbeddingBudgetError, match="cannot cover"):
            await embeddings.get_embeddings_batch(["a", "b", "c"], kind="document")
    provider.assert_not_called()


async def test_large_retries_and_queries_use_the_same_rate(configured, monkeypatch):
    path = configured(70)
    monkeypatch.setattr(settings, "openai_embedding_model", budget.LARGE)
    monkeypatch.setattr(settings, "embedding_dimensions", 3072)
    attempts = []

    def respond(request):
        payload = json.loads(request.content)
        assert payload["dimensions"] == 3072 and payload["model"] == budget.LARGE
        attempts.append(payload["input"])
        if len(attempts) == 1:
            return httpx.Response(500)
        return httpx.Response(200, json={
            "data": [{"index": 0, "embedding": [0.125] * 3072}],
            **_usage(1, budget.LARGE),
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(embeddings, "_openai_client", lambda: client)
        assert len(await embeddings.get_embedding("q", kind="query")) == 3072
        assert _spent(path) == 20 + 7
        assert len((await embeddings.get_embeddings_batch(["abc"], kind="document"))[0]) == 3072
        assert _spent(path) == 20 + 7 + 7
        with pytest.raises(budget.EmbeddingBudgetError, match="cannot cover"):
            await embeddings.get_embeddings_batch(["abcdef"], kind="document")
    assert attempts == [["éq"], ["éq"], ["abc"]]


@pytest.mark.parametrize("kind", ["query", "document"])
@pytest.mark.parametrize("model,vector,width", [
    (budget.SMALL, [0.5], 1), (None, [0.5], 1), (budget.LARGE, [0.5, 0.6], 1),
    (budget.LARGE, [True], 1),
    pytest.param(budget.LARGE, [0.0] * 3072, 3072, id="zero"),
    pytest.param(budget.LARGE, [1e-60] * 3072, 3072, id="underflow"),
    pytest.param(budget.LARGE, [1e30] * 3072, 3072, id="overflow"),
    pytest.param(budget.SMALL, [70_000.0] + [0.0] * 1535, 1536, id="halfvec-overflow"),
    pytest.param(budget.SMALL, [1e-10] * 1536, 1536, id="halfvec-zero"),
])
async def test_bad_vector_or_model_is_not_used_or_refunded(configured, monkeypatch, model, vector, width, kind):
    path = configured(100)
    requested = budget.SMALL if width == 1536 else budget.LARGE
    monkeypatch.setattr(settings, "openai_embedding_model", requested)
    monkeypatch.setattr(settings, "embedding_dimensions", width)
    monkeypatch.setattr(settings, "embedding_query_instruction", "")
    body = {"data": [{"index": 0, "embedding": vector}], **_usage(1, model)}
    provider = Mock(return_value=httpx.Response(200, json=body))
    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        monkeypatch.setattr(embeddings, "_openai_client", lambda: client)
        with pytest.raises(budget.EmbeddingBudgetError, match="model or vector"):
            if kind == "query":
                await embeddings.get_embedding("abc", kind="query")
            else:
                await embeddings.get_embeddings_batch(["abc"], kind="document")
    provider.assert_called_once()
    assert _spent(path) == budget.charge_units(requested, 3)


@pytest.mark.parametrize("code", [
    "quota_type", "api_key_spend_limit_exceeded", "insufficient_quota", "project_spend_limit_exceeded",
    "organization_spend_limit_exceeded", "organization_usage_limit_exceeded",
])
async def test_confirmed_hard_stop_does_not_retry(configured, monkeypatch, code, caplog):
    path = configured(100)
    error = {"code": "other", "type": "insufficient_quota"} if code == "quota_type" else {"code": code}
    provider = Mock(return_value=httpx.Response(429, json={"error": error}))
    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        monkeypatch.setattr(embeddings, "_openai_client", lambda: client)
        with pytest.raises(budget.EmbeddingBudgetError, match="spend or credit"):
            await embeddings.get_embedding("q", kind="query")
    provider.assert_called_once()
    assert caplog.messages.count("embedding_budget_refused provider") == 1
    assert _spent(path) == 3
