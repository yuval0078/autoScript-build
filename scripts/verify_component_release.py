"""Install the release through the Windows update client in a temporary directory."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from component_runtime import create_update_manager
from component_update_manager import FetchResponse
from component_versions import load_component_versions


def main():
    assets = Path(sys.argv[1]) if len(sys.argv) > 1 else None

    def fetch(url, etag=None):
        path, = assets.rglob(url.rsplit("/", 1)[-1])
        return FetchResponse(200, body=path.open("rb"))

    with tempfile.TemporaryDirectory() as tmp:
        manager = create_update_manager(root=tmp, fetcher=fetch if assets else None)
        catalog = manager.load_catalog(allow_offline=False)
        expected = load_component_versions()
        if {k: v.version for k, v in catalog.components.items()} != expected:
            raise RuntimeError("Unexpected catalog versions")
        print("Verified catalog", catalog.sequence, catalog.expires_at)
        for component in ("interface", "analyzer"):
            result = manager.install_component(catalog, component)
            folder = Path(tmp) / result.relative_path
            metadata = json.loads((folder / "component.json").read_text(encoding="utf-8-sig"))
            if metadata["source_commit"] != os.environ["GITHUB_SHA"]:
                raise RuntimeError("Unexpected build commit")
            if manager.available_updates(catalog)[component]:
                raise RuntimeError("Activation failed")
            print("Verified installation", component, result.version, result.sha256)
            if component == "interface":
                report = Path(tmp) / "smoke.json"
                subprocess.run([str(folder / result.entrypoint), "--smoke-test", str(report)],
                               check=True, timeout=90)
                if json.loads(report.read_bytes()).get("status") != "ok":
                    raise RuntimeError("Interface smoke test failed")


if __name__ == "__main__":
    main()
