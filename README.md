# BlenderLODGen — LODGen fork

[![Build extension](https://github.com/biologed/BlenderLODGen/actions/workflows/build.yml/badge.svg)](https://github.com/biologed/BlenderLODGen/actions/workflows/build.yml)

Fork of [F1dg3tXD/LODGen](https://github.com/F1dg3tXD/LODGen), with create-only batch generation, explicit single-level rebuilding and automated Blender Extension packaging.
The manifest requires Blender **4.5 or newer**; CI builds, checks registration and runs synthetic generation regressions on **4.5.1** and **5.3.1**.
Blender 6 is not currently tested.

**LODGen** is a Blender addon designed to simplify Level of Detail (LOD) creation for game assets.
Create independent editable LOD snapshots using Blender's built-in Decimate modifier.

> [!WARNING]
> Version 0.2.0 targets **static meshes**, not automatic retopology or export.
> Creation never overwrites existing sets. A separate rebuild action can replace one derived mesh
> only after confirmation; Source, LOD0 and other levels are protected.
> Per-part simplification and visual checks on real assets are still separate work.
> Inspect silhouettes, thin parts, UVs and shading before accepting any generated level.

---

## Safe static LOD creation

Select source meshes in Object Mode, add them to the list, then create a new LOD set.

---

## Features

- Batch creation, with preflight of the entire list before allocating output.
- Constant ratio to the previous level: `0.5` targets `100% → 50% → 25% → 12.5%`, not `100% → 50% → 12.5%`.
- Three levels by default, including LOD0; one to eight levels are supported.
- Separate editable meshes, preserving object transforms, parenting, material overrides and data layers.
- LOD0 uses the viewport-evaluated mesh at the current frame, not render-only modifier settings.
  Source modifiers and source geometry are not applied or edited.
- Ownership uses metadata and a source datablock reference, never collection names or stripped `.001` suffixes.
- All newly created data is rolled back if any source fails; temporary meshes are removed on success.
- Explicit Source/LOD viewport preview in **N → Create → LODGen**.
- Confirmed rebuild of one derived level from the previous LOD, with stale-confirmation checks and rollback.

---

## Installation

1. Download `lod_gen-<version>.zip` from [Releases](https://github.com/biologed/BlenderLODGen/releases),
   or from a successful [Build extension workflow](https://github.com/biologed/BlenderLODGen/actions/workflows/build.yml)
   under **Artifacts**. The artifact is the installer ZIP itself; do not unpack it.
2. Disable the old upstream **LODGen** first, if it is enabled.
3. In Blender, open **Edit → Preferences → Add-ons → Install from Disk…** and select that ZIP.
4. Enable this fork's **LODGen**.

Do not use GitHub's **Code → Download ZIP** as the installer.
This fork keeps the upstream extension ID, `lod_gen`. Installing into a different extension repository
can create a second installation rather than update the first; do not enable both at once.
The fork refuses registration if LODGen's Scene properties are already present.

---

## Usage

1. In **Object Mode**, select visible static source meshes.
2. Click **Add Selected Meshes** in **3D View → Sidebar → Create → LODGen**.
3. Set **Ratio to Previous** and **Levels (Including LOD0)**; defaults are `0.5` and `3`.
4. Click **Create New LOD Sets**.
5. Select an entry in the list and use **Source** or **LOD0/LOD1/…** under **Preview**.

Creation leaves source geometry, materials, transforms, selection and visibility unchanged.
Snapshots are grouped under `LODGen — <source name>` and initially hidden in every view layer.
They are disabled for rendering: the original keeps its previous render visibility.
Preview shows/selects a level only in the active view layer; it never changes render flags.
In Local View, the shown target is included in that viewport's isolation.
Triangle labels are counts recorded at creation/rebuild, not live statistics after hand editing.
Use **Source** to return to the original before editing it.

### Rebuild one derived level

1. Select the source entry in the list. The original source may remain hidden while previewing a LOD.
2. Under **Rebuild one derived level**, choose **Target LOD** (`1` or higher) and **Rebuild Ratio**.
3. Click **Rebuild LOD…**, review the input and target triangle counts, check
   **Discard mesh edits on this LOD**, and confirm.

`LOD2` is rebuilt from the **current LOD1**, including its hand edits and supported viewport modifiers.
It is **not** rebuilt from Source, and does not trigger a cascade into LOD3 or later levels.
LOD0 is not refreshed automatically after editing Source.
The target Object, parent, transforms, collection links, material bindings, selection and visibility stay intact;
only its mesh is replaced, together with the recorded triangle count/rebuild ratio.
The selected mesh's geometry, UVs, colors, weights and custom normals are replaced by the reduced input.

The confirmation token covers the actual input geometry and target data. Changing either while the
dialog is open invalidates the request. Evaluation or installation errors restore the old target mesh and metadata.
The operator has native Undo support; it does not offer a last-operation adjustment panel that could bypass confirmation.

For this safety stage:

- Input and target must have aligned world transforms, matching material bindings and matching vertex-group definitions.
- The target must have no modifiers; supported static modifiers on the input are evaluated on a private copy.
- Shared/instanced/linked collections, target Object references outside its level, ambiguous levels and unsupported rigs/data
  cause refusal, not automatic repair. Shared **mesh data** is supported: its other users retain the old mesh.
- Unused replaced meshes are removed only with verified ownership, no other users, no fake user and no asset/library flags.
  Meshes from 0.1.0 have no mesh-ownership tags and are retained rather than guessed safe to delete.
  Such detached legacy meshes can remain as orphans until Blender/manual purging; this is not a permanent backup.
- A cleanup warning after successful installation does not claim that the rebuild was rolled back.

### Existing sets and limitations

- If any requested source already has a set owned by this fork, the **whole request is refused**.
  Creation never replaces existing levels or guesses whether they changed; only the separate confirmed rebuild can replace one.
- Old upstream LODGen collections and unrelated objects are not adopted, cleared or migrated.
- After editing Source, its snapshots do not update automatically. Rebuild updates only the explicitly selected derived level.
  Updating LOD0 from Source or rebuilding an entire chain is not implemented.
- Sources must be local, visible static meshes. Shape keys, animated data, constraints, rigs,
  Geometry Nodes, simulation modifiers, library overrides, physics bodies, instancing and bone/vertex parenting
  are rejected instead of silently baking unsupported behavior.
- Other supported modifiers are evaluated at the current frame. The snapshots are not live modifier stacks;
  animation through external modifier dependencies is not preserved or comprehensively diagnosed.
- Ratios are targets, not a visual-quality guarantee or an exact budget for every topology.
  Decimate can lose small islands or thin details; component-specific protection is not implemented yet.
- This version does not merge materials, bake textures, create colliders, save `.blend` files or export to a game engine.

---

## Building from source

This is a Python extension: no native compiler or separate Windows/macOS/Linux builds are needed.
Create a `dist/` directory if it does not exist, then use Blender's own extension builder:

```shell
blender --background --factory-startup --command extension validate .
blender --background --factory-startup --command extension build --source-dir . --output-dir dist
blender --background --factory-startup --command extension validate dist/lod_gen-0.2.0.zip
blender --background --factory-startup --disable-autoexec --python-exit-code 1 --python scripts/check_package.py -- dist/lod_gen-0.2.0.zip --register --tests
```

Replace `0.2.0` with the version in `blender_manifest.toml` when it changes.
The `[build].paths` list controls the package contents; add new runtime modules/assets there.
The installer excludes repository metadata, CI scripts and build output.
The check imports the built ZIP from a temporary directory and registers/unregisters twice.
With `--tests`, it also runs synthetic scenes from `tests/`, covering budgets, data preservation,
ownership, rollback, context guards, preview and single-level rebuild behavior, including native Undo/Redo snapshots.
It never opens or saves a user `.blend` or preferences.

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
git tag v0.2.1
git push origin v0.2.1
```

If GitHub has disabled workflows in the fork, enable them in its **Actions** tab first.
These checks cover packaging, registration and synthetic generation/rebuild behavior, not real-asset visual quality,
the interactive confirmation dialog or export compatibility.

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
