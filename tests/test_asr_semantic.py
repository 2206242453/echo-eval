import json

import pytest

from echo_eval.judge import asr_semantic as semantic


@pytest.mark.parametrize("text,actual", [
    ("点击左侧的发现", "点击左侧的“发现”。"),
    ("网易云音乐", "《网易云音乐》！"),
    ("打开芒果TV", "打开 芒果ｔｖ。"),
    ("音量调到50%", "音量调到百分之五十。"),
    ("音量增加百分之20", "音量增加２０％"),
    ("音量调到1001%", "音量调到百分之一千零一"),
    ("音量调到1,000%", "音量调到百分之一千"),
    ("亮度调到-20%", "亮度调到负百分之二十。"),
    ("亮度调到-12.5%", "亮度调到百分之负十二点五"),
    ("倍速设为1.25倍", "倍速设为一点二五倍"),
    ("倍速设为1.50倍", "倍速设为一点五倍"),
    ("倍速设为.5倍", "倍速设为零点五倍"),
    ("倍速播放设为2倍", "倍速播放设为两倍。"),
    ("点第一行第3个", "点第1行第三个"),
    ("跳到2分30秒", "跳到二分三十秒。"),
    ("播放2026年的节目", "播放二零二六年的节目"),
    ("点击第10集", "点击第十集"),
    ("把声音降低0%", "把声音降低百分之零"),
])
def test_only_numeric_expression_and_punctuation_match_locally(text, actual):
    assert semantic.classify_pair(text, actual)[0] is True
    assert semantic.classify_pair(actual, text)[0] is True


@pytest.mark.parametrize("text,actual", [
    ("打开芒果TV", "开芒果TV。"),
    ("打开网易云音乐", "开网易云音乐"),
    ("把音量调到50%", "音量调到百分之五十"),
    ("帮我静音", "静音"),
    ("大点儿声", "点声"),
    ("把声儿往上拨一格", "把声往下拨一格"),
    ("把声儿往上拨一格", "把声往上拨两格"),
    ("把声音关掉", "把声音关关掉"),
    ("点击设置", "打开设置"),
    ("调高音量", "增大音量"),
    ("点电视剧", "点击电视剧"),
    ("切歌，换下一首", "下一首。"),
    ("取消静音", "静音"),
    ("往左滑一下", "往右滑一下"),
    ("点击首排", "点击收牌"),
    ("音量调到20%", "音量调高百分之二十"),
    ("音量调到20%", "音量调到二十"),
    ("音量调到-20%", "音量调到百分之二十"),
    ("音量调到50%", "音量调到五成"),
    ("音量调到50%", "音量调到百分之十五"),
    ("音量调到50%再亮度调到30%", "音量调到百分之三十，再亮度调到百分之五十"),
    ("倍速播放设为2倍", "倍速播放设为两"),
    ("点第一个", "点第二个"),
    ("1.25倍速", "二十五倍速。"),
    ("1.25倍速", "125倍速"),
    ("1.25倍速", "一点二倍速"),
    (".5倍速", "五倍速"),
    ("播放第10、5集", "播放第十五集"),
    ("1.25倍速", "一典二五倍速"),
    ("音量调低", ""),
    ("", "。"),
])
def test_a_model_cannot_override_an_out_of_scope_difference(text, actual):
    result, = semantic.judge_pairs(
        [dict(index=1, text=text, asr_text=actual)],
        chat=lambda _: pytest.fail("No model request is allowed for this pair"),
    )
    assert result["same"] is False
    assert result["source"] == "rule"


@pytest.mark.parametrize("text,actual", [
    ("音亮调到50%", "音量调到百分之五十。"),
    ("亮渡调成三成", "亮度调成三成"),
    ("点击发献", "点击发现"),
    ("用两背速播放", "用两倍速播放"),
    ("点击选辑", "点击选集"),
    ("点首排", "点手牌"),
    ("往右划回上一页", "往右滑回上一页"),
    ("划到播客", "滑到播客"),
    ("把应用列表往下划回去", "把应用列表往下滑回去"),
])
def test_tone_matched_substitutions_are_model_candidates(text, actual):
    assert semantic.classify_pair(text, actual) is None


def test_erhua_uses_the_original_texts_for_contextual_review():
    pairs = [
        dict(index=1, text="大点儿声", asr_text="大点声。"),
        dict(index=2, text="把声儿往上拨一格", asr_text="把声往上拨1格"),
        dict(index=3, text="小点声", asr_text="小点儿声"),
        dict(index=4, text="打开儿童模式", asr_text="打开童模式"),
    ]

    def review(messages):
        assert "大点儿声" in messages[0]["content"] and "把声往上拨一格" in messages[0]["content"]
        assert json.loads(messages[1]["content"]) == {"items": pairs}
        return json.dumps({"items": [
            dict(index=1, same=True, reason="仅省略可选儿化"),
            dict(index=2, same=True, reason="仅省略可选儿化并转换数字格式"),
            dict(index=3, same=True, reason="仅增加可选儿化"),
            dict(index=4, same=False, reason="儿童模式是目标名称"),
        ]})

    answers = semantic.judge_pairs(pairs, chat=review)
    assert [answer["same"] for answer in answers] == [True, True, True, False]
    assert all(answer["source"] == "model" for answer in answers)


def test_missing_optional_pinyin_does_not_extend_the_allowlist(monkeypatch):
    def unavailable(_):
        raise ModuleNotFoundError

    monkeypatch.setattr(semantic, "_sounds", unavailable)
    assert semantic.classify_pair("音亮", "音量")[0] is False
    assert semantic.classify_pair("音量调到50%", "音量调到百分之五十")[0] is True


def test_one_text_only_call_for_candidates_only_with_original_indices(monkeypatch):
    pairs = [
        dict(index=1, text="点收藏", asr_text="点收藏"),
        dict(index=3, text="帮我静音", asr_text="静音"),
        dict(index=4, text="点击发献", asr_text="点击发现。", context="网易云音乐", passed=True),
        dict(index=5, text="点第一个", asr_text="点第1个"),
        dict(index=8, text="原速", asr_text="元素"),
    ]
    calls = []

    def send(cfg, messages, **kwargs):
        calls.append(cfg)
        assert kwargs["timeout_sec"] == 20
        assert [m["role"] for m in messages] == ["system", "user"]
        assert all(isinstance(m["content"], str) for m in messages)
        items = json.loads(messages[1]["content"])["items"]
        assert [r["index"] for r in items] == [4, 8]
        assert items[0]["context"] == "网易云音乐" and "passed" not in items[0]
        return json.dumps({"items": [
            dict(index=8, same=False, reason="意图改变"),
            dict(index=4, same=True, reason="发现与发献同音"),
        ]})

    monkeypatch.setattr(semantic, "load_vl_eval_config", lambda: {"model_id": "test"})
    monkeypatch.setattr(semantic, "chat_vision", send)
    answers = semantic.judge_pairs(pairs)
    assert len(calls) == 1 and calls[0]["model_id"] == "test"
    assert [r["index"] for r in answers] == [1, 3, 4, 5, 8]
    assert [r["same"] for r in answers] == [True, False, True, True, False]
    assert [r["source"] for r in answers] == ["exact", "rule", "model", "rule", "model"]
    assert answers[2]["reason"] == "发现与发献同音"


@pytest.mark.parametrize("raw", [
    "not json",
    '{"items":[]}',
    '{"items":[{"index":2,"same":true,"reason":"错位"}]}',
    '{"items":[{"index":1,"same":"true","reason":"错误类型"}]}',
    '{"items":[{"index":true,"same":true,"reason":"错误类型"}]}',
    '{"items":[{"index":1,"same":true,"reason":""}]}',
    '{"items":[{"index":1,"same":true,"reason":"重复"},{"index":1,"same":false,"reason":"重复"}]}',
])
def test_bad_model_responses_raise_for_worker_retry(raw):
    with pytest.raises(ValueError):
        semantic.judge_pairs([dict(index=1, text="音亮", asr_text="音量")], chat=lambda _: raw)


def test_no_model_access_for_empty_case_and_no_silent_fallback_on_timeout():
    assert semantic.judge_pairs([], chat=lambda _: pytest.fail("Unexpected model request")) == []

    def timeout(_):
        raise TimeoutError

    with pytest.raises(TimeoutError):
        semantic.judge_pairs([dict(index=3, text="音亮", asr_text="音量")], chat=timeout)


def test_cloud_batch_retry_does_not_lose_rule_results():
    from echo_eval.runner.asr_semantic import review_case

    attempts = []
    waits = []

    def unavailable(messages):
        attempts.append(json.loads(messages[1]["content"])["items"])
        raise TimeoutError

    result = review_case([
        dict(index=1, text="音量设为50%", asr_text="音量设为百分之五十。"),
        dict(index=3, text="打开芒果TV", asr_text="开芒果TV。"),
        dict(index=4, text="亮渡调成三成", asr_text="亮度调成三成。"),
    ], chat=unavailable, sleep=waits.append)
    assert waits == [1, 2]
    assert [[p["index"] for p in items] for items in attempts] == [[4], [4], [4]]
    assert result["failure"] == "TimeoutError"
    assert [(r["index"], r["same"], r["source"]) for r in result["items"]] == [
        (1, True, "rule"), (3, False, "rule"), (4, False, "fallback"),
    ]


@pytest.mark.parametrize("text_mode,transcript,differs,label", [
    (False, "音量设为百分之五十。", False, "相同"),
    (False, "开芒果TV。", True, "不同"),
    (True, "输入", True, None),
    (False, "", False, None),
])
def test_export_final_asr_label(text_mode, transcript, differs, label):
    from echo_eval.runner.run_export import _step_control_metrics, HEADERS
    metrics = _step_control_metrics({}, {}, dict(asr_text=transcript, text_differs=differs),
                                    {"input_mode": "text" if text_mode else "voice"})
    assert dict(zip(HEADERS[-len(metrics):], metrics))["ASR转写结果"] == label
