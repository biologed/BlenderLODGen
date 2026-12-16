"""Create-only static LOD generation and shared staging helpers."""

import math
import uuid
from array import array
from dataclasses import replace

import bpy
from . import simplify
from . import appearance
from . import budgets
from . import materials


SCHEMA_KEY = "_lodgen_schema"
SOURCE_KEY = "_lodgen_source"
SET_KEY = "_lodgen_set"
LEVEL_KEY = "_lodgen_level"
COUNT_KEY = "_lodgen_count"
TRIANGLES_KEY = "_lodgen_triangles"
MESH_SET_KEY = "_lodgen_mesh_set"
MESH_LEVEL_KEY = "_lodgen_mesh_level"
RECIPE_KEY = "_lodgen_recipe"
REDUCTION_KEY = "_lodgen_reduction"
BUDGET_KEY = "_lodgen_budget"
SCHEMA = "blenderlodgen.static.v1"
MAX_LEVELS = 8
UNSUPPORTED_MODIFIERS = {
    "ARMATURE", "NODES", "CLOTH", "SOFT_BODY", "FLUID",
    "PARTICLE_SYSTEM", "MESH_SEQUENCE_CACHE", "OCEAN",
}


class GenerationError(ValueError):
    """A rejected request; existing scene data must remain unchanged."""


def _collections(root):
    yield root
    for child in root.children:
        yield from _collections(child)


def source_sets(scene, source):
    return [
        collection for collection in _collections(scene.collection)
        if collection.get(SCHEMA_KEY) == SCHEMA
        and collection.get(SOURCE_KEY) == source
    ]


def triangle_count(mesh):
    mesh.calc_loop_triangles()
    return len(mesh.loop_triangles)


def level_object(root, level):
    matches = [
        obj for obj in root.all_objects
        if obj.get(SET_KEY) == root.get(SET_KEY)
        and isinstance(obj.get(LEVEL_KEY), int)
        and not isinstance(obj.get(LEVEL_KEY), bool)
        and obj.get(LEVEL_KEY) == level
    ]
    if len(matches) != 1:
        raise GenerationError(f"LOD{level} is missing or ambiguous; no data was changed")
    return matches[0]


def _animated(data):
    animation = data.animation_data
    return animation and (
        animation.action or len(animation.drivers) or len(animation.nla_tracks)
    )


def _validate_static_mesh(obj, *, require_faces=True):
    if obj is None or obj.type != "MESH":
        raise GenerationError("Every entry must reference an existing mesh object")
    if obj.library or obj.override_library:
        raise GenerationError(f"{obj.name}: linked/library override objects are not supported")
    if obj.data.shape_keys or _animated(obj) or _animated(obj.data):
        raise GenerationError(f"{obj.name}: shape keys and animated geometry are not supported")
    if obj.constraints or obj.parent_type != "OBJECT":
        raise GenerationError(f"{obj.name}: constraints and bone/vertex parenting are not supported")
    if obj.rigid_body or obj.instance_type != "NONE":
        raise GenerationError(f"{obj.name}: physics bodies and object instancing are not supported")
    unsupported = [modifier.type for modifier in obj.modifiers if modifier.type in UNSUPPORTED_MODIFIERS]
    if unsupported or obj.find_armature():
        raise GenerationError(f"{obj.name}: rigs, Geometry Nodes and simulation modifiers are not supported")
    if require_faces and not obj.data.polygons:
        raise GenerationError(f"{obj.name}: the mesh has no faces")


def _preflight(context, sources, ratio, count):
    if context.mode != "OBJECT":
        raise GenerationError("Switch to Object Mode first; Edit/Sculpt data will not be changed")
    if not math.isfinite(ratio) or not 0 < ratio <= 1:
        raise GenerationError("The ratio must be greater than zero and at most one")
    if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= MAX_LEVELS:
        raise GenerationError(f"Level count must be between 1 and {MAX_LEVELS}, including LOD0")
    if not sources:
        raise GenerationError("Add at least one source mesh")
    unique = []
    for source in sources:
        _validate_static_mesh(source)
        if source in unique:
            continue
        if source.get(SET_KEY) or materials.KEY in source.data:
            raise GenerationError(f"{source.name}: a generated LOD cannot be used as a source")
        if source_sets(context.scene, source):
            raise GenerationError(
                f"{source.name}: a LOD set already exists; existing levels are never overwritten"
            )
        if source.name not in context.view_layer.objects or not source.visible_get(view_layer=context.view_layer):
            raise GenerationError(f"{source.name}: make the source visible in the active view layer")
        unique.append(source)
    return unique


class _Staging:
    """Track only newly allocated IDs, including evaluated and temporary meshes."""

    def __init__(self):
        self.objects = []
        self.meshes = []
        self.collections = []
        self.materials = []
        self.images = []
        self.committed = False

    def __enter__(self):
        return self

    def __exit__(self, exception_type, exception, traceback):
        if not self.committed:
            for obj in reversed(self.objects):
                bpy.data.objects.remove(obj, do_unlink=True)
            for collection in reversed(self.collections):
                bpy.data.collections.remove(collection)
            for mesh in reversed(self.meshes):
                if mesh.users == 0:
                    bpy.data.meshes.remove(mesh)
            for mat in reversed(self.materials):
                if mat.users == 0:
                    bpy.data.materials.remove(mat)
            for image in reversed(self.images):
                if image.users == 0:
                    bpy.data.images.remove(image)

    def collection(self, name, parent):
        collection = bpy.data.collections.new(name)
        self.collections.append(collection)
        parent.children.link(collection)
        return collection

    def copy_object(self, source, mesh, collection, name, *, keep_modifiers=False):
        obj = source.copy()
        self.objects.append(obj)
        obj.name = name
        obj.data = mesh
        obj.use_fake_user = False
        if not keep_modifiers:
            for modifier_name in list(obj.modifiers.keys()):
                obj.modifiers.remove(obj.modifiers[modifier_name])
        obj.animation_data_clear()
        obj.hide_render = True
        collection.objects.link(obj)
        return obj

    def discard_temporary(self, obj, mesh):
        self.objects.remove(obj)
        bpy.data.objects.remove(obj, do_unlink=True)
        if mesh.users != 0:
            raise RuntimeError("Temporary mesh unexpectedly has users")
        self.meshes.remove(mesh)
        bpy.data.meshes.remove(mesh)

    def discard_collection(self, collection):
        if collection.objects or collection.children:
            raise RuntimeError("Temporary collection is not empty")
        self.collections.remove(collection)
        bpy.data.collections.remove(collection)

    def discard_mesh(self, mesh):
        if mesh.users:
            raise RuntimeError("Cannot discard a temporary mesh that still has users")
        self.meshes.remove(mesh)
        bpy.data.meshes.remove(mesh)

    def discard_object(self, obj):
        self.objects.remove(obj)
        bpy.data.objects.remove(obj, do_unlink=True)


def _evaluated_mesh(context, obj, staging):
    context.view_layer.update()
    depsgraph = context.evaluated_depsgraph_get()
    mesh = bpy.data.meshes.new_from_object(
        obj.evaluated_get(depsgraph),
        preserve_all_data_layers=True,
        depsgraph=depsgraph,
    )
    staging.meshes.append(mesh)
    mesh.use_fake_user = False
    positions = array("f", [0.0]) * (3 * len(mesh.vertices))
    mesh.vertices.foreach_get("co", positions)
    if not all(math.isfinite(value) for value in positions):
        raise GenerationError(f"{obj.name}: evaluated geometry contains non-finite coordinates")
    return mesh


def _same_transform(first, second):
    return all(
        math.isfinite(a) and math.isfinite(b)
        and math.isclose(a, b, rel_tol=1e-6, abs_tol=1e-6)
        for row_a, row_b in zip(first, second)
        for a, b in zip(row_a, row_b)
    )


def _validate_settings(settings, obj):
    try:
        return simplify.validate(settings, obj)
    except simplify.ReductionError as error:
        raise GenerationError(str(error)) from error


def _reduce_mesh(
    context, template, input_mesh, collection, staging, ratio, settings, surface=None,
    *, requested_triangles=None,
):
    try:
        return simplify.reduce(
            context, template, input_mesh, collection, staging, ratio, settings, _evaluated_mesh, surface,
            requested_triangles=requested_triangles,
        )
    except simplify.ReductionError as error:
        raise GenerationError(str(error)) from error


def generate(
    context, sources, ratio=0.5, count=3, *, settings_by_source=None, budgets_by_source=None,
    far_errors_by_source=None, materials_by_source=None, shells_by_source=None, sections_by_source=None,
):
    """All-or-nothing creation; sources, context and previous results stay intact."""
    sources = _preflight(context, list(sources), ratio, count)
    recipes = {
        source: _validate_settings(
            (settings_by_source or {}).get(source, simplify.Settings()), source
        ) for source in sources
    }
    schedules = {}
    overrides = {}
    looks = {}
    for source in sources:
        variants = (materials_by_source or {}).get(source, {})
        if not isinstance(variants, dict) or any(type(n) is not int or not 1 <= n < count for n in variants):
            raise GenerationError("Material settings must refer to a derived level in this set")
        for level, look in variants.items():
            if not isinstance(look, materials.Settings):
                raise GenerationError("Invalid material settings")
            try:
                if look.validate().mode != "KEEP":
                    materials.inspect(source, look)
                    looks[source, level] = look
            except materials.MaterialError as error:
                raise GenerationError(f"{source.name}: {error}") from error
        errors = (far_errors_by_source or {}).get(source, {})
        if not isinstance(errors, dict) or any(type(level) is not int or not 1 <= level < count for level in errors):
            raise GenerationError("Far LOD settings must refer to a derived level in this set")
        shells = (shells_by_source or {}).get(source, {})
        if not isinstance(shells, dict) or any(type(level) is not int or not 1 <= level < count for level in shells):
            raise GenerationError("Outer Shell settings must refer to a derived level in this set")
        sections = (sections_by_source or {}).get(source, {})
        if not isinstance(sections, dict) or any(type(level) is not int or not 1 <= level < count for level in sections):
            raise GenerationError("Section settings must refer to a derived level in this set")
        for level in errors.keys() | shells.keys() | sections.keys():
            base = recipes[source]
            overrides[source, level] = _validate_settings(replace(
                base, far_error=errors.get(level, base.far_error), outer_shell=shells.get(level, base.outer_shell),
                sections=sections.get(level, base.sections),
            ), source)
        try:
            schedule = tuple(
                (budgets_by_source or {}).get(source, [budgets.Budget(ratio)] * (count - 1))
            )
        except TypeError as error:
            raise GenerationError("Provide a sequence of derived-level budgets") from error
        if len(schedule) != count - 1:
            raise GenerationError(f"{source.name}: provide one budget for each derived level")
        try:
            for budget in schedule:
                if not isinstance(budget, budgets.Budget):
                    raise ValueError("Every level budget must be a Budget")
                budget.validate()
        except ValueError as error:
            raise GenerationError(str(error)) from error
        schedules[source] = schedule
    context.view_layer.update()
    results = []
    with _Staging() as staging:
        for source in sources:
            root = staging.collection(f"LODGen — {source.name}", context.scene.collection)
            set_id = uuid.uuid4().hex
            root[SCHEMA_KEY] = SCHEMA
            root[SOURCE_KEY] = source
            root[SET_KEY] = set_id
            root[COUNT_KEY] = count
            objects = []
            counts = []
            previous_mesh = None
            surface = None
            for level in range(count):
                settings = overrides.get((source, level), recipes[source])
                report = None
                if level == 0:
                    settings = replace(settings, far_error=0, outer_shell=False, sections="OFF")
                    mesh = _evaluated_mesh(context, source, staging)
                else:
                    budget = schedules[source][level - 1]
                    input_count = counts[-1]
                    requested = budget.requested(input_count, counts[0])
                    if surface is None and settings.surface_transfer:
                        try:
                            surface = appearance.Reference(previous_mesh, source)
                        except appearance.TransferError as error:
                            raise GenerationError(str(error)) from error
                    mesh, report = _reduce_mesh(
                        context, source, previous_mesh, root, staging,
                        min(1.0, requested / input_count), settings, surface,
                        requested_triangles=requested,
                    )
                triangles = triangle_count(mesh)
                if triangles == 0:
                    raise GenerationError(f"{source.name}: LOD{level} became empty; use a larger ratio")
                if counts and triangles > counts[-1]:
                    raise GenerationError(f"{source.name}: LOD{level} unexpectedly increased triangle count")
                collection = staging.collection(f"{source.name} — LOD{level}", root)
                obj = staging.copy_object(source, mesh, collection, f"{source.name}_LOD{level}")
                obj[SET_KEY] = set_id
                obj[LEVEL_KEY] = level
                obj[RECIPE_KEY] = settings.encoded()
                if report:
                    obj[REDUCTION_KEY] = report.encoded()
                    obj[BUDGET_KEY] = budget.encoded()
                mesh[MESH_SET_KEY] = set_id
                mesh[MESH_LEVEL_KEY] = level
                context.view_layer.update()
                if not _same_transform(obj.matrix_world, source.matrix_world):
                    raise GenerationError(f"{source.name}: could not preserve the source world transform")
                # Source remains the visible/rendered baseline. Preview is a
                # separate explicit action, local to the active view layer.
                for view_layer in context.scene.view_layers:
                    obj.hide_set(True, view_layer=view_layer)
                objects.append(obj)
                counts.append(triangles)
                previous_mesh = mesh
                if surface and (level == count - 1 or report.straightened_parts or report.shell_triangles_saved
                                or report.sections_applied):
                    # New sections, chords and shell cuts can change charts and borders.
                    # Sample the checked result when deriving the next level.
                    for snapshot in objects[1:]:
                        surface.strip(snapshot.data)
                    surface = None
            # Finish the geometry chain first. A lower-resolution texture or
            # merged slot assignment must never propagate into another level.
            for level, obj in enumerate(objects[1:], 1):
                look = looks.get((source, level))
                if look:
                    try:
                        obj.active_material_index = materials.apply(
                            obj.data, obj.matrix_world, look, staging, active=obj.active_material_index,
                        )
                    except materials.MaterialError as error:
                        raise GenerationError(f"{obj.name}: {error}") from error
            root[TRIANGLES_KEY] = counts
            results.append((source, root, objects))
        staging.committed = True
    return results


def _preview_eyes(layer, collections, owned, levels):
    """Find a usable path without touching any eyes until the whole path is safe."""
    collection = layer.collection
    if layer.exclude or collection.hide_viewport or collection.hide_select:
        return None
    eyes = ()
    if layer.hide_viewport:
        # A local Outliner eye on the set/level is part of preview. Never
        # reveal unrelated objects, user parent collections or global locks.
        if (
            collection not in owned or collection.users - int(collection.use_fake_user) != 1
            or any(obj not in levels for obj in collection.all_objects)
        ):
            return None
        eyes = (layer,)
    if collection in collections:
        return eyes
    paths = (_preview_eyes(child, collections, owned, levels) for child in layer.children)
    best = min((path for path in paths if path is not None), key=len, default=None)
    return eyes + best if best is not None else None


def _preview_levels(root):
    set_id = root.get(SET_KEY)
    return [
        obj for obj in root.all_objects
        if set_id and obj.type == "MESH" and obj.get(SET_KEY) == set_id and type(obj.get(LEVEL_KEY)) is int
    ]


def _other_previews(scene, source, sources):
    """Only listed meshes and their own snapshots, even in shared collections."""
    peers = {obj for obj in sources if obj and obj != source and obj.type == "MESH" and not obj.get(SET_KEY)}
    if not peers:
        return
    yield from peers
    # Walk the collection tree once, not once per list entry.
    for root in _collections(scene.collection):
        if root.get(SCHEMA_KEY) == SCHEMA and root.get(SOURCE_KEY) in peers:
            yield from _preview_levels(root)


def preview_target(context, source, level):
    """Resolve and validate a preview without changing visibility or selection."""
    if context.mode != "OBJECT":
        raise GenerationError("Switch to Object Mode before previewing a level")
    if source is None or source.type != "MESH" or source.name not in context.view_layer.objects:
        raise GenerationError("The source is not available in the active view layer")
    roots = source_sets(context.scene, source)
    if len(roots) > 1 or (not roots and (level != -1 or source.get(SET_KEY))):
        raise GenerationError("Expected one LOD set for this source")
    root = roots[0] if roots else None
    objects = _preview_levels(root) if root else []
    if level == -1:
        target = source
    else:
        matches = [obj for obj in objects if obj.get(LEVEL_KEY) == level]
        if len(matches) != 1:
            raise GenerationError("The requested level is missing or ambiguous; no visibility was changed")
        target = matches[0]
    owned = {root, *root.children} if level >= 0 else set()
    eyes = _preview_eyes(context.view_layer.layer_collection, set(target.users_collection), owned, set(objects))
    if target.name not in context.view_layer.objects or target.hide_viewport or target.hide_select or eyes is None:
        raise GenerationError("Enable the target object/collection in the active view layer first")
    return target, objects, eyes


def preview(context, source, level, *, sources=()):
    """Preview one mesh in this view layer, optionally isolating it within a source list."""
    target, objects, eyes = preview_target(context, source, level)
    for layer in eyes:
        layer.hide_viewport = False
    if eyes:
        context.view_layer.update()
    # Match Blender's own object-add behavior in an isolated 3D viewport.
    viewport = context.space_data
    if viewport and viewport.type == "VIEW_3D" and viewport.local_view:
        target.local_view_set(viewport, True)
    for obj in context.selected_objects:
        obj.select_set(False, view_layer=context.view_layer)
    for obj in _other_previews(context.scene, source, sources):
        if obj != target and obj.visible_get(view_layer=context.view_layer):
            obj.hide_set(True, view_layer=context.view_layer)
    for obj in objects:
        if obj.name in context.view_layer.objects:
            obj.hide_set(obj != target, view_layer=context.view_layer)
    source.hide_set(source != target, view_layer=context.view_layer)
    target.select_set(True, view_layer=context.view_layer)
    context.view_layer.objects.active = target
    return target
