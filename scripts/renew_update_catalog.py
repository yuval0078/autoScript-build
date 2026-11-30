"""Renew a signed catalog without changing any component definitions."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from component_update_manager import ComponentUpdateManager

KEY_ID = "release-2026-08"


def renew_catalog(raw, signature, *, trust_path, private_seed_b64, sequence, now=None):
    now = now or datetime.now(timezone.utc)
    original = json.loads(raw)
    historical_time = datetime.fromisoformat(original["published_at"].replace("Z", "+00:00"))
    with tempfile.TemporaryDirectory() as temporary:
        manager = ComponentUpdateManager(
            "https://github.com/yuval0078/autoScript-build/releases/latest/download/autoscript-update-catalog.json",
            root=temporary,
            trust_config_path=trust_path,
            clock=lambda: historical_time,
        )
        # Authenticate the old document even though its validity period has ended.
        manager._verify_signature(raw, signature)
        previous = manager._parse_catalog(raw, "renewal-source")
        if isinstance(sequence, bool) or sequence <= previous.sequence:
            raise ValueError("Renewal sequence must exceed the authenticated source sequence")
        if now < historical_time:
            raise ValueError("Renewal cannot predate the authenticated source")
        renewed = dict(original)
        renewed.update(
            sequence=sequence,
            published_at=now.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            expires_at=(now + timedelta(days=30)).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        )
        renewed_raw = json.dumps(renewed, ensure_ascii=False, sort_keys=True).encode("utf-8")
        seed = base64.b64decode(private_seed_b64, validate=True)
        private_key = Ed25519PrivateKey.from_private_bytes(seed)
        envelope = {
            "schema_version": 1,
            "signatures": [{
                "key_id": KEY_ID,
                "algorithm": "ed25519",
                "signature": base64.b64encode(private_key.sign(renewed_raw)).decode("ascii"),
            }],
        }
        signature_raw = json.dumps(envelope, sort_keys=True).encode("utf-8")
        # The real client must accept the new signature against its pinned key.
        manager.clock = lambda: now
        manager._verify_signature(renewed_raw, signature_raw)
        manager._parse_catalog(renewed_raw, "renewed")
        if renewed["components"] != original["components"]:
            raise ValueError("Renewal changed component definitions")
        return renewed_raw, signature_raw


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-directory", type=Path, required=True)
    parser.add_argument("--output-directory", type=Path, required=True)
    parser.add_argument("--trust", type=Path, required=True)
    parser.add_argument("--sequence", type=int, required=True)
    parser.add_argument("--expected-source-sha256", required=True)
    parser.add_argument("--release-metadata", type=Path, required=True)
    args = parser.parse_args()
    raw = (args.source_directory / "autoscript-update-catalog.json").read_bytes()
    signature = (args.source_directory / "autoscript-update-catalog.json.sig").read_bytes()
    if hashlib.sha256(raw).hexdigest() != args.expected_source_sha256:
        raise ValueError("Source catalog differs from the reviewed release")
    assets = json.loads(args.release_metadata.read_text(encoding="utf-8"))["assets"]
    for name, definition in json.loads(raw)["components"].items():
        matches = [asset for asset in assets if asset["url"] == definition["url"]]
        if len(matches) != 1 or matches[0]["size"] != definition["size"] or matches[0]["digest"] != "sha256:" + definition["sha256"]:
            raise ValueError(f"Published asset metadata does not match the signed {name} definition")
    renewed_raw, signature_raw = renew_catalog(
        raw, signature,
        trust_path=args.trust,
        private_seed_b64=os.environ["AUTOSCRIPT_UPDATE_SIGNING_KEY"],
        sequence=args.sequence,
    )
    args.output_directory.mkdir(parents=True, exist_ok=False)
    (args.output_directory / "autoscript-update-catalog.json").write_bytes(renewed_raw)
    (args.output_directory / "autoscript-update-catalog.json.sig").write_bytes(signature_raw)
    catalog = json.loads(renewed_raw)
    print(f"Verified renewal: sequence {catalog['sequence']}; expires {catalog['expires_at']}; all component definitions unchanged.")


if __name__ == "__main__":
    main()
