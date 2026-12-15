"""The publication audit must recognise every PEM private key header."""

import re

import pytest

from scripts.audit_publication import PATTERNS


@pytest.mark.parametrize("kind", ["", "RSA ", "EC ", "DSA ", "OPENSSH ", "ENCRYPTED "])
def test_private_key_headers_are_detected(kind):
    # Built here so this file does not itself carry a key header.
    header = ("-----BEGIN " + kind + "PRIVATE KEY-----").encode()
    assert any(re.search(pattern, b"x = '''" + header + b"\n'''") for pattern in PATTERNS)


def test_public_material_is_not_reported():
    text = ("-----BEGIN " + "CERTIFICATE-----\n" + "-----BEGIN " + "PUBLIC KEY-----").encode()
    assert not any(re.search(pattern, text) for pattern in PATTERNS)
