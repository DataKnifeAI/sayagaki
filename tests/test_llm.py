import json

import pytest

from sayagaki.llm import extract_json


def test_extract_json_reads_one_object() -> None:
    assert extract_json('{"findings":[]}') == {"findings": []}
    assert extract_json('```json\n{"findings":[]}\n```') == {"findings": []}


def test_unterminated_json_fails() -> None:
    with pytest.raises(json.JSONDecodeError):
        extract_json('{"findings": [')


def test_non_object_json_fails() -> None:
    with pytest.raises(ValueError, match="JSON object"):
        extract_json('["findings"]')
    with pytest.raises(ValueError, match="JSON object"):
        extract_json('"findings"')
    with pytest.raises(ValueError, match="JSON object"):
        extract_json("4")


def test_trailing_text_is_not_one_json_object() -> None:
    with pytest.raises(ValueError, match="one JSON object"):
        extract_json('{"findings":[]} extra')
