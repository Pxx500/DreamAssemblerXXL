import asyncio
import io
import json
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse
from zipfile import ZipFile

import pytest
from httpx import AsyncClient, MockTransport, Request, Response

from daxxl import fullpack_manifest as fullpack
from daxxl.app_context import AppContext
from daxxl.assembler import downloader
from daxxl.assembler.platforms.zip_assembler import ZipAssembler
from daxxl.defs import DevRelease, Side
from daxxl.fullpack_manifest import write_fullpack_manifest


def test_compact_config_preserves_both_plans_and_reuses_only_required_sources(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "test")
    monkeypatch.setattr(downloader, "CACHE_DIR", tmp_path / "downloads")
    monkeypatch.setattr(fullpack, "CACHE_DIR", tmp_path / "cache")
    source = io.BytesIO()
    with ZipFile(source, "w") as archive:
        archive.writestr("config/txloader/load/mainmenu/version.txt", "stale")
        archive.writestr("config/GTNewHorizons/dreamcraft.cfg", "S:ModPackVersion=stale\n")
        archive.writestr("config/DreamCoreMod.properties", "displayedModpackVersion=stale\n")
        archive.writestr("unused-binary.dat", b"x" * 1_000_000)
    requests: list[Request] = []

    def respond(request: Request) -> Response:
        requests.append(request)
        return Response(200, content=source.getvalue())

    async def run() -> None:
        async with AsyncClient(transport=MockTransport(respond)) as client:
            context = AppContext(client)
            release = context.release_service.get_release("daily")
            assert release is not None
            assembler = ZipAssembler(context, release)
            for side in (Side.CLIENT_JAVA9, Side.SERVER_JAVA9):
                for mod, version in assembler.get_mods(side):
                    if mod.private:
                        version.maven_url = (
                            f"https://nexus.gtnewhorizons.com/repository/releases/com/github/GTNewHorizons/{mod.name}/{version.version_tag}/mod.jar"
                        )
            original_path = downloader.get_asset_version_cache_location(*assembler.get_config())
            compact_path = await fullpack.prepare_fullpack_config(assembler)
            assert len(requests) == 1
            assert str(requests[0].url) == assembler.get_config()[1].browser_download_url
            assert compact_path.stat().st_size < original_path.stat().st_size / 100
            with ZipFile(compact_path) as archive:
                assert set(archive.namelist()) == set(assembler.modified_config_files)
            for side in (Side.CLIENT_JAVA9, Side.SERVER_JAVA9):
                kwargs = {"side": side, "server_assets_url": "https://example.com/server-assets.zip"}
                assert fullpack.build_fullpack_manifest(assembler, lambda *_: compact_path, **kwargs) == fullpack.build_fullpack_manifest(
                    assembler, lambda *_: original_path, **kwargs
                )

            original_path.unlink()
            assert await fullpack.prepare_fullpack_config(assembler) == compact_path
            assert not original_path.exists()
            assert len(requests) == 1
            _, version = assembler.get_config()
            version.browser_download_url = "https://example.com/new-config.zip"
            assert fullpack.fullpack_config_cache_path(assembler) != compact_path

    asyncio.run(run())


def test_daily_manifest_writes_a_matching_fullpack_installation_plan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "test")
    client = AsyncClient()
    context = AppContext(client)
    release = context.release_service.get_release("daily")
    assert release is not None
    assembler = ZipAssembler(context, release)

    resolved_mods = assembler.get_mods(Side.CLIENT_JAVA9)
    for mod, version in resolved_mods:
        if mod.private:
            group = "tuhljin.automagy" if mod.name == "Automagy-GTNH" else "com.github.GTNewHorizons"
            version.maven_url = (
                "https://nexus.gtnewhorizons.com/repository/releases/"
                f"{group.replace('.', '/')}/{mod.name}/{version.version_tag}/{mod.name}-{version.version_tag}.jar"
            )

    originals = {
        "config/txloader/load/mainmenu/version.txt": b"stale",
        "config/GTNewHorizons/dreamcraft.cfg": b"S:ModPackVersion=stale\n",
        "config/DreamCoreMod.properties": b"displayedModpackVersion=stale\n",
    }
    config_path = tmp_path / "config.zip"
    with ZipFile(config_path, "w") as archive:
        for destination, content in originals.items():
            archive.writestr(destination, content)

    manifest_path = tmp_path / "releases/manifests/daily.json"
    write_fullpack_manifest(manifest_path, assembler, asset_path=lambda _asset, _version: config_path)
    plan = json.loads((manifest_path.parent / "fullpack" / manifest_path.name).read_text(encoding="utf-8"))
    asyncio.run(client.aclose())

    assert set(plan) == {"version", "dailyBuild", "files", "archives", "textFiles"}
    assert plan["version"] == 1
    assert plan["dailyBuild"] == context.counter.get_last_successful_dev_build_id(DevRelease.DAILY)

    files = plan["files"]
    assert isinstance(files, list)
    files_by_path = {entry["path"]: entry for entry in files}
    assert len(files) == len(resolved_mods) + 1

    for mod, version in resolved_mods:
        assert version.filename is not None
        entry = files_by_path[f"mods/{version.filename}"]
        assert version.origin is not None
        expected_url = version.maven_url if mod.private else version.origin.browser_download_url if mod.is_github() else version.origin.download_url
        assert entry["url"] == expected_url

        if mod.is_github():
            assert mod.repo_url is not None
            repo = PurePosixPath(urlparse(mod.repo_url).path).name
            assert entry["owner"] == repo
            if mod.repo_url.startswith("https://github.com/GTNewHorizons/"):
                group = "tuhljin.automagy" if mod.name == "Automagy-GTNH" else "com.github.GTNewHorizons"
                assert entry["maven"] == f"{group}:{mod.name}:{version.version_tag}"
        else:
            assert "owner" not in entry
            assert "maven" not in entry

        assert "authentication" not in entry

    lwjgl = next(version for mod, version in resolved_mods if mod.name == "lwjgl3ify")
    launcher_asset = next(asset for asset in lwjgl.extra_assets if (asset.filename or "").endswith("forgePatches.jar"))
    assert files_by_path[".gtnh/launcher/lwjgl3ify-forgePatches.jar"] == {
        "path": ".gtnh/launcher/lwjgl3ify-forgePatches.jar",
        "url": launcher_asset.browser_download_url,
    }

    archives = plan["archives"]
    assert isinstance(archives, list)
    config, config_version = assembler.get_config()
    exclusions = list(assembler.exclusions[Side.CLIENT_JAVA9].exclusions)
    exclusions.extend(sorted(assembler.excluded_config_files - set(exclusions)))
    assert archives[0] == {
        "url": config_version.browser_download_url,
        "exclude": exclusions,
    }
    assert archives[1:] == [
        {
            "url": version.browser_download_url,
            "keepExisting": True,
        }
        for version in context.assets.translations.versions
    ]

    assert plan["textFiles"] == {destination: assembler._modify_config_file(destination, content).decode("utf-8") for destination, content in originals.items()}

    removed_fields = {"packId", "variant", "runtime", "mode", "role", "size", "sha256"}
    for entry in [*files, *archives]:
        assert removed_fields.isdisjoint(entry)


def test_daily_server_manifest_uses_the_resolved_server_release(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "test")
    client = AsyncClient()
    context = AppContext(client)
    release = context.release_service.get_release("daily")
    assert release is not None
    assembler = ZipAssembler(context, release)

    resolved_mods = assembler.get_mods(Side.SERVER_JAVA9)
    for mod, version in resolved_mods:
        if mod.private:
            group = "tuhljin.automagy" if mod.name == "Automagy-GTNH" else "com.github.GTNewHorizons"
            version.maven_url = (
                "https://nexus.gtnewhorizons.com/repository/releases/"
                f"{group.replace('.', '/')}/{mod.name}/{version.version_tag}/{mod.name}-{version.version_tag}.jar"
            )

    originals = {
        "config/txloader/load/mainmenu/version.txt": b"stale",
        "config/GTNewHorizons/dreamcraft.cfg": b"S:ModPackVersion=stale\n",
        "config/DreamCoreMod.properties": b"displayedModpackVersion=stale\n",
    }
    config_path = tmp_path / "config.zip"
    with ZipFile(config_path, "w") as archive:
        for destination, content in originals.items():
            archive.writestr(destination, content)

    manifest_path = tmp_path / "releases/manifests/daily.json"
    write_fullpack_manifest(
        manifest_path,
        assembler,
        asset_path=lambda _asset, _version: config_path,
        side=Side.SERVER_JAVA9,
        server_assets_url="https://example.invalid/server-assets.zip",
    )
    plan = json.loads((manifest_path.parent / "fullpack" / "daily-server.json").read_text(encoding="utf-8"))
    asyncio.run(client.aclose())

    assert plan["version"] == 1
    assert {entry["path"] for entry in plan["files"] if entry["path"].startswith("mods/")} == {f"mods/{version.filename}" for _mod, version in resolved_mods}
    assert "lwjgl3ify-forgePatches.jar" in {entry["path"] for entry in plan["files"]}
    assert ".gtnh/launcher/lwjgl3ify-forgePatches.jar" not in {entry["path"] for entry in plan["files"]}
    config, config_version = assembler.get_config()
    exclusions = [path.rstrip("/") for path in assembler.exclusions[Side.SERVER_JAVA9].exclusions]
    exclusions.extend(sorted(assembler.excluded_config_files - set(exclusions)))
    assert plan["archives"] == [
        {
            "url": config_version.browser_download_url,
            "exclude": exclusions,
        },
        {
            "url": "https://example.invalid/server-assets.zip",
            "keepExisting": True,
        },
    ]
    assert plan["textFiles"] == {
        destination: assembler._modify_config_file(destination, content).decode("utf-8")
        for destination, content in originals.items()
        if destination not in assembler.exclusions[Side.SERVER_JAVA9]
    }
