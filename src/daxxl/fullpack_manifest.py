from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import urlparse
from zipfile import ZIP_DEFLATED, ZipFile

from daxxl.assembler.downloader import get_asset_version_cache_location
from daxxl.assembler.platforms.zip_assembler import ZipAssembler
from daxxl.defs import CACHE_DIR, DevRelease, Side
from daxxl.models.gtnh_version import ExtraAsset, GTNHVersion
from daxxl.models.mod_info import GTNHModInfo
from daxxl.models.versionable import Versionable
from daxxl.utils import atomic_write_text

AssetPathResolver = Callable[[Versionable, GTNHVersion], Path]
InstallationPlan = dict[str, Any]


def _config_source_files(assembler: ZipAssembler) -> list[str]:
    return sorted(
        path for path in assembler.modified_config_files if any(path not in assembler.exclusions[side] for side in (Side.CLIENT_JAVA9, Side.SERVER_JAVA9))
    )


def fullpack_config_cache_path(assembler: ZipAssembler) -> Path:
    """Identify the source config files needed by both installation plans."""
    _, version = assembler.get_config()
    identity = json.dumps([version.browser_download_url, _config_source_files(assembler)])
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    return CACHE_DIR / "fullpack-config" / f"{digest}.zip"


async def prepare_fullpack_config(assembler: ZipAssembler) -> Path:
    """Cache only config sources that must be rewritten for installation."""
    path = fullpack_config_cache_path(assembler)
    if path.exists():
        return path

    config, version = assembler.get_config()
    source_path = get_asset_version_cache_location(config, version)
    if not source_path.exists():
        assert version.browser_download_url is not None
        await assembler.context.downloader._download_file(version.browser_download_url, source_path, {})

    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as temporary_directory:
        temporary_path = Path(temporary_directory) / path.name
        with ZipFile(source_path) as source, ZipFile(temporary_path, "w", compression=ZIP_DEFLATED) as target:
            for filename in _config_source_files(assembler):
                target.writestr(filename, source.read(filename))
        temporary_path.replace(path)
    return path


def fullpack_manifest_path(manifest_path: Path, side: Side = Side.CLIENT_JAVA9) -> Path:
    name = manifest_path.name if side.is_client() else f"{manifest_path.stem}-server{manifest_path.suffix}"
    return manifest_path.parent / "fullpack" / name


def build_fullpack_manifest(
    assembler: ZipAssembler,
    asset_path: AssetPathResolver = get_asset_version_cache_location,
    *,
    side: Side = Side.CLIENT_JAVA9,
    server_assets_url: str | None = None,
) -> InstallationPlan:
    """Describe how to install a Java 17+ runtime from the resolved release."""
    files: list[dict[str, Any]] = []
    for mod, version in assembler.get_mods(side):
        files.append(_mod_file(mod, version))

        if mod.name == "lwjgl3ify":
            patch = next(asset for asset in version.extra_assets if asset.filename is not None and asset.filename.endswith("forgePatches.jar"))
            launcher = {
                "path": ".gtnh/launcher/lwjgl3ify-forgePatches.jar" if side.is_client() else "lwjgl3ify-forgePatches.jar",
                "url": _extra_asset_url(mod, patch),
            }
            _add_authentication(launcher, mod)
            files.append(launcher)

    config, config_version = assembler.get_config()
    exclusions = [path.rstrip("/") for path in assembler.exclusions[side].exclusions]
    exclusions.extend(sorted(assembler.excluded_config_files - set(exclusions)))

    config_archive: dict[str, Any] = {"url": _download_url(config, config_version)}
    if exclusions:
        config_archive["exclude"] = exclusions
    _add_authentication(config_archive, config)

    archives = [config_archive]
    if side.is_client():
        translations = assembler.context.assets.translations
        for version in translations.versions:
            translation_archive: dict[str, Any] = {
                "url": _download_url(translations, version),
                "keepExisting": True,
            }
            _add_authentication(translation_archive, translations)
            archives.append(translation_archive)
    else:
        if server_assets_url is None:
            raise ValueError("Server assets URL is required for a server full-pack manifest")
        archives.append(
            {
                "url": server_assets_url,
                "keepExisting": True,
            }
        )

    config_path = asset_path(config, config_version)
    with ZipFile(config_path) as config_zip:
        text_files = {
            destination: assembler._modify_config_file(destination, config_zip.read(destination)).decode("utf-8")
            for destination in assembler.modified_config_files
            if destination not in assembler.exclusions[side]
        }

    return {
        "version": 1,
        "dailyBuild": assembler.context.counter.get_last_successful_dev_build_id(DevRelease.DAILY),
        "files": files,
        "archives": archives,
        "textFiles": text_files,
    }


def write_fullpack_manifest(
    manifest_path: Path,
    assembler: ZipAssembler,
    asset_path: AssetPathResolver = get_asset_version_cache_location,
    *,
    side: Side = Side.CLIENT_JAVA9,
    server_assets_url: str | None = None,
) -> None:
    path = fullpack_manifest_path(manifest_path, side)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (
        json.dumps(
            build_fullpack_manifest(assembler, asset_path, side=side, server_assets_url=server_assets_url),
            indent=2,
            ensure_ascii=False,
        )
        + "\n"
    )
    atomic_write_text(path, data)


def _mod_file(mod: GTNHModInfo, version: GTNHVersion) -> dict[str, Any]:
    if version.filename is None:
        raise ValueError(f"Asset {mod.name!r} version {version.version_tag!r} has no filename")

    entry: dict[str, Any] = {
        "path": (PurePosixPath("mods") / version.filename).as_posix(),
        "url": _download_url(mod, version),
    }
    if mod.is_github():
        entry["owner"] = _repository_name(mod)
        if _is_gtnh_repository(mod):
            if mod.private:
                assert version.maven_url is not None
                entry["maven"] = _maven_coordinates(version.maven_url)
            else:
                entry["maven"] = f"com.github.GTNewHorizons:{mod.name}:{version.version_tag}"
    _add_authentication(entry, mod)
    return entry


def _download_url(asset: Versionable, version: GTNHVersion) -> str:
    if isinstance(asset, GTNHModInfo):
        if asset.private:
            url = version.maven_url
        else:
            url = version.jar_page if asset.is_github() else version.jar_url
    else:
        url = version.download_url if asset.private else version.browser_download_url
    if url is None:
        raise ValueError(f"Asset {asset.name!r} version {version.version_tag!r} has no download URL")
    return url


def _extra_asset_url(mod: GTNHModInfo, asset: ExtraAsset) -> str:
    url = asset.download_url if mod.private else asset.browser_download_url
    if url is None:
        raise ValueError(f"Extra asset for {mod.name!r} has no download URL")
    return url


def _add_authentication(entry: dict[str, Any], asset: Versionable) -> None:
    if asset.private and urlparse(entry["url"]).hostname == "api.github.com":
        entry["authentication"] = "github"


def _maven_coordinates(url: str) -> str:
    path = urlparse(url).path
    prefix = "/repository/releases/"
    if not path.startswith(prefix):
        raise ValueError(f"Unsupported Maven URL: {url}")

    parts = path.removeprefix(prefix).split("/")
    if len(parts) < 4:
        raise ValueError(f"Unsupported Maven URL: {url}")

    group = ".".join(parts[:-3])
    artifact, version = parts[-3:-1]
    return f"{group}:{artifact}:{version}"


def _repository_name(mod: GTNHModInfo) -> str:
    assert mod.repo_url is not None
    return PurePosixPath(urlparse(mod.repo_url).path).name.removesuffix(".git")


def _is_gtnh_repository(mod: GTNHModInfo) -> bool:
    if mod.repo_url is None:
        return False
    url = urlparse(mod.repo_url)
    parts = [part for part in url.path.split("/") if part]
    return url.hostname == "github.com" and len(parts) == 2 and parts[0] == "GTNewHorizons"
