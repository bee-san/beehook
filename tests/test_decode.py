from __future__ import annotations

import pytest

from beehook.decode import Decoder
from beehook.model import CapturedEvent, StreamId


def event(payload: bytes, encoding: str = "cp932", *, at: float = 0.0) -> CapturedEvent:
    return CapturedEvent(StreamId("dialogue", "Game.exe+0x1234"), payload, encoding, at)


def test_cp932_is_decoded_host_side() -> None:
    decoded = Decoder().decode(event("日本語".encode("cp932")))

    assert decoded is not None
    assert decoded.text == "日本語"
    assert decoded.warnings == ()


@pytest.mark.parametrize(
    ("encoding", "payload"),
    [
        ("utf-16-le", "台詞".encode("utf-16-le")),
        ("utf-16", "台詞".encode("utf-16")),
    ],
)
def test_utf16_variants_are_decoded(encoding: str, payload: bytes) -> None:
    assert Decoder().decode(event(payload, encoding)).text == "台詞"


def test_invalid_sequence_is_replaced_and_diagnosed_without_an_address() -> None:
    decoded = Decoder().decode(event(b"abc\x81"))

    assert decoded.text == "abc\ufffd"
    assert [warning.code for warning in decoded.warnings] == ["decode-replacement"]
    assert "0x" not in decoded.warnings[0].message
    assert decoded.warnings[0].call_site == "Game.exe+0x1234"


def test_legitimately_encoded_replacement_character_is_not_a_decode_failure() -> None:
    decoded = Decoder().decode(event("\ufffd".encode("utf-8"), "utf-8"))

    assert decoded is not None
    assert decoded.text == "\ufffd"
    assert decoded.warnings == ()


def test_cp932_lead_byte_split_across_single_character_fragments() -> None:
    decoder = Decoder()
    encoded = "日".encode("cp932")

    assert decoder.decode(event(encoded[:1]), single_char=True) is None
    decoded = decoder.decode(event(encoded[1:], at=1.0), single_char=True)

    assert decoded is not None
    assert decoded.text == "日"


def test_big_endian_single_character_bytes_are_swapped_before_decode() -> None:
    payload = "日".encode("cp932")[::-1]

    decoded = Decoder().decode(event(payload), single_char=True, big_endian=True)

    assert decoded is not None
    assert decoded.text == "日"


def test_stranded_dbcs_lead_byte_is_diagnosed_and_cleared_on_flush() -> None:
    decoder = Decoder()
    assert decoder.decode(event(b"\x93"), single_char=True) is None

    warnings = decoder.flush(StreamId("dialogue", "Game.exe+0x1234"))

    assert [warning.code for warning in warnings] == ["incomplete-character"]
    assert decoder.decode(event(b"A"), single_char=True).text == "A"


def test_fragment_byte_bound_is_enforced_before_decode() -> None:
    decoder = Decoder(max_fragment_bytes=2)

    with pytest.raises(ValueError, match="fragment length"):
        decoder.decode(event(b"abc"))


def test_pending_dbcs_state_has_an_explicit_stream_bound() -> None:
    decoder = Decoder(max_pending_streams=1)
    first = event(b"\x93")
    second = CapturedEvent(StreamId("name"), b"\x93", "cp932", 0)

    assert decoder.decode(first, single_char=True) is None
    decoded = decoder.decode(second, single_char=True)

    assert decoded is not None
    assert decoded.text == "\ufffd"
    assert [warning.code for warning in decoded.warnings] == ["decoder-state-limit"]
