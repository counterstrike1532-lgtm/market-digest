"""Общий сброс состояния brain.py между тестами (T13a).

brain.rank()/_call() мутируют модульные счётчики (квота, флаг деградации rank)
напрямую, не через monkeypatch - без сброса между файлами один тест мог
незаметно утечь состояние в другой. Конкретный случай, который это ловит:
test_degraded.py гоняет настоящий brain.rank() и выставляет
_last_rank_degraded=True; test_main.py подменяет саму brain.rank целиком
lambda-моком и никогда не трогает этот флаг явно - без сброса main.main()
в test_main.py читал бы устаревшее True от предыдущего теста другого файла.
"""
from __future__ import annotations

import pytest

from src import brain, hugs_workflow, verify


@pytest.fixture(autouse=True)
def _reset_brain_module_state():
    brain._requests_made = 0
    brain._successful_calls = 0
    brain._quota_refusals = 0
    brain._day_exhausted = set()
    brain._last_model = None
    brain._last_rank_degraded = False
    yield


@pytest.fixture(autouse=True)
def _isolate_state_paths(monkeypatch, tmp_path):
    ledger_path = tmp_path / "entity_ledger.json"
    history_path = tmp_path / "single_topic_history.json"
    monkeypatch.setattr(verify, "_DEFAULT_ENTITY_LEDGER_PATH", ledger_path)
    monkeypatch.setattr(verify, "ENTITY_LEDGER_PATH", ledger_path)
    monkeypatch.setattr(brain, "_DEFAULT_SINGLE_TOPIC_HISTORY_PATH", history_path)
    monkeypatch.setattr(brain, "SINGLE_TOPIC_HISTORY_PATH", history_path)
    monkeypatch.setattr(hugs_workflow, "HUGS_DRAFT2_HISTORY_PATH", history_path)
    yield
