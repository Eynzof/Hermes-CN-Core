"""Tool schemas and handler errors make truthful, toolset-safe contract claims."""

import json


def test_read_file_schema_budget_consistent_and_no_phantom_vision_or_blind_trust():
    from tools.file_tools import DEFAULT_READ_LIMIT, READ_FILE_SCHEMA

    desc = READ_FILE_SCHEMA["description"]
    props = READ_FILE_SCHEMA["parameters"]["properties"]
    limit_desc = props["limit"]["description"]
    assert "24K" in desc and "24K" in limit_desc
    assert "100K" not in limit_desc and "100K" not in desc
    assert "vision_analyze" not in desc
    assert "Cannot read images/binary directly." in desc
    assert "Do not re-read" not in desc and "do not re-read" not in desc.lower()
    assert props["limit"]["default"] == DEFAULT_READ_LIMIT


def test_write_and_patch_schema_verification_and_parallel_contract():
    from tools.file_tools import PATCH_SCHEMA, WRITE_FILE_SCHEMA

    wdesc = WRITE_FILE_SCHEMA["description"]
    assert "do not re-read" not in wdesc.lower()
    assert "verify behavior with tests" in wdesc

    pdesc = PATCH_SCHEMA["description"]
    assert "do not re-read" not in pdesc.lower()
    assert "N|" in pdesc
    assert "unique" in pdesc.lower()
    assert "different files" in pdesc and "parallel" in pdesc.lower()


def test_write_file_missing_content_error_suggests_no_execute_code(tmp_path):
    from tools.file_tools import _handle_write_file

    raw = _handle_write_file({"path": str(tmp_path / "big.txt")}, task_id="t-honesty")
    payload = json.loads(raw)
    assert payload.get("error")
    assert "execute_code" not in payload["error"]
