import json
from pathlib import Path
from unittest.mock import Mock

from echo_eval.judge import gui_poll, service
from echo_eval.judge.frame_selection import FrameFilterOptions
from echo_eval.judge.gui_poll import subsample_image_paths
from echo_eval.judge.mock import evaluate_gui_poll_images_mock
from echo_eval.judge.schema import parse_evaluation_passed
from echo_eval.judge.service import judge_images


def test_subsample_keeps_ends():
    paths = [f"f{i}.jpg" for i in range(20)]
    got = subsample_image_paths(paths, max_images=5)
    assert got[0] == "f0.jpg"
    assert got[-1] == "f19.jpg"
    assert len(got) == 5


def test_mock_pass(tmp_path: Path):
    img = tmp_path / "frame_001.jpg"
    img.write_bytes(b"fake")
    result = evaluate_gui_poll_images_mock([str(img)], ["出现天气"])
    data = {"result_parsed": result["parsed"]}
    assert parse_evaluation_passed(data) is True


def test_mock_fail_no_image():
    result = evaluate_gui_poll_images_mock([], ["出现天气"])
    data = {"result_parsed": result["parsed"]}
    assert parse_evaluation_passed(data) is False


def test_judge_images_writes_evaluation(tmp_path: Path):
    frames = tmp_path / "frames"
    frames.mkdir()
    (frames / "frame_001.jpg").write_bytes(b"x")
    (frames / "frame_002.jpg").write_bytes(b"y")
    data = judge_images(
        exceptions=["界面有结果"],
        run_dir=tmp_path,
        backend="mock",
        write=True,
    )
    assert data["passed"] is True
    assert (tmp_path / "evaluation.json").is_file()


def test_judge_sends_only_the_selected_frames(tmp_path: Path, monkeypatch):
    frames = tmp_path / "frames"
    frames.mkdir()
    paths = [frames / f"frame_{i:03d}.jpg" for i in range(1, 7)]
    for path in paths:
        path.write_bytes(path.name.encode())
    options = FrameFilterOptions(threshold_pct=5, protected_indices=(2,))
    selected = [paths[0], paths[2], paths[-1]]
    filter_frames = Mock(return_value=([str(path) for path in selected], len(selected)))
    monkeypatch.setattr(gui_poll, "select_changed_frames", filter_frames)
    model = Mock(return_value='[{"expectation":"页面出现结果","result":"success"},{"final_result":"整体","result":"success"}]')
    monkeypatch.setattr(gui_poll, "chat_vision", model)
    monkeypatch.setattr(service, "load_vl_eval_config", lambda: {"model_id": "test"})

    result = judge_images(
        exceptions=["页面出现结果"], run_dir=tmp_path, backend="vl", frame_filter=options,
    )

    filter_frames.assert_called_once_with([str(path.resolve()) for path in paths], options, max_images=16)
    assert result["images"] == [path.name for path in selected]
    assert result["image_count_total"] == 6 and result["image_count_used"] == 3
    assert result["image_selection"] == {
        "method": "visual_change", "threshold_pct": 5, "image_count_after_filter": 3,
    }
    content = model.call_args.args[1][0]["content"]
    assert len(content) == 4
    assert paths[1].name not in content[0]["text"]
    assert all(path.name in content[0]["text"] for path in selected)
    model.assert_called_once()


def test_vl_judge_retries_unusable_output_once(tmp_path: Path, monkeypatch):
    img = tmp_path / "frame_001.jpg"
    img.write_bytes(b"frame")
    valid = json.dumps([
        {"expectation": "进入详情", "result": "failed"},
        {"final_result": "整体", "result": "success"},
    ])
    model = Mock(side_effect=['[{"expectation":"进入详情"', valid])
    monkeypatch.setattr(gui_poll, "chat_vision", model)
    monkeypatch.setattr(service, "load_vl_eval_config", lambda: {"model_id": "test", "max_tokens": 1024})
    result = judge_images(exceptions=["进入详情"], run_dir=tmp_path, backend="vl")
    assert result["passed"] is False
    assert result["attempts"] == 2
    assert model.call_args_list[0].args[0]["max_tokens"] == 1024
    assert model.call_args_list[1].args[0]["max_tokens"] == 4096

    model.reset_mock()
    model.side_effect = ['[{"final_result":"整体","result":"success"}]', "无法输出逐条结果"]
    result = judge_images(exceptions=["进入详情"], run_dir=tmp_path, backend="vl")
    assert result["result_parsed"] is None
    assert "passed" not in result
    assert model.call_count == 2
