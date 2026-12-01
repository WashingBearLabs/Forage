"""Fetched-HTML decoding: the closed label table, the precedence and the two paths."""

from __future__ import annotations

import gc
import random
import re
import time
from pathlib import Path

import pytest

from pipeline import orchestrator
from pipeline.extraction_limits import ExtractionSettings
from pipeline.html_subprocess import (
    _decode_html_input,
    build_html_frame,
    decode_html_frame,
    encode_html_input,
    extract_html_and_scan_bytes,
    extract_html_bytes_in_subprocess,
)
from pipeline.stage1_extraction import (
    _HTML_CHARSET_LABELS,
    HTML_CODEC_NAMES,
    decode_html_bytes,
    resolve_charset_label,
)

_ROOT = Path(__file__).resolve().parent.parent

_REFUSED = (
    "utf-7",
    "utf7",
    "u7",
    "unicode_escape",
    "raw_unicode_escape",
    "punycode",
    "idna",
    "undefined",
    "hz",
    "iso-2022-jp",
    "iso-2022-kr",
    "utf-8-sig",
    "rot13",
    "base64",
    "",
)


class TestResolveCharsetLabel:
    @pytest.mark.parametrize("label", sorted(_HTML_CHARSET_LABELS))
    def test_every_listed_label_resolves_in_any_shape(self, label: str) -> None:
        want = _HTML_CHARSET_LABELS[label]
        assert resolve_charset_label(f"text/html; charset={label}") == want
        assert resolve_charset_label(f'text/html; CHARSET = "{label.upper()}"') == want
        assert resolve_charset_label(f"text/html;charset='{label}' ;x=1") == want
        assert resolve_charset_label(f"text/html; charset= {label}") == want

    @pytest.mark.parametrize("label", _REFUSED)
    def test_every_refused_label_is_none(self, label: str) -> None:
        assert resolve_charset_label(f"text/html; charset={label}") is None
        assert resolve_charset_label(f'text/html; charset="{label}"') is None

    def test_absent_or_junk(self) -> None:
        assert resolve_charset_label("") is None
        assert resolve_charset_label("text/html") is None
        assert resolve_charset_label('text/html; charset="utf 8"') is None
        assert resolve_charset_label("text/html; xcharset=utf-8") is None

    def test_the_first_parameter_wins(self) -> None:
        both = "text/html; charset=koi8-r; charset=utf-8"
        assert resolve_charset_label(both) == "koi8_r"
        assert resolve_charset_label("text/html; charset=utf-7; charset=utf-8") is None

    def test_only_the_first_1024_characters_are_read(self) -> None:
        assert resolve_charset_label(" " * 1100 + "charset=utf-8") is None
        assert resolve_charset_label("a=" + "b" * 100 + "; charset=utf-8") == "utf-8"

    def test_the_output_is_a_short_ascii_table_value(self) -> None:
        assert all(len(v) <= 16 and v.isascii() for v in HTML_CODEC_NAMES)

    def test_the_documented_codec_substitutions(self) -> None:
        assert resolve_charset_label("charset=shift_jis") == "cp932"
        assert resolve_charset_label("charset=gbk") == "gb18030"
        assert resolve_charset_label("charset=euc-kr") == "cp949"
        assert resolve_charset_label("charset=big5") == "big5hkscs"
        assert resolve_charset_label("charset=latin1") == "cp1252"
        assert resolve_charset_label("charset=utf-16") == "utf-16-le"


class TestPrecedence:
    def test_bom_beats_header(self) -> None:
        body = b"\xef\xbb\xbf<p>\xc3\xa9</p>"
        assert decode_html_bytes(body, "koi8_r") == "<p>é</p>"
        le = b"\xff\xfe" + "<p>é</p>".encode("utf-16-le")
        assert decode_html_bytes(le, "cp1252") == "<p>é</p>"
        be = b"\xfe\xff" + "<p>é</p>".encode("utf-16-be")
        assert decode_html_bytes(be, "cp1252") == "<p>é</p>"

    def test_header_beats_meta(self) -> None:
        body = b'<meta charset="koi8-r">\xc1'
        assert decode_html_bytes(body, "cp1252").endswith("Á")
        assert decode_html_bytes(body, None).endswith("\u0430")

    def test_meta_is_honoured_both_forms_and_maps_utf16_to_utf8(self) -> None:
        assert decode_html_bytes(b"<meta charset=KOI8-R>\xc1", None).endswith("\u0430")
        http_equiv = (
            b'<meta http-equiv="Content-Type" content="text/html; charset=koi8-r">\xc1'
        )
        assert decode_html_bytes(http_equiv, None).endswith("\u0430")
        assert decode_html_bytes(b"<meta charset=utf-16>\xc3\xa9", None).endswith("é")
        # content= without http-equiv is not a charset declaration
        assert decode_html_bytes(b'<meta content="charset=koi8-r">\xc1', None).endswith(
            "Á"
        )

    @pytest.mark.parametrize("comment", [b"<!-- ", b"<!--", b"<!-- x <!-- "])
    def test_a_meta_inside_a_comment_is_ignored(self, comment: bytes) -> None:
        closed = comment + b"<meta charset=koi8-r> -->\xc1"
        assert decode_html_bytes(closed, None).endswith("Á")
        unclosed = comment + b"<meta charset=koi8-r>\xc1"
        assert decode_html_bytes(unclosed, None).endswith("Á")

    @pytest.mark.parametrize("opener", [b"<!-->", b"<!--->"])
    def test_a_meta_after_an_empty_comment_is_honoured(self, opener: bytes) -> None:
        assert decode_html_bytes(opener + b"<meta charset=koi8-r>\xc1", None).endswith(
            "\u0430"
        )

    def test_a_meta_at_byte_1025_is_ignored(self) -> None:
        meta = b"<meta charset=koi8-r>"
        inside = b" " * (1024 - len(meta)) + meta + b"\xc1"
        assert decode_html_bytes(inside, None).endswith("\u0430")
        outside = b" " * (1025 - len(meta)) + meta + b"\xc1"
        assert decode_html_bytes(outside, None).endswith("Á")

    def test_strict_utf8_then_cp1252(self) -> None:
        assert decode_html_bytes("日本".encode(), None) == "日本"
        assert decode_html_bytes(b"\x80 \x93x\x94", None) == "€ “x”"
        # Never latin-1: 0x80-0x9F are not C1 controls
        assert "\x80" not in decode_html_bytes(b"\x80", None)

    def test_a_truncated_utf8_character_still_decodes_as_utf8(self) -> None:
        body = "<p>日本</p>".encode()[:-5]  # cut inside a multi-byte character
        text = decode_html_bytes(body, None)
        assert text.startswith("<p>日")
        assert "Ã" not in text

    def test_one_stray_byte_makes_an_unlabelled_page_cp1252(self) -> None:
        # Accepted residual (kit_tools/arch/SECURITY.md): WHATWG's default for an
        # unlabelled page. Scan and serve see the same string.
        page = "<p>日本語のページ</p>".encode()
        assert decode_html_bytes(page, None) == "<p>日本語のページ</p>"
        mojibake = decode_html_bytes(page + b"\xff", None)
        assert "日" not in mojibake
        assert mojibake == (page + b"\xff").decode("cp1252", errors="replace")

    def test_empty_body(self) -> None:
        assert decode_html_bytes(b"", None) == ""
        assert decode_html_bytes(b"", "cp932") == ""


class TestNeverRaises:
    @pytest.mark.parametrize("label", [*_REFUSED, "nonsense", "cp1252", "utf-16-le"])
    def test_any_label_passed_directly(self, label: str) -> None:
        for body in (b"", b"\xff\xfe\x00", b"+ADw-script+AD4-", b"\x80\xff"):
            decode_html_bytes(body, label)

    def test_a_refused_label_is_not_used(self) -> None:
        assert decode_html_bytes(b"+ADw-p+AD4-", "utf-7") == "+ADw-p+AD4-"
        assert decode_html_bytes(b"\\u0041", "unicode_escape") == "\\u0041"

    def test_random_bytes(self) -> None:
        rng = random.Random(20261130)
        labels = [None, *sorted(HTML_CODEC_NAMES), "utf-7"]
        for _ in range(1500):
            body = rng.randbytes(rng.randrange(0, 80))
            if rng.random() < 0.3:
                body = rng.choice([b"\xff\xfe", b"\xfe\xff", b"\xef\xbb\xbf"]) + body
            decode_html_bytes(body, rng.choice(labels))


_FIXTURES: dict[str, tuple[str, bytes, str]] = {
    "cp1252": ("windows-1252", "<p>€ “q”</p>".encode("cp1252"), "€ “q”"),
    "iso-8859-1": ("iso-8859-1", "<p>café €</p>".encode("cp1252"), "café €"),
    "shift_jis": ("shift_jis", "<p>①日本語</p>".encode("cp932"), "①日本語"),
    "gb18030": ("gb18030", "<p>€中文</p>".encode("gb18030"), "€中文"),
    "euc-kr": ("euc-kr", "<p>한국어</p>".encode("cp949"), "한국어"),
    "big5": ("big5", "<p>中文字</p>".encode("big5hkscs"), "中文字"),
    "utf-16-le-bom": (
        "",
        b"\xff\xfe" + "<p>日本é</p>".encode("utf-16-le"),
        "日本é",
    ),
    "utf-16-be-bom": (
        "",
        b"\xfe\xff" + "<p>日本é</p>".encode("utf-16-be"),
        "日本é",
    ),
    "utf-16-header": ("utf-16", "<p>日本é</p>".encode("utf-16-le"), "日本é"),
}


def _header(label: str) -> str:
    return f"text/html; charset={label}" if label else "text/html"


class TestFixturesOnBothPaths:
    @pytest.mark.parametrize("name", sorted(_FIXTURES))
    def test_in_process_and_worker_agree(self, name: str) -> None:
        label, body, expected = _FIXTURES[name]
        codec = resolve_charset_label(_header(label))
        in_process, _ = extract_html_and_scan_bytes(body, codec, None, None)
        for field in (in_process.main_content, in_process.raw_text):
            assert expected in field
        # The child half, in-process: encode, validate, decode, frame, wire.
        child_body, _, child_label = _decode_html_input(
            encode_html_input(body, None, codec)
        )
        frame = build_html_frame(decode_html_bytes(child_body, child_label), None, None)
        worker, _ = decode_html_frame(frame)
        assert worker == in_process

    def test_a_real_worker_agrees(self, tmp_path: Path) -> None:
        label, body, expected = _FIXTURES["shift_jis"]
        codec = resolve_charset_label(_header(label))
        want, _ = extract_html_and_scan_bytes(body, codec, None, None)
        got, _ = extract_html_bytes_in_subprocess(
            body, None, None, ExtractionSettings(), codec
        )
        assert got == want and expected in got.raw_text


class TestWorkerFrame:
    def test_the_child_rejects_a_label_outside_the_table_values(self) -> None:
        for bad in ("utf-7", "shift_jis", "UTF-8", "x" * 255, "é"):
            raw = encode_html_input(b"<p>x</p>", "https://e.example/", None)
            label = bad.encode("utf-8")[:255]
            # Forge a frame the parent would never write.
            forged = raw[:5] + bytes([len(label)]) + label + raw[6:]
            body, url, got = _decode_html_input(forged)
            assert (body, url, got) == (b"<p>x</p>", "https://e.example/", None)

    def test_the_parent_never_writes_a_foreign_label(self) -> None:
        _, _, label = _decode_html_input(encode_html_input(b"x", None, "utf-7"))
        assert label is None
        _, _, label = _decode_html_input(encode_html_input(b"x", None, "cp932"))
        assert label == "cp932"


class TestOneDecodeSite:
    def test_the_orchestrator_no_longer_decodes(self) -> None:
        source = (_ROOT / "pipeline" / "orchestrator.py").read_text()
        assert ".decode(" not in source
        assert orchestrator.extract_html_and_scan_bytes is extract_html_and_scan_bytes


class TestLinearity:
    def test_a_megabyte_of_meta_tags_and_a_megabyte_header(self) -> None:
        body = b"<meta " * 170_000 + b"\xc1"
        header = "text/html; " + "a" * (1 << 20) + "; charset=utf-8"
        gc.disable()
        try:
            started = time.perf_counter()
            decode_html_bytes(body, None)
            resolve_charset_label(header)
            resolve_charset_label(" " * (1 << 20))
            elapsed = time.perf_counter() - started
        finally:
            gc.enable()
        assert elapsed < 1.0


def test_the_closed_table_is_a_subset_of_python_codecs() -> None:
    for codec in HTML_CODEC_NAMES:
        assert re.fullmatch(r"[a-z0-9_-]+", codec)
        b"x".decode(codec, errors="replace")
