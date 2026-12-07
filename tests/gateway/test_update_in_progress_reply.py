"""#208: message channels tell the user to resend after a runtime update."""
from gateway.run import UPDATE_IN_PROGRESS_REPLY, _is_update_in_progress
from hermes_cli.update_activity import UpdateInProgress


def test_detects_gate_directly_and_when_wrapped():
    gate = UpdateInProgress("软件更新正在生效，请稍后再开始任务。")
    assert _is_update_in_progress(gate)
    try:
        try:
            raise gate
        except UpdateInProgress as inner:
            raise RuntimeError("executor failed") from inner
    except RuntimeError as outer:
        assert _is_update_in_progress(outer)


def test_other_errors_keep_the_generic_path():
    assert not _is_update_in_progress(RuntimeError("boom"))
    assert not _is_update_in_progress(ValueError("bad"))


def test_reply_tells_user_to_resend_later():
    assert "更新" in UPDATE_IN_PROGRESS_REPLY
    assert "/retry" not in UPDATE_IN_PROGRESS_REPLY
