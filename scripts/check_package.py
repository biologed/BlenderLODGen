"""Verify the installer ZIP; optionally smoke-test it in a factory Blender."""

import sys

sys.dont_write_bytecode = True

import argparse
import importlib
from pathlib import Path
import tempfile
import tomllib
import unittest
import zipfile


ROOT = Path(__file__).resolve().parents[1]
MANIFEST = "blender_manifest.toml"


def check_package(archive_path):
    source_manifest = tomllib.loads((ROOT / MANIFEST).read_text(encoding="utf-8"))
    expected_name = f"{source_manifest['id']}-{source_manifest['version']}.zip"
    if archive_path.name != expected_name:
        raise ValueError(f"Expected installer name {expected_name!r}, got {archive_path.name!r}")

    expected_files = {MANIFEST}
    for relative_path in source_manifest["build"]["paths"]:
        source = (ROOT / relative_path).resolve()
        if not source.is_relative_to(ROOT) or not source.exists():
            raise ValueError(f"Invalid build path: {relative_path!r}")
        files = source.rglob("*") if source.is_dir() else [source]
        expected_files.update(
            path.relative_to(ROOT).as_posix() for path in files if path.is_file()
        )

    with zipfile.ZipFile(archive_path) as archive:
        names = [entry.filename for entry in archive.infolist() if not entry.is_dir()]
        if len(names) != len(set(names)):
            raise ValueError("Installer contains duplicate file entries")
        if set(names) != expected_files:
            missing = sorted(expected_files - set(names))
            extra = sorted(set(names) - expected_files)
            raise ValueError(f"Installer contents differ from build paths: missing={missing}, extra={extra}")

        manifest = tomllib.loads(archive.read(MANIFEST).decode("utf-8"))
        for field in ("id", "version"):
            if manifest[field] != source_manifest[field]:
                raise ValueError(f"Installer manifest {field!r} differs from source")

        for name in sorted(expected_files - {MANIFEST}):
            payload = archive.read(name)
            if payload != (ROOT / name).read_bytes():
                raise ValueError(f"Packaged file differs from source: {name}")
            if name.endswith(".py"):
                compile(payload, name, "exec")

    print(f"Package verified: {archive_path.name}, {len(expected_files)} files")
    return manifest


def check_registration(archive_path, manifest, *, run_tests=False):
    import addon_utils
    import bpy

    if not bpy.app.background or bpy.data.filepath:
        raise RuntimeError("Run registration checks in background Blender without a user .blend")

    package_name = manifest["id"]
    if package_name in sys.modules:
        raise RuntimeError(f"Refusing to replace an already loaded package: {package_name}")

    before_properties = set(bpy.types.Scene.bl_rna.properties.keys())
    before_load_handlers = list(bpy.app.handlers.load_post)
    with tempfile.TemporaryDirectory(prefix="lodgen-package-") as directory:
        package_dir = Path(directory) / package_name
        with zipfile.ZipFile(archive_path) as archive:
            archive.extractall(package_dir)
        sys.path.insert(0, directory)
        try:
            addon = importlib.import_module(package_name)
            def raise_error(error):
                raise error

            for cycle in range(2):
                enabled = addon_utils.enable(package_name, default_set=False, handle_error=raise_error)
                if enabled is None:
                    raise RuntimeError("Native addon enable failed")
                try:
                    if not callable(addon.unregister):
                        raise RuntimeError("Add-on has no unregister function")
                    if not bpy.app.timers.is_registered(addon.main._initialize_levels):
                        raise RuntimeError("Native enable must defer scene access until restrictions are lifted")
                    if cycle == 0:
                        # Background scripts do not run the UI event loop. Simulate
                        # its first safe tick; the second cycle tests cancellation
                        # while initialization is still pending.
                        addon.main._initialize_levels()
                finally:
                    addon_utils.disable(package_name, default_set=False, handle_error=raise_error)
                after_properties = set(bpy.types.Scene.bl_rna.properties.keys())
                if after_properties != before_properties:
                    raise RuntimeError("Registration cycle left changed Scene properties")
                if bpy.app.timers.is_registered(addon.main._initialize_levels):
                    raise RuntimeError("Disabling left an initialization timer")
                if list(bpy.app.handlers.load_post) != before_load_handlers:
                    raise RuntimeError("Disabling left changed load handlers")
            if run_tests:
                addon.register()
                try:
                    suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"), pattern="test_*.py")
                    if suite.countTestCases() == 0:
                        raise RuntimeError("No generation tests were discovered")
                    result = unittest.TextTestRunner(verbosity=2).run(suite)
                    if not result.wasSuccessful():
                        raise RuntimeError("Generation regression tests failed")
                finally:
                    addon.unregister()
        finally:
            sys.path.remove(directory)
            for name in list(sys.modules):
                if name == package_name or name.startswith(package_name + "."):
                    del sys.modules[name]

    print(f"Native enable/disable passed twice in Blender {bpy.app.version_string}")
    if not run_tests:
        print("LOD generation and visual quality were not tested.")
    else:
        print("Synthetic generation/rebuild regressions passed; visual asset quality was not tested.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path, help="ZIP produced by Blender's extension build command")
    parser.add_argument("--register", action="store_true", help="Also test registration; requires background Blender")
    parser.add_argument("--tests", action="store_true", help="Run synthetic generation regressions from tests/ in background Blender")
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else sys.argv[1:]
    args = parser.parse_args(argv)
    archive_path = args.archive.resolve()
    manifest = check_package(archive_path)
    if args.register or args.tests:
        check_registration(archive_path, manifest, run_tests=args.tests)


if __name__ == "__main__":
    main()
