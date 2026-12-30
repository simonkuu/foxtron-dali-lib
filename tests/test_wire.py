from foxdali import wire


def test_encode_matches_known_frames():
    assert wire.encode(bytes([0x06, 0x04])) == b"\x010604F5\x17"
    assert wire.encode(bytes([0x03, 0x10, 0x17, 0xA0, 0x08, 0x00])) == b"\x01031017A008002D\x17"


def test_signed_encode_and_decode():
    framed = wire.encode(bytes([0x0E, 0x10, 0x36, 0xC8]), sign=5)
    assert framed.startswith(b"\x0205\x01")
    (f,) = wire.StreamDecoder().feed(framed)
    assert f.sign == 5 and f.checksum_ok and f.type == wire.REPLY


def test_decoder_resyncs_on_junk_and_partial_frames():
    d = wire.StreamDecoder()
    good = wire.encode(bytes([0x04, 0x10, 0x03, 0xA0]))
    assert d.feed(b"garbage\x17\x01ZZ\x17" + good[:5]) == []
    (f,) = d.feed(good[5:])
    assert f.payload == bytes([0x04, 0x10, 0x03, 0xA0])


def test_bad_checksum_is_flagged():
    (f,) = wire.StreamDecoder().feed(b"\x01041003A000\x17")
    assert not f.checksum_ok


def test_every_captured_frame_decodes(capture):
    d = wire.StreamDecoder()
    for row in capture:
        (f,) = d.feed(b"\x01" + row["raw"].encode() + b"\x17")
        assert f.checksum_ok
        if f.type in (3, 4):
            echo = wire.Echo.from_payload(f.payload)
            assert echo is not None and echo.bits in (16, 24)
            assert echo.to_payload() == f.payload


def test_echo_answer():
    echo = wire.Echo.from_payload(bytes([0x03, 0x10, 0x17, 0xA0, 0x08, 0x2A]))
    assert (echo.bits, echo.data, echo.answer, echo.ours) == (16, 0x17A0, 0x2A, False)
    assert wire.Echo.from_payload(bytes([0x0E, 0x10, 0x36, 0xC8])).ours
