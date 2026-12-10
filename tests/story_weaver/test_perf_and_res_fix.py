"""測試 LLM 雙層 res 解包容錯、Embedding 單例 cache、同 RoundRunner 跨回合重用 server。"""

import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from modules.model.llm_model import OpenAILLMModel
from modules.storage import index as index_mod
from story_weaver.gm.models import GMRoundAnalysisResponse


def _sample_gm_inner():
    return {
        "summary": "詹妮弗收到可疑投資電話，阿伊莎同瑞恩正趕去阻止。",
        "branch_point": "點樣喺詹妮弗轉帳前揭穿騙徒？",
        "options": [
            {"id": "A", "title": "即場打電話向銀行核實", "predicted": "當面拆穿拉吉夫謊言"},
            {"id": "B", "title": "先報警再跟蹤拉吉夫", "predicted": "警方介入調查騙局"},
        ],
    }


def test_validate_structured_handles_normal_double_wrapped_and_unwrapped():
    inner = _sample_gm_inner()

    # 1) Normal {"res": {...}}
    normal = OpenAILLMModel._validate_structured({"res": inner}, GMRoundAnalysisResponse)
    assert normal.res.summary == inner["summary"]
    assert len(normal.res.options) == 2

    # 2) Double-wrapped {"res": {"res": {...}}} (DeepSeek V4 Flash bug)
    doubled = OpenAILLMModel._validate_structured(
        {"res": {"res": inner}}, GMRoundAnalysisResponse
    )
    assert doubled.res.summary == inner["summary"]
    assert doubled.res.branch_point == inner["branch_point"]

    # 3) Missing outer res {...}
    unwrapped = OpenAILLMModel._validate_structured(inner, GMRoundAnalysisResponse)
    assert unwrapped.res.summary == inner["summary"]

    # 4) Truly invalid payload still raises ValidationError
    with pytest.raises(ValidationError):
        OpenAILLMModel._validate_structured({"res": {"summary": "缺欄位"}}, GMRoundAnalysisResponse)


def test_openai_completion_unwraps_double_res_from_tool_call():
    inner = _sample_gm_inner()
    raw_args = json.dumps({"res": {"res": inner}}, ensure_ascii=False)

    class _FakeCompletions:
        def create(self, **kwargs):
            return SimpleNamespace(
                usage=SimpleNamespace(prompt_tokens=10, completion_tokens=20),
                choices=[SimpleNamespace(
                    message=SimpleNamespace(
                        tool_calls=[SimpleNamespace(
                            function=SimpleNamespace(arguments=raw_args)
                        )],
                        content=None,
                    )
                )],
            )

    model = object.__new__(OpenAILLMModel)
    model._model = "deepseek-v4-flash"
    model._handle = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))

    result = model._completion("analyse round", GMRoundAnalysisResponse)
    assert result.summary == inner["summary"]
    assert len(result.options) == 2


def test_hf_embedding_cache_reuses_single_instance(monkeypatch):
    created = []

    class _FakeHFEmbed:
        def __init__(self, model_name):
            self.model_name = model_name
            created.append(model_name)

    monkeypatch.setattr(index_mod, "_HF_EMBED_CACHE", {})
    monkeypatch.setattr(index_mod, "LockedHuggingFaceEmbedding", _FakeHFEmbed)

    e1 = index_mod.get_cached_hf_embedding("BAAI/bge-small-zh-v1.5")
    e2 = index_mod.get_cached_hf_embedding("BAAI/bge-small-zh-v1.5")
    e3 = index_mod.get_cached_hf_embedding("other-model")

    assert e1 is e2
    assert e1 is not e3
    assert created == ["BAAI/bge-small-zh-v1.5", "other-model"]


def test_round_runner_can_reuse_server_only_when_global_game_matches(monkeypatch, tmp_path):
    from story_weaver.gameui.round_runner import RoundRunner
    from test_gameui import FakeMaze, make_session

    folder = make_session(tmp_path, "reuse-test")
    runner = RoundRunner("reuse-test", folder, maze=FakeMaze())

    game_a = object()
    game_b = object()
    runner._server = SimpleNamespace(game=game_a, start_step=0)

    import modules.game as game_mod

    monkeypatch.setattr(game_mod, "get_game", lambda: game_a)
    assert runner._can_reuse_server() is True

    # Another story replaced the global game singleton -> must NOT reuse
    monkeypatch.setattr(game_mod, "get_game", lambda: game_b)
    assert runner._can_reuse_server() is False
