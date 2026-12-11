"""Install a complete distribution through the normal signed component updater.

The small bootstrap deliberately contains no Analyzer/Runner. Complete setup
packages carry the signed catalog and its exact archives alongside the launcher,
so first installation does not depend on the Updates dialog or GitHub access.
"""

from __future__ import annotations

import json
import hashlib
import re
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

from component_runtime import UPDATE_CATALOG_URL, create_update_manager
from component_update_manager import (
    CatalogExpiredError,
    ComponentDowngradeError,
    FetchResponse,
    HTTPSFetcher,
    InstallStateError,
    DownloadVerificationError,
    RollbackProtectionError,
)
from component_versions import COMPONENT_NAMES


CATALOG_FILENAME = "autoscript-update-catalog.json"
_ARCHIVE_NAME = re.compile(r"^[A-Za-z0-9._-]+\.zip$")


class BundleFetcher:
    """Serve exact signed URLs locally; never substitute a different archive."""

    def __init__(self, directory, *, fallback=None):
        self.directory = Path(directory).resolve()
        self.fallback = fallback
        self.files = {
            UPDATE_CATALOG_URL: self.directory / CATALOG_FILENAME,
            f"{UPDATE_CATALOG_URL}.sig": self.directory / f"{CATALOG_FILENAME}.sig",
        }
        # This document is still untrusted here. Only safe, flat filenames are
        # mapped, and the updater authenticates it before requesting an archive.
        payload = json.loads(self.files[UPDATE_CATALOG_URL].read_bytes())
        for definition in payload["components"].values():
            url = definition["url"]
            filename = urlsplit(url).path.rsplit("/", 1)[-1]
            if not _ARCHIVE_NAME.fullmatch(filename):
                raise InstallStateError("Complete setup contains an unsafe archive name.")
            path = (self.directory / filename).resolve()
            if path.parent != self.directory:
                raise InstallStateError("Complete setup archive escapes its directory.")
            self.files[url] = path

    def fetch(self, url, etag=None):
        path = self.files.get(url)
        if path is not None and path.is_file():
            return FetchResponse(200, {"Content-Length": path.stat().st_size}, path.open("rb"))
        if self.fallback is not None:
            return self.fallback.fetch(url, etag=etag)
        raise InstallStateError("Complete setup is incomplete. Extract the entire ZIP again.")


def install_bundled_components(directory, *, manager=None, progress=None, online_fallback=True):
    """Install missing components without changing existing component versions.

    Catalog signatures, expiration, rollback protection, hashes, extraction limits
    and atomic activation are all enforced by ComponentUpdateManager.
    """

    manager = manager or create_update_manager()
    missing = components_needing_repair(manager)
    if not missing:
        return []

    network = HTTPSFetcher(manager.allowed_hosts) if online_fallback else None
    bundled = BundleFetcher(directory, fallback=network)
    original_fetcher = manager.fetcher
    try:
        manager.fetcher = bundled
        try:
            catalog = manager.load_catalog(allow_offline=False)
        except (CatalogExpiredError, RollbackProtectionError, ComponentDowngradeError) as old_catalog_error:
            # An old setup must not disable expiry or downgrade protection. Obtain
            # current signed metadata instead; matching immutable archives can
            # still be served locally, and newer ones come from GitHub.
            if network is None:
                raise
            manager.fetcher = network
            try:
                catalog = manager.load_catalog(allow_offline=False)
            except Exception as exc:
                exc.add_note(f"The bundled catalog could not be used: {old_catalog_error}. Refreshing signed metadata also failed.")
                raise
            manager.fetcher = bundled

        # Verify all available local payloads and the whole installation's peak
        # space requirement before activating the first component.
        cumulative = peak = 0
        for component in missing:
            definition = catalog.components[component]
            path = bundled.files.get(definition.url)
            if path is not None and path.is_file():
                with path.open("rb") as handle:
                    digest = hashlib.file_digest(handle, "sha256").hexdigest()
                if path.stat().st_size != definition.size or digest != definition.sha256:
                    raise DownloadVerificationError(f"The bundled {component} archive failed its signed size/checksum verification: {path.name}")
                with zipfile.ZipFile(path) as archive:
                    entries = manager._validated_archive_entries(archive)
                    expanded = sum(info.file_size for info, _, is_dir in entries if not is_dir)
            else:
                # Updated remote payloads have no trusted expanded size yet.
                # Check the download now and its exact expanded size afterwards.
                if network is None:
                    raise InstallStateError(f"The {component} archive is missing. Extract the entire setup ZIP again.")
                expanded = 0
            cumulative += expanded
            peak = max(peak, cumulative + definition.size)
        manager.ensure_disk_space(peak)

        installed = []
        for index, component in enumerate(missing):
            def report(value, *, name=component, offset=index):
                if progress is not None:
                    progress(name, (offset * 100 + value) // len(missing))

            try:
                installed.append(manager.install_component(catalog, component, progress=report))
            except Exception as exc:
                exc.add_note(f"Could not install or repair {component}. Run the complete setup again after resolving the reason above.")
                raise
        return installed
    finally:
        manager.fetcher = original_fetcher


def components_needing_repair(manager):
    return [name for name in COMPONENT_NAMES if manager.installation_problem(name) is not None]
