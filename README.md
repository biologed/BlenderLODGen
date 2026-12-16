# BlenderLODGen — LODGen fork

[![Build extension](https://github.com/biologed/BlenderLODGen/actions/workflows/build.yml/badge.svg)](https://github.com/biologed/BlenderLODGen/actions/workflows/build.yml)

Fork of [F1dg3tXD/LODGen](https://github.com/F1dg3tXD/LODGen), with explicit reduction profiles, protected vertices, single-level rebuilding and reversible material optimization.
**Supported/tested Blender version: 5.3.1 only.** CI and downloads are pinned to this current release.
Older versions, including 4.5, are no longer supported or tested. Future releases need a new validation pass;
the minimum version in the manifest is not a claim that every newer version is supported.

**LODGen** is a Blender addon designed to simplify Level of Detail (LOD) creation for game assets.
Create editable LOD snapshots with regular cross sections, Blender's Decimate modifier and optional passes for distant levels.

> [!WARNING]
> Version 0.9.1 targets **static meshes**, not general-purpose retopology or export.
> Creation never overwrites existing sets. Rebuilding or deleting a derived level requires confirmation.
> Source and LOD0 are protected.
> Profiles do not infer wood/metal roles from names and do not guarantee the full silhouette or holes.
> Protection may keep more triangles than requested; the actual count and reason are reported.
> Inspect silhouettes, thin parts, UVs and shading before accepting any generated level.

---

## Safe static LOD creation

Select source meshes in Object Mode, add them to the list, then create a new LOD set.

---

## Features

- Batch creation, with preflight of the entire list before allocating output.
- Individual triangle budgets per level, relative to the previous LOD or to LOD0.
  The default schedule is `100% → 50% → 25%`.
- **LOD Count** slider from 1 to 8, including LOD0. New sets default to **LOD0–LOD2**.
- Per-level **Shape** control for round tubes, hoops, simple spheres and repeated narrow panel joints.
- Delete one previewed LOD1+ and renumber later levels without rebuilding them. Supports Undo/Redo.
- **Far LOD · Straighten Bends** removes shallow curvature from long parts. Enabled on LOD3 if planned.
- **Far LOD · Outer Shell** (experimental, off by default) trims low-visibility surfaces of distant opaque props.
- Separate editable meshes, preserving object transforms, parenting, material overrides and data layers.
- LOD0 uses the viewport-evaluated mesh at the current frame, not render-only modifier settings.
  Source modifiers and source geometry are not applied or edited.
- Ownership uses metadata and a source datablock reference, never collection names or stripped `.001` suffixes.
- All newly created data is rolled back if any source fails; temporary meshes are removed on success.
- Mesh and LOD lists in **N → Create → LODGen**: preview one listed mesh at a time, remembering its selected level.
- Confirmed rebuild of one derived level from the previous LOD, with stale-confirmation checks and rollback.
- Per-source General / Hard Surface / Thin Parts recipes and explicit binary-weight protection groups.
- Automatic preservation of **Mark Sharp** boundaries during creation, Far LOD and single-level rebuilds.
- Seam-aware UV/corner-field transfer and automatic protection of flat painted boundaries.
- Per-level **Materials** choices, estimated draw calls, optional texture resizing and packed Base Color bakes.
- **Tiled + Tint** can combine compatible wood, brick or fabric shaders while reusing the original repeating image.

---

## Installation

1. Download `lod_gen-<version>.zip` from [Releases](https://github.com/biologed/BlenderLODGen/releases),
   or from a successful [Build extension workflow](https://github.com/biologed/BlenderLODGen/actions/workflows/build.yml)
   under **Artifacts**. The artifact is the installer ZIP itself; do not unpack it.
2. Disable the old upstream **LODGen** first, if it is enabled.
3. In Blender, open **Edit → Preferences → Add-ons → Install from Disk…** and select that ZIP.
4. Enable this fork's **LODGen**.

Use **0.4.1 or later** rather than 0.4.0: it fixes native extension enabling/updating.
Scene-list initialization is deferred until Blender lifts its registration-time data restrictions;
disabling cancels pending initialization. This does not rebuild or save any meshes.

Do not use GitHub's **Code → Download ZIP** as the installer.
This fork keeps the upstream extension ID, `lod_gen`. Installing into a different extension repository
can create a second installation rather than update the first; do not enable both at once.
The fork refuses registration if LODGen's Scene properties are already present.

---

## Usage

1. In **Object Mode**, select visible static source meshes.
2. Click **Add Selected Meshes** in **3D View → Sidebar → Create → LODGen**.
3. Set **LOD Count** and **Default New-Level Ratio**; defaults are `3` and `0.5`.
4. Select each planned LOD to adjust **Target (%)**, **Shape**, **Far LOD** and optionally **Materials**.
5. Click **Create New LOD Sets**.
6. Select a mesh in the upper list, then a **Source / LOD0 / LOD1 / …** row to preview it in the viewport.

### Choosing the count and deleting a level

The **New sets** slider applies to all planned entries in the batch. The caption shows the exact range:
`1` creates LOD0 only, `3` creates LOD0–LOD2, `4` adds LOD3, and `8` goes through LOD7.
Source is not counted. Moving the slider never adds to or trims an existing set. **Current set** shows
the actual count for the selected source independently of the slider.

To shorten an existing set, select its source entry and preview a derived row in Object Mode.
Click **Delete LOD3…** (or the selected LOD number), review the object name and confirm. The previous
level becomes active. **Ctrl+Z** restores the deleted level, its edits and its row settings.
The minus button next to the source list still only removes the list entry.

Deleting a middle level closes the gap. For example, deleting LOD1 makes the former LOD2 the new LOD1.
Higher levels keep their meshes, materials, Shape and Far settings and percentages. Relative budgets now refer to
the new previous level. Standard object and collection names follow the new numbers; custom names stay intact.
Deletion requires a dedicated, local level collection and verified mesh ownership. Shared or pinned mesh
data is retained; a later shared mesh cannot be renumbered. A changed target invalidates the confirmation.

### Level list and triangle budgets

In **Object Mode**, switching meshes in the upper list shows and selects the last level you picked
for that mesh. Switching either list hides the other listed sources and their LODs in the active view layer.
Meshes outside the list stay visible if they were visible before, even in the same collection.
Before generation, switching meshes shows the source while keeping its planned level selected for editing.
Adding a batch to the list preserves the viewport selection.

The selected derived row exposes its own **Target (%)** and **Rebuild Selected LOD…** action.
Source and LOD0 are protected and have no rebuild button. Planned rows have no viewport object yet.
Selection only changes preview/selection in Object Mode, never geometry or render flags.
Selecting an owned level can open its set and level **Outliner eyes** in the active view layer.
Preview does not open hidden user parents, collections containing unrelated objects, shared collection eyes,
global viewport restrictions or excluded/selection-locked paths. Edit Mode is left alone.
If the viewport and row disagree, **Show LOD… in Viewport** restores the preview.
The list rebuild requires the actual target to be active, selected and visible, including at confirmation.

**Target (%)** is the requested triangle budget, **not the current mesh's measured percentage**
and not vertex-group protection weights:

| Budget mode | LOD1 | LOD2 | LOD3 | Nominal fractions of LOD0 |
|---|---:|---:|---:|---|
| **Relative Budget checked**: previous LOD | 50% | 50% | 25% | 50% / 25% / 6.25% |
| **Relative Budget unchecked**: absolute LOD0 | 50% | 25% | 6.25% | 50% / 25% / 6.25% |

For a new planned chain, switching the checkbox converts the nominal cumulative schedule.
For an **existing set**, it instead preserves each next single-level rebuild's triangle target using
the **actual current input counts**, including supported modifiers. It does not multiply percentages
as if every previous reduction had achieved its requested budget.
For example, with LOD0 = 28,000 and current LOD1 = 18,000, 50% of LOD1 requests 9,000 triangles:
the equivalent absolute budget is about 32.14% of LOD0, not 25%.
Conversion and list rebuilding use the same stored percentage as the panel. For example, 35% of 1,280
requests 448 triangles, without rounding down a second time in the confirmation dialog.
Custom percentages are retained when changing the default new-level ratio; existing sets are not reseeded.
Switching only converts settings: no mesh is rebuilt. The absolute mode uses the actual LOD0 snapshot,
not the current Source or old creation statistics. It **does not** change the geometry input:
LOD2 still reduces the current LOD1, preserving that level's hand edits.
Existing files retain their stored budget meaning; the internal `from_lod0` API is unchanged.

If a target exceeds the available previous LOD, the add-on keeps a separate full copy of that input
and reports the shortfall; it never upsamples or silently reconstructs from LOD0.
Conversion can legitimately produce **more than 100%**, for example when converting an absolute
target larger than the current previous mesh. This no longer makes the checkbox snap back.
The field has a 100% soft limit, not a clamp that silently changes the requested target.
Protection can exceed a lower budget; planar simplification or straightening can undershoot it. Percentages are not exact quotas.

The list shows **current editable triangles and actual percentage**, in the selected budget basis.
The selected row separately shows **Next target**, **Current mesh**, actual fractions of LOD0 and the previous LOD,
and the **last build's requested/actual counts and limitation reason**. A 7,000-triangle target is not relabeled
as 25% achieved if protection actually kept 18,000 triangles.
Objects with modifiers are marked; draw-time counts/percentages are mesh-only estimates,
while conversion and confirmation evaluate the actual supported input modifiers.
**Refresh Level List** reads externally added/removed owned levels without replacing meshes or existing settings.
Legacy sets import their saved rebuild ratio/reduction request where available, otherwise the new-level default.
No old set is automatically rebuilt or adopted by name.

The profile, protection group and transfer settings are **shared by that source entry**.
The target percentage, **Shape**, both **Far LOD** switches, **Bend Error (%)** and material settings belong to the selected level.
Changing settings alone never replaces a mesh. Existing levels have separate geometry and material actions.

### Shape · tubes, spheres and panel joints

| Shape | When to use it |
|---|---|
| **Regular Sections** | New LOD1 default. Reduce whole cross sections along a straight or curved tube, keep its sides evenly spaced and retain repeated narrow panel grooves. |
| **Simplify Details** | New LOD2+ default. Allow four-sided sections on bends and replace narrow grooves with one shared panel edge. At low budgets a simple untextured sphere can become a box. |
| **Classic** | Apply the selected profile to the whole mesh. This is the default for older rows without a saved Shape and for Python calls without an explicit mode. |

For an existing set, select **LOD1 → Regular Sections** and rebuild it, then select **LOD2 → Simplify Details**
and rebuild that level. Review each target's hand edits before replacement. The second pass needs the regular
geometry from the first; it cannot reliably reconstruct a tube from an already irregular collapsed mesh.

The pass follows complete quad strips, including rings around a closed path, open tube ends, planar caps and
the poles of a UV sphere. It can recover a fully triangulated grid when cap boundaries and diagonal pairs are
unambiguous. Object names and material names play no role. A 16-sided cylinder at successive 50% targets can
become an 8-sided prism and then a 4-sided prism (8 vertices, 6 quads, 12 triangles). It stops there rather
than collapsing the four corners further. Curved tubes keep multiple sections along the bend.

- Shape checks **Bounds Error (%)** on each recognized part, including under **General**. Complete rings,
  kept panels and minimum shapes can put the result above or below target. The remaining triangle budget
  goes to the selected profile and optional **Straighten Bends** on other parts. **Outer Shell** takes
  precedence over Shape because its exposure tests need the whole object.
- Side corners are sampled within the original cells, separately on either side of a UV cut. A narrow
  same-material joint can disappear even when its tint differs: the wider panels keep their own UVs and
  colors. A **Protect Group** pin excludes the whole connected part from resampling. Ambiguous grids,
  unsupported cuts and other unmatched parts use the regular profile. Check thin contacts in the viewport.
- At a local target of 20 triangles or less, **Simplify Details** can fit a box to a closed, nearly spherical
  solid, including a low-resolution icosphere. This conversion is restricted to plain inputs without material
  slots, vertex groups, custom normals or marked cuts. A single UV map on a standalone sphere gets six padded
  face charts; a shared atlas or additional maps disable the conversion.
- The last result reports Shape savings, reduced parts, merged joints and sphere replacements. For example,
  a prop with a curved handle, two brackets, two hoops and 14 panel joints went from **2,396 → 1,196 → 584**
  triangles at relative 50% targets. The five round parts went to six sides, then four. The joints remained
  on LOD1 and disappeared on LOD2.

For Python creation pass `sections_by_source={obj: {1: "RINGS", 2: "COARSE"}}` to `generation.generate`.
For one rebuild, pass the same `simplify.Settings(sections="COARSE")` to preparation and confirmation.
`"OFF"` selects Classic.

### Far LOD · Straighten Bends

An optional four-level plan uses LOD0 as the full Source snapshot, LOD1 at **50–60%** to retain small
features, LOD2 at **50% of LOD1** for the main shapes, and LOD3 for the distant silhouette.
On the last level, try **Relative Budget → 50%**, **Far LOD · Straighten Bends** and **Bend Error → 3.5%**.
For an existing set, select the LOD3 row and enable Far explicitly. Review **Rebuild Selected LOD3…**
and confirm **Replace LOD3** only when ready to replace that mesh. Opening an older file does not opt it in.

The bend pass looks for long, narrow connected parts such as slats or rails, regardless of object or material
names. It tries to replace shallow curves with straight spans while keeping the ends and fixed vertices.
It skips unsuitable pieces, including parts open at just one end, and retries without pieces that fail checks.
It does not delete entire small parts. A fully protected input stays an exact copy.

- **Bend Error (%)** is relative to each part's own length in world space, including object scale.
  At 3.5%, a six-metre piece allows 21 cm of sampled deviation, a one-metre piece only 3.5 cm.
  The pass checks vertices, edge midpoints and triangle centres against the opposite surface in both directions.
  This is a sampled limit on the bend pass, not a continuous distance guarantee for the final mesh.
- The pass checks material boundaries, creases and face orientation. With transfer enabled it also checks
  tracked UV winding and scale. Small phase differences across a seam are allowed only on detected repeating
  UVs with a direct flat **Repeat/Mirror** image link and coordinates spanning more than one tile.
  Keep transfer on for textured assets. Protect critical joints, painted details or intentional curves explicitly.
- When straightening succeeds, it replaces the planar pre-pass. If the result is still above target, Collapse
  works from that checked shape with its ends pinned. **Bounds Error (%)** applies to this subsequent
  reduction, independently on each axis. Far enables component and bounds guards even with **General**.
  A rejected Collapse keeps the best checked result. A very low budget can therefore stop above target.
- The panel reports triangles removed by the bend pass alone. `_lodgen_reduction` also records
  `straightened_parts`, `bend_triangles_saved`, the final count and any limitation reason.

For example, one test rebuild of a 13,231-triangle pier structure removed 5,906 triangles by straightening
and 710 more by Collapse, leaving **6,615 triangles** and all 422 connected parts. One curved plank went
from 28 to 12 triangles. Check the result in Material Preview at the intended viewing distance.

### Far LOD · Outer Shell (experimental)

For an opaque prop viewed from the outside, select the distant level and enable **Far LOD · Outer Shell**.
It works independently or after **Straighten Bends**. Use **Target (%)** as usual: with **Relative Budget**
on, **43%** of a 1,628-triangle LOD2 requests 700 triangles. With a different input, use
`100 × desired triangles / input triangles`. Preview the level and confirm **Rebuild Selected LOD…**
to replace that one mesh, or enable the switch on a planned level before creating the set.
New plans and older files default to off. The Python creation API accepts `shells_by_source={obj: {3: True}}`;
for a single rebuild pass `simplify.Settings(outer_shell=True)` to both preparation and confirmation.

The pass estimates what matters when the object is about **64 pixels across**. It uses transformed geometry,
not part names, object axes, a particular vertex group or a fixed triangle count.

- Very short interior edges can snap to existing endpoints. The weld checks fixed positions, part bounds,
  face orientation and UV winding/scale. With transfer off, the optional bend pass also checks native UV
  winding before handing the result to Outer Shell. Cuts retain the remaining faces' corner data.
- Rays from 32 directions estimate exposure and projected area. A narrow surface covering a gap costs more
  to remove than one backed by another surface. Cuts remove whole connected patches, keeping a principal
  patch per part and material. A cut that splits a part or pinches its boundary is rolled back locally.
- Removing backs can **open a solid or remove thickness**. For this cut only, sampled exterior coverage
  replaces the solid PCA bounds test. The pass still checks part identities and fixed vertices. It tests
  26 independent views at twice the sampling resolution, counting misses, newly exposed backs and deep
  recesses. It rejects a 3×3 block of lost samples, more than 1/64 loss in any one view or more than 1/128
  overall. If only the overall limit fails, the pass restores patches that recover the most missed samples
  per triangle, then rechecks connectivity and all 26 views once. The panel reports sampled loss relative
  to the shell input, after any bend pass.
- If the shell misses the target, the regular guarded reduction also gets a chance from the same input.
  The smaller checked result wins. A skipped shell uses regular reduction. Examples include custom normals,
  unsupported or transparent shaders, inconsistent winding and inputs over 50,000 triangles at this step.
  Use unassigned slots or static, opaque, non-emissive Principled materials with a direct surface output.

**Example:** the regular bend/Collapse rebuild stopped at **1,180** triangles. Outer Shell reached **700**
from the same manually adjusted 1,628-triangle LOD2, keeping all 36 parts and 120 fixed positions.
The test used **Hard Surface**, an existing contact protection group, **Transfer UV / Corner Fields** off,
and both Far switches on LOD3 with **Bend Error 3.5%**. Generating all levels from static full meshes
with the same contact protection and relative targets **58% → 50% → 43%** gave
**5,616 → 3,256 → 1,628 → 717–743** across 12 variants.

Topology, authored Sharp marks and automatic paint locks can change the result. Keep critical contacts
protected during earlier levels: an exterior cut cannot recover a detail already lost on LOD2. Inspect
the intended viewing angles: sampling can miss narrow openings, and it does not test textures, shadows
or views from inside the model. Leave this option off for meshes that must remain watertight or be seen
from inside.

### Profiles and protected vertices

Select an entry and set its recipe before creation or a confirmed rebuild:

| Profile | Reduction | Guards |
|---|---|---|
| **General** | Native Collapse | Optional fixed vertices |
| **Hard Surface** | Planar pre-pass, then Collapse | Rendered components, oriented bounds, optional fixed vertices |
| **Thin Parts** | Collapse without planar dissolving | Rendered components, oriented bounds, optional fixed vertices |

Different mesh objects in the same batch can have different recipes. The add-on does not split a combined
mesh into guessed wood/metal categories or remove small components by name/size.
**Planar Angle** controls the Hard Surface pre-pass. Its delimiters are Normal, Material, Seam, Sharp and UV;
these delimiters apply to the planar pass, not to the subsequent Collapse stage.
Planar can get below the requested triangle budget without padding the mesh back up.

All profiles carry **Mark Sharp** boundaries from the actual input level, even with **Transfer UV / Corner Fields**
off. The add-on tracks which faces belong on each side of a crease and restores Sharp on the edges between
surviving regions after simplification. A rounded rim can use fewer edges and still separate the cap from
the sides. Marks that do not divide the surface into separate regions get their endpoints pinned instead,
which can limit reduction. Flat faces and UV seams alone do not add Sharp marks. No global smoothing angle
is applied. Editing a previous LOD's marks affects the next confirmed rebuild, not existing snapshots.

For **Protect Group**, choose an existing vertex group: weight **1 means fixed**, weight **0 means free**.
Fractional weights and empty/missing groups are refused, not treated as locks.
Evaluated weights must remain binary too: a modifier that interpolates the mask can cause refusal.
When enabling protection on an older unprotected chain, repaint a binary mask or rebuild from LOD1 in order;
the add-on does not threshold interpolated weights behind your back.
Blender's Collapse influence is inverted so fully weighted vertices cannot participate in edge collapses;
the result is also checked for those vertex identities, exact positions and rendered membership.
If planar dissolving breaks the guards, that pre-pass is skipped.
For a rebuild the group must exist on the previous LOD; input/target group definitions must still match.
The controls never create groups or paint weights on the source.

Hard Surface and Thin Parts track face-connected components through private point attributes.
Their bounds are measured in fixed object-local PCA axes from the input geometry. **Bounds Error (%)** limits the change
of each measured axis independently, including a thin axis; default **5%** with a small numerical tolerance.
Loose authoring edges do not join otherwise separate rendered parts.
This is a component/bounds guard, not a proof of surface distance, preserved holes, or unchanged silhouette.
The tolerance is relative to each operation's current input, not a global LOD0 bound; deviations can accumulate across levels.
Mark critical rims, corners and endpoints explicitly when needed.

The add-on makes at most four Collapse attempts. For isolated bounds failures it temporarily fixes the
affected components when that costs less than halving the savings across the mesh. It keeps a checked
fallback with their triangle cost reserved, then retries the tighter budget with those parts fixed.
The smaller mesh replaces that fallback only if it passes the same geometry and appearance checks.
If no attempt passes, the add-on keeps the checked bend result or a full copy of the input. Temporary locks never paint the user's
group. A fully fixed input is copied exactly; the dialog identifies it before replacement.

For example, **75% of a 17,345-triangle LOD1** requests 13,008 triangles for LOD2. A result of 13,007
meets that budget: an edge collapse can remove two triangles at once. If a bounds check limits reduction,
the report shows the tolerance and how many parts exceeded it in the rejected trial.
A **limited** warning means the requested ratio was not achieved. Actual triangle counts and recipe/reduction
reports are saved on each owned LOD Object (`_lodgen_recipe`, `_lodgen_reduction`).
Temporary identity attributes are removed before handoff; Source and LOD0 geometry remain unchanged.

### Texture phase and corner shader fields

**Transfer UV / Corner Fields** is enabled by default for new operations. Native Collapse carries UV/color
layers, but carrying a layer does not keep its pattern stationary: interpolation can move wood grain
or a painted band when vertices disappear. The transfer uses numeric CORNER fields reached from the
active material outputs (UV maps, color attributes and named float/vector corner attributes).
It also protects material/open boundaries and paint-value/gradient breaks within a flat surface when
color fields are used. These automatic locks are private; no groups are painted onto the source.

Each reduced face remembers its input face. For a moved corner the search starts there and walks
locally toward the new position through triangles connected by matching material and UV coordinates.
This keeps the two sides of a cut separate even on a single unrolled UV island and avoids jumping to
a nearby turn of a coil or fold of a sheet. Actual UV splits count even without **Mark Seam**.
Unchanged original corners retain their exact field values. Transfer does not pin the seam in space
or make a non-tiling texture seamless. Use **Protect Group** for edges that must stay fixed.

To update levels made with an older transfer, rebuild **LOD1**, then **LOD2** and so on in order.
Review any hand edits to each target first: a rebuild replaces that level's mesh.

Creation references the fixed LOD0 snapshot until a Shape, bend or shell pass takes effect. Resampled sections
and straightened sides can span old cells and shell cuts create new boundaries, so the checked result becomes the next reference.
A confirmed rebuild starts from the current previous level, including that level's hand edits.
Source/LOD0 are not rewrapped, clamped,
recolored or changed. Unused legacy UV maps/attributes are retained natively, not silently deleted.
The planar pre-pass is skipped when automatic painted-boundary locks are needed.

This reduces texture popping; it is **not a material bake or an exact visual-match guarantee**.
POINT/FACE shader attributes and per-object Random/Generated coordinates are not frozen by this transfer.
Detected unsupported inputs are reported in `_lodgen_reduction.appearance_unhandled`.
Review textured close-ups and switching at the intended distance; a solid/wireframe check is insufficient.
Disabling transfer changes only the next creation/confirmed rebuild, not existing meshes.
Protection can make a farther level identical to its input; a repeated triangle count is reported honestly,
not presented as further optimization.

Creation leaves source geometry, materials, transforms, selection and visibility unchanged.
Snapshots are grouped under `LODGen — <source name>` and initially hidden in every view layer.
They are disabled for rendering: the original keeps its previous render visibility.
Preview shows/selects a level only in the active view layer; it never changes render flags.
In Local View, the shown target is included in that viewport's isolation.
Triangle labels reflect the editable meshes; modifier-evaluated counts are shown at confirmation.
Use **Source** to return to the original before editing it.

### Materials and draw calls

Select **LOD1 or higher** in **N → Create → LODGen**. All rows start on **Original**, including in older files.
For a new set, choose materials before creation. The add-on builds the geometry chain first, then optimizes
each requested level independently. For an existing set, preview the desired object and click
**Apply Materials to LOD…**. Check the target name, estimated draw calls and texture settings before confirming.
This operates on a private copy of that level's **current mesh**, including hand edits. It does not decimate
or rebuild it from another level. Source and LOD0 have no material action.

| Materials | What it does |
|---|---|
| **Original** | Keep the existing bindings. A good starting point for LOD0 and LOD1. |
| **Merge Identical** | Compact unused slots and combine repeated references or equivalent supported static surfaces. Retains the original shaders and textures. |
| **Simplify** | Copy the Base Color branch into a simpler Principled material and merge equivalent results. Try this on LOD2. |
| **Tiled + Tint** | Also factor out shared, directly UV-mapped **Repeat** or **Mirror** images. Sample compatible color multipliers into a new floating-point corner vector. Keep the UVs, tile phase, interpolation and original image density. Other supported branches use Simplify. |
| **Bake Base Color** | Create a separate packed square Base Color image for each used slot. This simplifies shaders but usually keeps the draw count. |
| **Texture Atlas** | Bake all used slots into one packed image. Materials with different rendering flags, culling, metallic or roughness stay separate even if they share the atlas. |

**Est. draw calls** counts face-used material slots on this object per pass. The confirmation shows the
projected change. This is a section estimate, not GPU profiling. Exporter submesh splitting, batching,
instancing, shadows and additional passes can change actual submissions. On a test pier with 11 slots,
only four had faces. Merge Identical and Simplify estimated **4 → 3**. Tiled + Tint and Texture Atlas
both estimated **4 → 2**. In Material Preview, Tiled + Tint preserved much more wood grain than a 1024² atlas.
This is often a better fit for distant levels with repeating textures. Nonlinear tints are approximated
between corners, so check gradients on large faces.

**Texture Resolution** ranges from 128 to 2048 px. For Simplify and Tiled + Tint, **Resize Textures** is
off by default. Leave it off to reuse the original images with runtime mipmaps or texture streaming.
When enabled, **Max px** caps the longest side without enlarging smaller images. Filtering is in linear
light; resized copies preserve aspect ratio and are shared within the level. Extra images can increase total
memory if the game also keeps the originals resident.

For Bake and Atlas, **Size (px)** sets the square output size. The CPU sampler reads the current image
pixels, including packed data. It evaluates supported Base Color expressions without invoking a renderer,
adding lighting or changing render settings. Generated images are packed 8-bit sRGB with color clipped to
the displayable 0–1 range. Each polygon gets a separate projected rectangle, sized in world space with a
two-pixel margin. Insufficient space or a folded/degenerate projection stops the operation. Small islands
can lose detail or bleed at lower mip levels. The original UV layers remain intact. If all eight UV maps
are already used, the shader reads a new **CORNER vector** instead. This vector and the optional tint need
explicit handling in an export pipeline; they are not automatically game-engine UV or color channels.

**Supported shaders.** Simplify, Tiled + Tint, Bake and Atlas target a single static, opaque Principled BSDF
connected directly to Material Output. They use the Metallic and Roughness socket defaults and drop other
detail inputs, including normal and bump maps. Base Color can use constants, UV maps, static flat images
(Linear or Closest), mesh attributes, vertex colors, Separate XYZ, common color mixes and basic scalar/vector
math. Unsupported graphs, animated materials, transmission, emission, volume, displacement and object-linked
overrides are rejected. Baking/resizing requires opaque single-tile images in a supported color space
(byte sRGB, Linear Rec.709 or Non-Color). Merge Identical leaves unrecognized shaders distinct except for
repeated references to the same material.

**Restore Original Materials…** restores the original slots, including unused slots and per-face assignments,
and removes the generated mapping. Do this before changing variants, editing topology or rebuilding this
level's geometry. Position changes and edits to original UVs are retained. Edited generated shaders, images,
mapping data or face assignments can prevent restoration; use Undo or keep the edited version. The original
materials are references, not frozen backups of shader edits. A rebuild of the *next* level reads the
previous geometry with its original bindings on a temporary copy. It never inherits a lower-resolution bake.
Confirmation checks the target, material settings, shader parameters and in-memory image pixels. Failure
discards staged data; cleanup only removes unused owned results. No texture files are written to disk.

### Rebuild one derived level

1. Select the source entry in the list. The original source may remain hidden while previewing a LOD.
2. Select an existing **LOD1 or higher** in the level list; set its **Target (%)**, budget basis and source recipe.
3. Click **Rebuild Selected LOD…**. Review the named target, input, budget and triangle counts.
   Click **Replace LOD…** to discard edits on that one level. **Cancel** is the default.
   The status bar reports the old and new counts. An unchanged count can mean protection prevented reduction;
   the panel shows the last result and reason.

`LOD2` is rebuilt from the **current LOD1**, including its hand edits and supported viewport modifiers.
It is **not** rebuilt from Source, and does not trigger a cascade into LOD3 or later levels.
LOD0 is not refreshed automatically after editing Source.
The target Object, parent, transforms, collection links, material bindings, selection and visibility stay intact;
only its mesh is replaced, together with its recorded count, budget and reduction report.
The selected mesh's geometry, UVs, colors, weights and custom normals are replaced by the reduced input.

The confirmation token covers the recipe, budget/basis, actual input geometry and target data, and LOD0 when
used as the absolute baseline. Changing any of them while the dialog is open invalidates the request.
Changing the active row, source entry or its budget also refuses a pending list-driven confirmation.
Evaluation or installation errors restore the old target mesh and metadata.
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
- Sources must be local static meshes. **Create New LOD Sets** temporarily opens and restores the
  object eyes of listed sources in the active view layer so browsing a batch doesn't prevent creation.
  Hidden parent collections, viewport restrictions and exclusions still block creation. The Python
  `generation.generate()` API requires visible sources.
  Shape keys, animated data, constraints, rigs,
  Geometry Nodes, simulation modifiers, library overrides, physics bodies, instancing and bone/vertex parenting
  are rejected instead of silently baking unsupported behavior.
- Other supported modifiers are evaluated at the current frame. The snapshots are not live modifier stacks;
  animation through external modifier dependencies is not preserved or comprehensively diagnosed.
- Ratios are targets, not a visual-quality guarantee or an exact budget for every topology.
  General may lose unprotected small islands; guarded profiles may keep extra triangles instead.
- This version does not create colliders, save `.blend` files or export to a game engine.

---

## Building from source

This is a Python extension: no native compiler or separate Windows/macOS/Linux builds are needed.
Create a `dist/` directory if it does not exist, then use Blender's own extension builder:

```shell
blender --background --factory-startup --command extension validate .
blender --background --factory-startup --command extension build --source-dir . --output-dir dist
blender --background --factory-startup --command extension validate dist/lod_gen-0.9.1.zip
blender --background --factory-startup --disable-autoexec --python-exit-code 1 --python scripts/check_package.py -- dist/lod_gen-0.9.1.zip --register --tests
```

Replace `0.9.1` with the version in `blender_manifest.toml` when it changes.
NumPy is provided by the supported Blender distribution; the extension does not download dependencies.
The `[build].paths` list controls the package contents; add new runtime modules/assets there.
The installer excludes repository metadata, CI scripts and build output.
The check imports the built ZIP from a temporary directory and enables/disables twice through
Blender's native addon loader (including restricted registration and pending-timer cleanup).
With `--tests`, it also runs synthetic scenes from `tests/`, covering level counts, deletion, renumbering,
budgets, data preservation, triangulated and curved sections, sphere reduction, panel joints,
ownership, rollback, context guards, list selection, bend limits, shell coverage, Sharp boundaries, UV seams, material restoration,
tiling, packed image sampling, texture resizing, atlas compatibility and single-level rebuild behavior,
including native Undo/Redo snapshots.
It never opens or saves a user `.blend` or preferences.

### GitHub Actions and releases

- Pushes to `main`, pull requests and **Run workflow** validate/build the ZIP on the single supported Blender release.
- The ZIP built with Blender 5.3.1 is uploaded directly as an artifact, without an extra ZIP wrapper.
- A pushed tag **`v<manifest version>`** publishes the tested ZIP and `SHA256SUMS` to GitHub Releases
  only after the build/tests pass. A mismatched tag fails, and an existing release is not overwritten.
- No personal access token or repository secrets are required: publishing uses `GITHUB_TOKEN`
  with write permission only in the release job.
- GitHub Actions and Blender downloads are pinned to commit SHAs and SHA-256 checksums respectively.
  Downloads can fall back to release mirrors, but must always match the same pinned checksum.

For a new release, update the version in `blender_manifest.toml` (and the legacy `bl_info` version
in `__init__.py` while it remains), then commit and push those changes before tagging. For example:

```shell
git tag v0.9.1
git push origin v0.9.1
```

If GitHub has disabled workflows in the fork, enable them in its **Actions** tab first.
These checks cover packaging, registration and synthetic generation/rebuild behavior, not real-asset visual quality,
the interactive confirmation dialog or export compatibility.
For pure Subsurf input stacks, evaluated UV coordinates can vary slightly between identical native
evaluations. Rebuild confirmation binds those UVs to the exact editable UV data and exact modifier
settings instead; evaluated geometry and other channels remain hashed. Mixed stacks keep the complete
evaluated-data hash.
When updating the supported Blender release, update the version/checksum in the workflow, manifest minimum
and legacy `bl_info` metadata together, and run the complete synthetic suite before claiming support.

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
