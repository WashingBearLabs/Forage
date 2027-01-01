"""The registry wire module: canonical form, MAC, strict decode, keys."""

from __future__ import annotations

import base64
import os
import subprocess
import sys
from pathlib import Path

import pytest

from egress import registry_protocol as rp
from pipeline import session_policy

KEY = b"k" * 32
NONCE = "a" * 32
SID = "b" * 32


def _register() -> dict[str, object]:
    return {
        "op": "register",
        "nonce": NONCE,
        "ts": 1000,
        "lease": 60,
        "snapshot": {"b": [1, 2], "a": {"y": 1, "x": 2}},
    }


def test_canonical_is_order_independent_compact_ascii() -> None:
    one = _register()
    two = {
        "snapshot": {"a": {"x": 2, "y": 1}, "b": [1, 2]},
        "lease": 60,
        "ts": 1000,
        "nonce": NONCE,
        "op": "register",
    }
    assert rp.canonical(one) == rp.canonical(two)
    assert b" " not in rp.canonical(one)
    assert rp.canonical({"k": "é"}) == b'{"k":"\\u00e9"}'
    assert rp.snapshot_bytes({"b": 1, "a": 2}) == b'{"a":2,"b":1}'


def test_sign_verify_and_tamper() -> None:
    fields = _register()
    mac = rp.sign(KEY, fields)
    assert rp.verify(KEY, fields, mac)
    assert not rp.verify(b"j" * 32, fields, mac)
    for name in ("nonce", "op"):
        tampered = dict(fields)
        tampered[name] = "c" * len(str(fields[name]))
        assert not rp.verify(KEY, tampered, mac)
    tampered = dict(fields)
    tampered["ts"] = 1001
    assert not rp.verify(KEY, tampered, mac)
    tampered = dict(fields)
    tampered["snapshot"] = {"b": [1, 2], "a": {"y": 1, "x": 3}}
    assert not rp.verify(KEY, tampered, mac)
    flipped = ("0" if mac[0] != "0" else "1") + mac[1:]
    assert not rp.verify(KEY, fields, flipped)


@pytest.mark.parametrize(
    "mac", [None, 123, "é" * 64, "a" * 63, "A" * 64, b"a" * 64, "a" * 65]
)
def test_verify_refuses_bad_mac_shapes(mac: object) -> None:
    assert rp.verify(KEY, _register(), mac) is False


@pytest.mark.parametrize(
    "line",
    [
        b"not json",
        b"[1]",
        b"12",
        b'"x"',
        b'{"a":1,"a":2}',
        b'{"snapshot":{"a":1,"a":2}}',
        b'{"a":NaN}',
        b'{"a":Infinity}',
        b"\xff\xfe",
        b"[" * 100_000,
        b"",
    ],
)
def test_decode_line_refuses(line: bytes) -> None:
    with pytest.raises(rp.ProtocolError) as info:
        rp.decode_line(line)
    assert info.value.reason == "malformed"
    assert info.value.__cause__ is None
    assert info.value.__context__ is None


def test_decode_line_accepts_object() -> None:
    assert rp.decode_line(b'{"a":{"b":1}}') == {"a": {"b": 1}}


def _valid() -> dict[str, object]:
    return {**_register(), "mac": "0" * 64}


def _replace(**changes: object) -> dict[str, object]:
    message = _valid()
    message.update(changes)
    return message


def _without(name: str) -> dict[str, object]:
    message = _valid()
    del message[name]
    return message


_BAD = {
    "unknown_op": _replace(op="drop"),
    "op_not_str": _replace(op=1),
    "ts_bool": _replace(ts=True),
    "ts_float": _replace(ts=1.0),
    "ts_zero": _replace(ts=0),
    "ts_negative": _replace(ts=-5),
    "ts_str": _replace(ts="1"),
    "lease_str": _replace(lease="60"),
    "lease_bool": _replace(lease=True),
    "lease_float": _replace(lease=60.0),
    "nonce_short": _replace(nonce="a" * 31),
    "nonce_upper": _replace(nonce="A" * 32),
    "nonce_int": _replace(nonce=7),
    "snapshot_string": _replace(snapshot="{}"),
    "snapshot_list": _replace(snapshot=[]),
    "mac_short": _replace(mac="0" * 63),
    "mac_none": _replace(mac=None),
    "extra_field": _replace(extra=1),
    "extra_id_on_register": _replace(id=SID),
    "missing_lease": _without("lease"),
    "missing_snapshot": _without("snapshot"),
    "missing_mac": _without("mac"),
    "missing_nonce": _without("nonce"),
    "renew_id_upper": {
        "op": "renew",
        "nonce": NONCE,
        "ts": 1,
        "id": "B" * 32,
        "lease": 1,
        "mac": "0" * 64,
    },
    "renew_id_short": {
        "op": "renew",
        "nonce": NONCE,
        "ts": 1,
        "id": "b" * 31,
        "lease": 1,
        "mac": "0" * 64,
    },
    "revoke_with_lease": {
        "op": "revoke",
        "nonce": NONCE,
        "ts": 1,
        "id": SID,
        "lease": 1,
        "mac": "0" * 64,
    },
    "revoke_missing_id": {
        "op": "revoke",
        "nonce": NONCE,
        "ts": 1,
        "mac": "0" * 64,
    },
}


@pytest.mark.parametrize("name", sorted(_BAD))
def test_validate_fields_refuses(name: str) -> None:
    with pytest.raises(rp.ProtocolError) as info:
        rp.validate_fields(_BAD[name])
    assert info.value.reason == "malformed"


def test_validate_fields_accepts_each_op() -> None:
    mac = "0" * 64
    assert rp.validate_fields(_valid())["op"] == "register"
    renew = {"op": "renew", "nonce": NONCE, "ts": 1, "id": SID, "lease": 5, "mac": mac}
    assert rp.validate_fields(renew)["op"] == "renew"
    revoke = {"op": "revoke", "nonce": NONCE, "ts": 1, "id": SID, "mac": mac}
    assert rp.validate_fields(revoke)["op"] == "revoke"


def test_largest_valid_snapshot_fits_in_a_line() -> None:
    label = "a" * 63
    host = ".".join([label, label, label, "a" * 61])  # 253 characters
    assert len(host) == 253

    def origins(prefix: str) -> list[dict[str, object]]:
        out: list[dict[str, object]] = []
        for index in range(64):
            name = f"{prefix}{index:02d}" + host[3:]
            out.append({"scheme": "https", "host": name, "port": 443})
        return out

    denied = [f"{i:03d}" + host[3:] for i in range(256)]
    snapshot: dict[str, object] = {
        "schema_version": 1,
        "origin_sets": {"read": origins("r"), "act": origins("r")},
        "denied_hosts": denied,
        "fail_closed": False,
        "threshold": 0.5,
        "ignored": [],
    }
    parsed = session_policy.parse(rp.snapshot_bytes(snapshot))
    assert len(parsed.origin_sets.read) == 64
    assert len(parsed.origin_sets.act) == 64
    fields: dict[str, object] = {
        "op": "register",
        "nonce": NONCE,
        "ts": 1_800_000_000,
        "lease": 3600,
        "snapshot": snapshot,
    }
    line = rp.canonical({**fields, "mac": rp.sign(KEY, fields)})
    print(f"largest register line: {len(line)} of {rp.MAX_LINE_BYTES} bytes")
    assert len(line) <= rp.MAX_LINE_BYTES


def test_token_tuples() -> None:
    assert len(set(rp.REGISTRY_REASONS)) == len(rp.REGISTRY_REASONS) == 12
    assert not set(rp.REGISTRY_REASONS) & set(rp.CLIENT_REASONS)
    assert ("ok", *rp.REGISTRY_REASONS) == rp.REGISTRY_COUNTER_KEYS
    assert rp.KEY_REASONS == ("key_unavailable", "key_invalid", "key_unsafe")


def test_parse_key() -> None:
    assert rp.parse_key(b"x" * 32) == b"x" * 32
    with pytest.raises(rp.ProtocolError) as info:
        rp.parse_key(b"x" * 31)
    assert info.value.reason == "key_invalid"
    assert "31" not in str(info.value) and "xxx" not in str(info.value)
    hexkey = b"ab" * 32
    assert rp.parse_key(hexkey + b"\n") == hexkey
    assert rp.parse_key(b"x" * 40 + b"\n\n") == b"x" * 40 + b"\n"
    with pytest.raises(rp.ProtocolError):
        rp.parse_key(b"x" * 31 + b"\n")


def test_generate_key_round_trips() -> None:
    first, second = rp.generate_key(), rp.generate_key()
    assert len(rp.parse_key(first)) == 64
    assert first != second
    assert first.endswith(b"\n")


def _write(path: Path, mode: int, data: bytes = b"s" * 40 + b"\n") -> Path:
    path.write_bytes(data)
    path.chmod(mode)
    return path


@pytest.mark.parametrize("mode", [0o440, 0o400, 0o600, 0o640])
def test_key_from_file_loads(tmp_path: Path, mode: int) -> None:
    path = _write(tmp_path / "key", mode)
    assert rp.key_from_file(str(path)) == b"s" * 40
    assert rp.key_from_file(path) == b"s" * 40


@pytest.mark.parametrize(
    "mode",
    [
        0o460,  # group write
        0o442,  # other write
        0o666,
        # Readable by every account on the host: anyone could forge a
        # registration with it.
        0o644,
        0o444,
        0o404,
        0o401,  # any bit for others, even execute
    ],
)
def test_key_from_file_refuses_writable(tmp_path: Path, mode: int) -> None:
    path = _write(tmp_path / "key", mode, b"SECRETCONTENT" * 4)
    with pytest.raises(rp.ProtocolError) as info:
        rp.key_from_file(str(path))
    assert info.value.reason == "key_unsafe"
    assert "SECRET" not in str(info.value)


def test_key_from_file_refuses_symlink_and_directory(tmp_path: Path) -> None:
    target = _write(tmp_path / "real", 0o400)
    link = tmp_path / "link"
    link.symlink_to(target)
    for path in (link, tmp_path):
        with pytest.raises(rp.ProtocolError) as info:
            rp.key_from_file(str(path))
        assert info.value.reason == "key_unsafe"


def test_key_from_file_missing_and_short(tmp_path: Path) -> None:
    with pytest.raises(rp.ProtocolError) as info:
        rp.key_from_file(str(tmp_path / "nope"))
    assert info.value.reason == "key_unavailable"
    short = _write(tmp_path / "short", 0o400, b"tiny\n")
    with pytest.raises(rp.ProtocolError) as info:
        rp.key_from_file(str(short))
    assert info.value.reason == "key_invalid"


def test_credential_redacts_and_encodes() -> None:
    cred = rp.SessionCredential(id=SID, secret="topsecretvalue", expires_at=5)
    assert "topsecretvalue" not in repr(cred)
    assert "topsecretvalue" not in str(cred)
    assert SID in repr(cred)
    header = cred.proxy_authorization()
    assert header.startswith("Basic ")
    decoded = base64.b64decode(header.removeprefix("Basic ")).decode()
    assert decoded == f"{SID}:topsecretvalue"


def test_import_stays_light() -> None:
    code = (
        "import sys, egress.registry_protocol\n"
        "bad = [m for m in ('retrieval_app', 'torch', 'egress.registry',"
        " 'egress.sessions', 'egress.config') if m in sys.modules]\n"
        "print(bad)\n"
        "sys.exit(1 if bad else 0)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
        cwd=Path(__file__).resolve().parent.parent,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parent.parent)},
    )
    assert result.returncode == 0, result.stdout + result.stderr
