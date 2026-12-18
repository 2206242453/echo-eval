import json
from unittest.mock import Mock

import pytest

from echo_eval.device.adb import AdbTimeoutError
from echo_eval.device.media_session import is_video_step, parse_video_session, read_video_session

PACKAGE = "com.example.video"


def session(title="目标影片", package=PACKAGE, state="PLAYING(3)", active="true"):
    return (
        f"    package={package}\r\n    active={active}\r\n"
        f"    state=PlaybackState {{state={state}, position=1200, buffered position=9000, "
        "speed=1.0, updated=321, actions=1024, custom actions=[{title=不应保留}]}\r\n"
        f"    metadata: size=5, description={title}, 第十集, null\r\n"
    )


def test_media_selects_target_playing_session_and_limits_metadata():
    dump = (session("其他应用", PACKAGE + ".other") + session("已暂停", state="PAUSED(2)")
            + session("失效", active="false") + session() + session("后台音乐", "music"))
    assert parse_video_session(dump, PACKAGE) == {
        "package": PACKAGE, "status": "playing", "title": "目标影片", "subtitle": "第十集",
        "position_ms": 1200, "updated_ms": 321,
    }


@pytest.mark.parametrize("dump,status", [
    (session() + session("另一部"), "ambiguous"),
    (session(active="false"), "inactive"),
    (session(package="music"), "other_app"),
    ("Permission Denial", "unavailable"),
    ("", "unavailable"),
    (session().split("metadata:")[0] + session("无关", "other"), "playing"),
])
def test_unusable_or_missing_metadata_never_borrows_a_title(dump, status):
    sample = parse_video_session(dump, PACKAGE)
    assert sample["status"] == status
    assert "title" not in sample and "subtitle" not in sample


def test_explicit_title_and_duration_take_priority_and_raw_metadata_is_not_included():
    dump = session(state="2") + (
        "android.media.metadata.DISPLAY_TITLE=选中的剧名\n"
        "android.media.metadata.DURATION=123456\n"
        "android.media.metadata.MEDIA_URI=https://example.com/hidden\n"
    )
    sample = parse_video_session(dump, PACKAGE)
    assert sample["status"] == "paused"
    assert sample["title"] == "选中的剧名" and sample["duration_ms"] == 123456
    assert "hidden" not in json.dumps(sample)


def test_unknown_app_read_is_scoped_to_foreground_and_times_out_gracefully():
    adb = Mock(serial="test:5555")
    adb.shell.return_value.stdout = f"mResumedActivity: ActivityRecord{{123 u0 {PACKAGE}/.Player t99}}"
    adb.run.return_value.stdout = session().encode()
    assert read_video_session(adb)["title"] == "目标影片"
    adb.run.assert_called_once_with(["-s", "test:5555", "shell", "dumpsys media_session"], timeout=2, text=False)
    adb.run.side_effect = AdbTimeoutError("timeout")
    assert read_video_session(adb, PACKAGE) == {"package": PACKAGE, "status": "error"}
    adb.shell.return_value.stdout = ""
    assert read_video_session(adb) == {"status": "unavailable"}
    assert adb.run.call_count == 2


@pytest.mark.parametrize("text,expected,app,collect", [
    ("点击第一行第三个", "进入对应内容", "爱奇艺", True),
    ("点击蓝色封面", "开始播放所选视频", "自定义应用", True),
    ("点击播放", "播放对应的MV", "网易云音乐", True),
    ("播放下一集", "", "芒果TV", True),
    ("播放下一首", "", "系统操控", False),
    ("视频倍速调到两倍", "", "芒果TV", False),
    ("点击收藏", "已收藏", "爱奇艺", False),
    ("返回", "返回视频播放页", "爱奇艺", False),
])
def test_only_video_candidates_query_media(text, expected, app, collect):
    assert is_video_step(text, expected, app) is collect
