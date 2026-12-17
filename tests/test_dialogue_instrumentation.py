from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from echo_eval.device.logs import COMPONENT, PACKAGE
from echo_eval.runner.dialogue_voice import adb_dialogue_wake, close_session, dialogue_component


EGYPT = COMPONENT.replace("ExampleInstrumentedTest", "EgyptUiInstrumentation")


@pytest.mark.parametrize("runner", [COMPONENT, EGYPT])
def test_dialogue_wake_and_close_use_the_registered_runner(runner):
    stream = Mock()
    listing = SimpleNamespace(stdout=f"instrumentation:{runner} (target={PACKAGE})\r\n", returncode=0)
    failed = SimpleNamespace(stdout="", stderr="", returncode=1)
    stream.adb.shell.side_effect = [listing, failed, listing, failed]
    assert adb_dialogue_wake(stream, 0, set(), 123, {}, Mock()) is None
    assert not close_session(stream.adb, 123, [], {})["ok"]
    commands = [c.args[0] for c in stream.adb.shell.call_args_list if "am instrument" in c.args[0]]
    assert len(commands) == 2
    for command, action in zip(commands, ["wake", "close"]):
        assert command.endswith(" " + runner)
        assert f"--no-restart -e adbVoice {action} -e expectedPid" in command


def test_unrelated_instrumentation_cannot_select_a_different_runner():
    adb = Mock()
    adb.shell.return_value = SimpleNamespace(stdout=f"instrumentation:{EGYPT} (target=other)", returncode=0)
    assert dialogue_component(adb) == COMPONENT
