import base64
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_component_updates import catalog_fixture
from component_update_manager import SignatureVerificationError
from scripts.renew_update_catalog import KEY_ID, renew_catalog


@pytest.fixture
def source(tmp_path):
    key = Ed25519PrivateKey.generate()
    public = base64.b64encode(key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )).decode()
    trust = tmp_path / "trust.json"
    trust.write_text(json.dumps({
        "schema_version": 1, "algorithm": "ed25519", "threshold": 1,
        "keys": {name: {"algorithm": "ed25519", "public_key": public}
                 for name in ("release-key", KEY_ID)},
    }), encoding="utf-8")
    raw, signature, *_ = catalog_fixture(key, sequence=31, expires_at="2026-09-08T11:00:00Z")
    seed = base64.b64encode(key.private_bytes(
        serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()
    )).decode()
    return raw, signature, dict(trust_path=trust, private_seed_b64=seed,
                               sequence=32, now=datetime(2026, 11, 30, tzinfo=timezone.utc))


def test_renews_expired_catalog_and_preserves_every_component_field(source):
    raw, signature, options = source
    renewed, _ = renew_catalog(raw, signature, **options)
    old, new = json.loads(raw), json.loads(renewed)
    assert new["sequence"] == 32
    assert new["expires_at"] == "2026-12-30T00:00:00Z"
    assert {k: v for k, v in old.items() if k not in ("sequence", "published_at", "expires_at")} == {
        k: v for k, v in new.items() if k not in ("sequence", "published_at", "expires_at")
    }


def test_rejects_tampered_source(source):
    raw, signature, options = source
    with pytest.raises(SignatureVerificationError):
        renew_catalog(raw + b" ", signature, **options)


def test_rejects_untrusted_signing_key(source):
    raw, signature, options = source
    options["private_seed_b64"] = base64.b64encode(bytes(32)).decode()
    with pytest.raises(SignatureVerificationError):
        renew_catalog(raw, signature, **options)


def test_rejects_reused_sequence(source):
    raw, signature, options = source
    options["sequence"] = 31
    with pytest.raises(ValueError, match="sequence"):
        renew_catalog(raw, signature, **options)
