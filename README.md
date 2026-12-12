# BlenderLODGen — LODGen fork

[![Build extension](https://github.com/biologed/BlenderLODGen/actions/workflows/build.yml/badge.svg)](https://github.com/biologed/BlenderLODGen/actions/workflows/build.yml)

Fork of [F1dg3tXD/LODGen](https://github.com/F1dg3tXD/LODGen), with automated Blender Extension packaging.
The manifest requires Blender **4.5 or newer**; CI builds and checks registration on **4.5.1** and **5.3.1**.
Blender 6 is not currently tested.

**LODGen** is a Blender addon designed to simplify Level of Detail (LOD) creation for game assets.
Quickly generate multiple LOD meshes with progressive decimation — all within Blender’s 3D View, no complex setup required.

> [!WARNING]
> The generator is still the upstream 0.0.5 implementation. It can delete unrelated objects
> in a collection matching the source object's base name, drops object transforms, and
> reduces later levels more aggressively than simple halving. Work on a copy.
> A successful package build/registration check does not establish safe generation or visual quality.

---

## Generate LODs for Games in 3 Clicks or Less
### ***Yes, I counted :skull:***

Select your meshes, add them to the list, and hit generate. That’s it.

---

## Features

- Add multiple objects to the LOD generation list with one click  
- Control decimation scale per LOD step via a simple slider  
- Set number of LOD iterations (default: 6)  
- Creates a hidden source and an evaluated LOD0 mesh
- Generates LOD0 as a clean base with modifiers applied  
- Automatically creates and reuses dedicated LOD collections per object  
- Uses Blender's built-in Decimate modifier for reduced levels
- Seamless workflow integration in the 3D View **N-panel** under the **Create** tab  

---

## Installation

1. Download `lod_gen-<version>.zip` from [Releases](https://github.com/biologed/BlenderLODGen/releases),
   or from a successful [Build extension workflow](https://github.com/biologed/BlenderLODGen/actions/workflows/build.yml)
   under **Artifacts**. The artifact is the installer ZIP itself; do not unpack it.
2. In Blender, open **Edit → Preferences → Add-ons → Install from Disk…** and select that ZIP.
3. Enable **LODGen**.

Do not use GitHub's **Code → Download ZIP** as the installer.
This fork currently keeps the upstream extension ID, `lod_gen`; it replaces the upstream installation.

---

## Usage

1. Select the mesh objects you want to create LODs for.  
2. Click **Add Selected Objects** in the LODGen panel (3D View → Sidebar → Create → LODGen).  
3. Adjust **Decimation Scale** and **Iterations** as desired (default 0.5 scale, 6 iterations).  
4. Hit **Generate LODs** and watch the magic happen.  

Generated levels appear in dedicated collections. See the warning above before generating or regenerating LODs.

---

## Building from source

This is a Python extension: no native compiler or separate Windows/macOS/Linux builds are needed.
Create a `dist/` directory if it does not exist, then use Blender's own extension builder:

```shell
blender --background --factory-startup --command extension validate .
blender --background --factory-startup --command extension build --source-dir . --output-dir dist
blender --background --factory-startup --command extension validate dist/lod_gen-0.0.5.zip
blender --background --factory-startup --disable-autoexec --python-exit-code 1 --python scripts/check_package.py -- dist/lod_gen-0.0.5.zip --register
```

Replace `0.0.5` with the version in `blender_manifest.toml` when it changes.
The `[build].paths` list controls the package contents; add new runtime modules/assets there.
The installer excludes repository metadata, CI scripts and build output.
The check imports the built ZIP from a temporary directory, registers/unregisters twice,
and does not open or save a user `.blend` or preferences.

### GitHub Actions and releases

- Pushes to `main`, pull requests and **Run workflow** validate/build the ZIP on both CI Blender versions.
- The ZIP built with Blender 5.3.1 is uploaded directly as an artifact, without an extra ZIP wrapper.
- A pushed tag **`v<manifest version>`** publishes the tested ZIP and `SHA256SUMS` to GitHub Releases
  only after both matrix jobs pass. A mismatched tag fails, and an existing release is not overwritten.
- No personal access token or repository secrets are required: publishing uses `GITHUB_TOKEN`
  with write permission only in the release job.
- GitHub Actions and Blender downloads are pinned to commit SHAs and SHA-256 checksums respectively.
  Downloads can fall back to release mirrors, but must always match the same pinned checksum.

For a new release, update the version in `blender_manifest.toml` (and the legacy `bl_info` version
in `__init__.py` while it remains), then commit and push those changes before tagging. For example:

```shell
git tag v0.0.6
git push origin v0.0.6
```

If GitHub has disabled workflows in the fork, enable them in its **Actions** tab first.
These checks cover packaging and registration, not LOD geometry, viewport appearance or export compatibility.

---

## License

This addon is licensed under the **GNU General Public License v3.0 (GPL-3.0)**

See [LICENSE](./LICENSE) for details.

---

## Contributing

Contributions, suggestions, and bug reports are welcome!  
Feel free to open issues or pull requests on the repo.

---

## Support & Contact

If you find this addon useful or have questions, reach out via the repo or contact me via Discord. 

[F1dg3t's Workshop](https://discord.gg/HE6YhEcFfz)

[Direct Message](https://discord.com/users/342748613669027870)
