from __future__ import annotations

from shinxbot.cq import (
    cq_decode,
    cq_encode,
    expand_string_to_message_array,
    extract_qq_from_at_segment,
    message_array_to_string,
    my_string_to_int64,
    my_string_to_uint64,
    similarity,
    to_human_string,
    trim,
)


def test_cq_roundtrip_and_order():
    raw = "a&b[c],d"
    encoded = cq_encode(raw)
    assert encoded == "a&amp;b&#91;c&#93;&#44;d"
    assert cq_decode(encoded) == raw
    # decode order matters: encoded ampersands become real '&' last
    assert cq_decode("&amp;#91;") == "&#91;"


def test_expand_mixed_message_like_cpp():
    text = "hi[CQ:at,qq=12345] there[CQ:image,file=a.jpg,url=https://x/y?a=1&amp;b=2]!"
    segments = expand_string_to_message_array(text)
    assert segments[0] == {"type": "text", "data": {"text": "hi"}}
    assert segments[1] == {"type": "at", "data": {"qq": "12345"}}
    assert segments[2] == {"type": "text", "data": {"text": " there"}}
    assert segments[3]["type"] == "image"
    assert segments[3]["data"]["url"] == "https://x/y?a=1&b=2"
    assert segments[4] == {"type": "text", "data": {"text": "!"}}
    assert message_array_to_string(segments) == text


def test_array_message_is_normalized():
    value = [
        {"type": "text", "data": {"text": "hello, world"}},
        {"type": "at", "data": {"qq": "42"}},
    ]
    assert message_array_to_string(value) == "hello, world[CQ:at,qq=42]"
    assert message_array_to_string("plain") == "plain"
    # non-string data is compact JSON, CQ-escaped
    val = [{"type": "x", "data": {"flag": True, "n": 2}}]
    assert message_array_to_string(val) == "[CQ:x,flag=true,n=2]"


def test_cpp_numeric_and_string_helpers():
    assert my_string_to_uint64("abc-12x34") == 12
    assert my_string_to_uint64("abc") == 0
    assert my_string_to_int64("abc-12x34") == -12
    assert trim("\t hi \r\n") == "hi"
    assert trim("\u3000hi\u3000") == "\u3000hi\u3000"
    assert extract_qq_from_at_segment("[CQ:at,qq=123,foo=bar]") == 123
    assert extract_qq_from_at_segment("[CQ:at,foo=bar]") == 0
    assert similarity("abcd", "bc") == 1.0
    assert to_human_string(1000) == "1000"
    assert to_human_string(1001) == "1.00k"
    assert to_human_string(1_234_567) == "1.23M"
    assert to_human_string(2_000_000_000) == "2.00B"


def test_empty_cq_segment_is_tolerated():
    assert expand_string_to_message_array("[CQ:face,id=1]")[0]["type"] == "face"
    # malformed missing ']' should not crash the runtime
    assert expand_string_to_message_array("hello[CQ:at,qq=1") == [
        {"type": "text", "data": {"text": "hello[CQ:at,qq=1"}}
    ]
