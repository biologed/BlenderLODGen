"""Single-level operations bound to a freshly confirmed scene snapshot."""

from dataclasses import dataclass
import hashlib
import json
import math

import bpy
import numpy as np

from . import generation as g
from . import simplify
from . import appearance
from . import budgets
from . import materials
from . import shell


@dataclass(frozen=True)
class RebuildPlan:
    token: str
    source_name: str
    target_name: str
    level: int
    ratio: float
    current_triangles: int
    input_triangles: int
    recipe: str
    from_lod0: bool
    basis_triangles: int
    requested_triangles: int
    effective_ratio: float
    all_fixed: int


@dataclass(frozen=True)
class RebuildResult:
    target_name: str
    triangles: int
    retained_previous_mesh: bool
    cleanup_warning: str = ""
    limited: bool = False
    requested_triangles: int = 0
    reason: str = ""
    appearance_warning: str = ""


@dataclass(frozen=True)
class MaterialPlan:
    token: str
    target_name: str
    before: int
    after: int
    vector: bool


@dataclass(frozen=True)
class DeletePlan:
    token: str
    target_name: str
    triangles: int
    level: int
    count: int


def _plain(value):
    if isinstance(value, bpy.types.ID):
        return ["ID", value.as_pointer(), value.name_full]
    if isinstance(value, bytes):
        return ["bytes", value.hex()]
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if hasattr(value, "keys"):
        return {key: _plain(value[key]) for key in sorted(value.keys())}
    return [_plain(item) for item in value]


def _json(value):
    try:
        return json.dumps(_plain(value), sort_keys=True, ensure_ascii=True, allow_nan=False).encode()
    except (TypeError, ValueError) as error:
        raise g.GenerationError(f"Cannot safely fingerprint scene data: {error}") from error


def _mesh_digest(mesh, *, skip_uv_coordinates=False):
    """Include topology, every attribute, normals, deform weights and materials."""
    digest = hashlib.blake2b(digest_size=32)

    def add(value):
        payload = _json(value)
        digest.update(len(payload).to_bytes(8, "little"))
        digest.update(payload)

    def numeric(collection, field, dtype, width):
        values = np.empty(len(collection) * width, dtype=dtype)
        collection.foreach_get(field, values)
        if dtype == np.float32 and not np.isfinite(values).all():
            raise g.GenerationError(f"Mesh field {field!r} contains non-finite values")
        digest.update(len(values).to_bytes(8, "little"))
        digest.update(values)

    add([len(mesh.vertices), len(mesh.edges), len(mesh.loops), len(mesh.polygons)])
    numeric(mesh.vertices, "co", np.float32, 3)
    numeric(mesh.edges, "vertices", np.int32, 2)
    numeric(mesh.loops, "vertex_index", np.int32, 1)
    for field in ("loop_start", "loop_total", "material_index"):
        numeric(mesh.polygons, field, np.int32, 1)
    numeric(mesh.polygons, "use_smooth", np.bool_, 1)
    # Keep every component in the token, but avoid millions of Python floats
    # and JSON booleans on meshes with numerous CORNER layers.
    dtypes = {"FLOAT": np.float32, "INT": np.int32, "BOOLEAN": np.bool_}
    uv_names = {layer.name for layer in mesh.uv_layers} if skip_uv_coordinates else set()
    for attribute in sorted(mesh.attributes, key=lambda item: item.name):
        add([attribute.name, attribute.domain, attribute.data_type, len(attribute.data)])
        if attribute.name in uv_names:
            continue
        if not attribute.data:
            continue
        properties = attribute.data[0].bl_rna.properties
        field = next((name for name in ("value", "vector", "color", "matrix") if name in properties), None)
        if field is None:
            raise g.GenerationError(f"Cannot safely fingerprint attribute {attribute.name!r}")
        prop = properties[field]
        if prop.type in dtypes:
            numeric(attribute.data, field, dtypes[prop.type], prop.array_length or 1)
        else:
            add([getattr(item, field) for item in attribute.data])
    add(mesh.has_custom_normals)
    numeric(mesh.corner_normals, "vector", np.float32, 3)
    add([[tuple((group.group, group.weight)) for group in vertex.groups] for vertex in mesh.vertices])
    add([material for material in mesh.materials])
    add(mesh.uv_layers.active_index)
    add([uv.name for uv in mesh.uv_layers if uv.active_render])
    color_selection = {
        name: getattr(mesh.color_attributes, name)
        for name in (
            "active_color_index", "render_color_index", "active_color_name", "default_color_name"
        )
        if hasattr(mesh.color_attributes, name)
    }
    add(color_selection)
    return digest.hexdigest()


def _bindings(obj):
    return (
        [(slot.link, slot.material.as_pointer() if slot.material else None) for slot in obj.material_slots],
        [(group.name, group.lock_weight) for group in obj.vertex_groups],
    )


def _modifier_state(modifier):
    values = {}
    for prop in modifier.bl_rna.properties:
        if not prop.is_readonly and prop.type in {"BOOLEAN", "INT", "FLOAT", "STRING", "ENUM"}:
            values[prop.identifier] = getattr(modifier, prop.identifier)
    return {"type": modifier.type, "values": values}


def _object_state(obj):
    return {
        "id": obj.as_pointer(),
        "name": obj.name_full,
        "mesh_id": obj.data.as_pointer(),
        "mesh": _mesh_digest(obj.data),
        "mesh_properties": {key: obj.data[key] for key in obj.data.keys()},
        "properties": {key: obj[key] for key in obj.keys()},
        "matrix": obj.matrix_world,
        "parent": obj.parent,
        "parent_inverse": obj.matrix_parent_inverse,
        "bindings": _bindings(obj),
        "collections": sorted(collection.as_pointer() for collection in obj.users_collection),
        "modifiers": [_modifier_state(modifier) for modifier in obj.modifiers],
    }


def _owned_target(context, source, level, *, require_faces=False):
    if context.mode != "OBJECT":
        raise g.GenerationError("Switch to Object Mode before changing a level")
    if isinstance(level, bool) or not isinstance(level, int) or level < 1:
        raise g.GenerationError("Only derived levels LOD1 and above can be changed; Source/LOD0 are protected")
    if source is None:
        raise g.GenerationError("Select an existing source entry")
    roots = g.source_sets(context.scene, source)
    if len(roots) != 1:
        raise g.GenerationError("Expected exactly one owned LOD set for this source")
    root = roots[0]
    set_id = root.get(g.SET_KEY)
    count = root.get(g.COUNT_KEY)
    counts = root.get(g.TRIANGLES_KEY)
    if (
        not isinstance(set_id, str) or not set_id
        or isinstance(count, bool) or not isinstance(count, int)
        or not 1 <= count <= g.MAX_LEVELS or level >= count
        or not hasattr(counts, "__len__") or len(counts) != count
        or any(isinstance(value, bool) or not isinstance(value, int) or value < 0 for value in counts)
    ):
        raise g.GenerationError("The LOD set metadata is incomplete or the requested level does not exist")
    collections = list(g._collections(root))
    for collection in collections:
        if (
            collection.library or collection.override_library
            or collection.users - int(collection.use_fake_user) != 1
        ):
            raise g.GenerationError("Shared, instanced or linked LOD collections cannot be changed")
    containing_scenes = [
        scene for scene in bpy.data.scenes if root in set(g._collections(scene.collection))
    ]
    if containing_scenes != [context.scene]:
        raise g.GenerationError("The LOD set must belong only to the active scene")

    target = g.level_object(root, level)
    if target == source:
        raise g.GenerationError("The Source cannot be used as a derived target")
    g._validate_static_mesh(target, require_faces=require_faces)
    if target.data.library or target.data.override_library:
        raise g.GenerationError("Linked/override meshes cannot be changed")
    if target.modifiers:
        raise g.GenerationError("Apply or remove modifiers on the target level first")
    if (
        len(target.users_collection) != 1
        or target.users_collection[0] not in collections
        or target.users - int(target.use_fake_user) != 1
    ):
        raise g.GenerationError("The target object is shared or referenced outside its owned level")
    if target.name not in context.view_layer.objects:
        raise g.GenerationError("Enable the target level in the active view layer")
    context.view_layer.update()
    return root, target


def _preflight(context, source, level, ratio):
    if not math.isfinite(ratio) or ratio <= 0:
        raise g.GenerationError("The budget ratio must be finite and greater than zero")
    root, target = _owned_target(context, source, level)
    if materials.KEY in target.data:
        raise g.GenerationError("Restore Original Materials on the target before rebuilding its geometry")
    previous = g.level_object(root, level - 1)
    g._validate_static_mesh(previous)
    if previous.data.library or previous.data.override_library:
        raise g.GenerationError("Linked/override meshes cannot participate in a rebuild")
    if previous.name not in context.view_layer.objects:
        raise g.GenerationError("Enable both levels in the active view layer; viewport-hidden levels are supported")
    if not g._same_transform(previous.matrix_world, target.matrix_world):
        raise g.GenerationError("Align the previous and target world transforms before rebuilding")
    bindings = _bindings(previous)
    if materials.KEY in previous.data:
        if previous.modifiers or any(slot.link != "DATA" for slot in previous.material_slots):
            raise g.GenerationError("Restore the previous level's original materials before using modifiers or overrides")
        try:
            original = materials.original_slots(previous.data)
        except materials.MaterialError as error:
            raise g.GenerationError(str(error)) from error
        bindings = ([("DATA", m.as_pointer() if m else None) for m in original], bindings[1])
    if bindings != _bindings(target):
        raise g.GenerationError("Material bindings and vertex-group definitions must match the previous level")
    return root, previous, target


def _snapshot(context, previous, staging, *, with_template=False):
    """Evaluate a private visible copy; never unhide or edit the input level."""
    collection = staging.collection("__LODGen_rebuild__", context.scene.collection)
    mesh = previous.data.copy()
    staging.meshes.append(mesh)
    mesh.use_fake_user = False
    if materials.KEY in mesh:
        try:
            materials.restore(mesh)
        except materials.MaterialError as error:
            raise g.GenerationError(str(error)) from error
    temporary = staging.copy_object(
        previous, mesh, collection, "__LODGen_input__", keep_modifiers=True
    )
    temporary.hide_viewport = False
    snapshot = g._evaluated_mesh(context, temporary, staging)
    if with_template:
        return collection, snapshot, temporary
    staging.discard_temporary(temporary, mesh)
    return collection, snapshot


def _state(context, source, root, previous, target, baseline=None):
    return {
        "scene": context.scene.as_pointer(),
        "layer": context.view_layer.as_pointer(),
        "frame": [context.scene.frame_current, context.scene.frame_subframe],
        "source": [source.as_pointer(), source.name_full],
        "root": [root.as_pointer(), {key: root[key] for key in root.keys()}],
        "previous": _object_state(previous),
        "target": _object_state(target),
        "baseline": _object_state(baseline) if baseline is not None and baseline != previous else None,
    }


def prepare(context, source, level, ratio=0.5, *, settings=None, from_lod0=False):
    """Return labels and a content token, without keeping any new datablocks."""
    root, previous, target = _preflight(context, source, level, ratio)
    try:
        budget = budgets.Budget(ratio, from_lod0).validate()
    except ValueError as error:
        raise g.GenerationError(str(error)) from error
    baseline = g.level_object(root, 0) if from_lod0 else None
    if baseline is not None:
        g._validate_static_mesh(baseline)
        if baseline.data.library or baseline.data.override_library:
            raise g.GenerationError("Linked/override LOD0 cannot provide the triangle budget")
    settings = g._validate_settings(settings or simplify.Settings(), previous)
    ratio = float(ratio)
    before = _json(_state(context, source, root, previous, target, baseline))
    with g._Staging() as staging:
        _, mesh, template = _snapshot(context, previous, staging, with_template=True)
        input_triangles = g.triangle_count(mesh)
        if input_triangles == 0:
            raise g.GenerationError("The evaluated previous level is empty")
        basis_triangles = input_triangles
        if baseline is not None and baseline != previous:
            _, baseline_mesh = _snapshot(context, baseline, staging)
            basis_triangles = g.triangle_count(baseline_mesh)
            if basis_triangles == 0:
                raise g.GenerationError("The evaluated LOD0 budget baseline is empty")
        if len(mesh.materials) != len(target.material_slots):
            raise g.GenerationError("Evaluated material layout differs from the target bindings")
        # Native Subsurf face-varying UV evaluation can differ by a few ULPs
        # between identical evaluations. Only for a pure Subsurf stack, bind UVs
        # to exact editable input + exact modifier settings instead. All base UV
        # values are already in `before`; geometry and other evaluated fields
        # remain exact. Mixed stacks keep the stricter complete evaluated hash.
        subsurf_only = bool(previous.modifiers) and all(
            modifier.type == "SUBSURF" for modifier in previous.modifiers
        )
        input_digest = _mesh_digest(mesh, skip_uv_coordinates=subsurf_only)
        appearance_schema = [
            [channel.name, channel.field, channel.width, channel.uv, channel.color]
            for channel in appearance.channels_for(mesh, template)
        ] if settings.surface_transfer else []
        if settings.far_error and settings.surface_transfer:
            appearance_schema.append(sorted(appearance.tile_periods(template).items()))
        if settings.outer_shell:
            appearance_schema.append(("opaque", shell.opaque(mesh, template)))
        # Validate group weights on evaluated data as well as the editable input.
        try:
            guard = simplify._Guard(mesh, template, settings)
            all_fixed = guard.user_anchor_count if guard.user_anchor_count == len(mesh.vertices) else 0
        except simplify.ReductionError as error:
            raise g.GenerationError(str(error)) from error
    _preflight(context, source, level, ratio)
    if before != _json(_state(context, source, root, previous, target, baseline)):
        raise g.GenerationError("Scene data changed while preparing the rebuild; try again")
    token = hashlib.sha256(
        before + _json([
            level, budget.encoded(), basis_triangles, input_triangles, input_digest,
            settings.encoded(), appearance_schema,
        ])
    ).hexdigest()
    return RebuildPlan(
        token, source.name, target.name, level, ratio,
        g.triangle_count(target.data), input_triangles, settings.encoded(),
        from_lod0, basis_triangles, budget.requested(input_triangles, basis_triangles),
        min(1.0, budget.requested(input_triangles, basis_triangles) / input_triangles),
        all_fixed,
    )


def _build_candidate(context, previous, ratio, staging, settings, requested_triangles=None):
    collection, mesh, template = _snapshot(context, previous, staging, with_template=True)
    candidate, report = g._reduce_mesh(
        context, template, mesh, collection, staging, ratio, settings,
        requested_triangles=requested_triangles,
    )
    staging.discard_temporary(template, template.data)
    staging.discard_mesh(mesh)
    staging.discard_collection(collection)
    return candidate, report


def _install_mesh(target, mesh):
    target.data = mesh


def _record_rebuild(root, target, level, ratio, triangles, settings, report, budget):
    counts = list(root[g.TRIANGLES_KEY])
    counts[level] = triangles
    root[g.TRIANGLES_KEY] = counts
    target["_lodgen_rebuild_ratio"] = ratio
    target[g.RECIPE_KEY] = settings.encoded()
    target[g.REDUCTION_KEY] = report.encoded()
    target[g.BUDGET_KEY] = budget.encoded()


def _owned_disposable(mesh, set_id, level):
    return (
        mesh.get(g.MESH_SET_KEY) == set_id
        and mesh.get(g.MESH_LEVEL_KEY) == level
        and mesh.users == 0 and not mesh.use_fake_user
        and mesh.library is None and mesh.override_library is None
        and mesh.asset_data is None
    )


def _remove_owned_mesh(mesh):
    bpy.data.meshes.remove(mesh)


def _cleanup_assets(assets):
    for ids, collection in zip(assets, (bpy.data.materials, bpy.data.images)):
        for block in ids:
            if (not block.users and not block.use_fake_user and not block.asset_data
                    and not block.library and not block.override_library):
                collection.remove(block)


def _delete_plan(context, source, level):
    root, target = _owned_target(context, source, level)
    if context.view_layer.objects.active != target or not target.select_get() or not target.visible_get():
        raise g.GenerationError(f"Show and select LOD{level} before deleting it")
    # Check the landing preview before removing the active object.
    _, objects, _ = g.preview_target(context, source, level - 1)
    count = root[g.COUNT_KEY]
    levels = [g.level_object(root, i) for i in range(count)]
    if len(objects) != count or source in levels or any(obj.type != "MESH" for obj in levels):
        raise g.GenerationError("The set contains unexpected level references")
    affected = []
    for i, obj in enumerate(levels[level:], level):
        if (obj.library or obj.override_library or obj.asset_data
                or obj.use_fake_user or obj.users != 1 or len(obj.users_collection) != 1):
            raise g.GenerationError(f"LOD{i} is shared, pinned or not locally editable")
        child = obj.users_collection[0]
        if (child.name not in root.children or child.children or len(child.objects) != 1
                or child.asset_data or child.use_fake_user or child.keys()):
            raise g.GenerationError(f"LOD{i} needs a dedicated level collection without other data")
        mesh = obj.data
        if (mesh.get(g.MESH_SET_KEY) != root[g.SET_KEY]
                or type(mesh.get(g.MESH_LEVEL_KEY)) is not int or mesh[g.MESH_LEVEL_KEY] != i
                or mesh.library or mesh.override_library):
            raise g.GenerationError(f"Cannot verify ownership of the LOD{i} mesh")
        if i > level and (mesh.users != 1 or mesh.use_fake_user or mesh.asset_data):
            raise g.GenerationError(f"Cannot renumber the shared or pinned LOD{i} mesh")
        affected.append((obj, mesh, child, mesh.users, mesh.use_fake_user))
    child = target.users_collection[0]
    # Weak references such as a child's parent need not increment ID.users.
    refs = bpy.data.user_map(subset=(target, child))
    if refs[target] - {child, context.scene} or refs[child] - {root, context.scene}:
        raise g.GenerationError("Another datablock references the selected object or collection")
    if materials.KEY in target.data:
        try:
            materials.inspect(target, materials.Settings())
        except materials.MaterialError as error:
            raise g.GenerationError(str(error)) from error
    token = hashlib.sha256(_json([
        "delete", context.scene, context.view_layer.as_pointer(), source, root, root[g.SET_KEY],
        level, list(root[g.TRIANGLES_KEY]), levels, affected, _object_state(target),
    ])).hexdigest()
    plan = DeletePlan(token, target.name, g.triangle_count(target.data), level, count)
    return plan, root, levels


def prepare_delete(context, source, level):
    """Confirm one specific snapshot, including its current hand edits."""
    return _delete_plan(context, source, level)[0]


def _number_levels(root, counts, later, start):
    root[g.COUNT_KEY] = len(counts)
    root[g.TRIANGLES_KEY] = counts
    for number, obj in enumerate(later, start):
        obj[g.LEVEL_KEY] = number
        obj.data[g.MESH_LEVEL_KEY] = number


def delete_level(context, source, level, *, confirmed=False, token=""):
    """Delete one owned level. Surviving objects keep their meshes and recipes."""
    if not confirmed or not token:
        raise g.GenerationError("Explicit confirmation is required to delete a level")
    plan, root, levels = _delete_plan(context, source, level)
    if plan.token != token:
        raise g.GenerationError("Delete confirmation is stale; reopen the dialog")
    target = levels[level]
    mesh, child = target.data, target.users_collection[0]
    assets = materials.owned_assets(mesh) if materials.KEY in mesh else ([], [])
    counts = list(root[g.TRIANGLES_KEY])
    later = levels[level + 1:]
    try:
        _number_levels(root, counts[:level] + counts[level + 1:], later, level)
        # Commit point. No other datablocks are removed before this succeeds.
        bpy.data.objects.remove(target, do_unlink=True)
    except Exception:
        _number_levels(root, counts, later, level + 1)
        raise

    warnings = []
    try:
        bpy.data.collections.remove(child)
        if _owned_disposable(mesh, root[g.SET_KEY], level):
            _remove_owned_mesh(mesh)
            _cleanup_assets(assets)
        # Names are presentation only. Never infer ownership from a name or
        # overwrite custom names. Vacate auto-names in ascending order.
        for i, obj in enumerate(later, level):
            collection = obj.users_collection[0]
            if obj.name == f"{source.name}_LOD{i + 1}":
                obj.name = f"{source.name}_LOD{i}"
            if collection.name == f"{source.name} — LOD{i + 1}":
                collection.name = f"{source.name} — LOD{i}"
    except Exception as error:
        warnings.append(f"Level cleanup: {error}")
    try:
        context.view_layer.update()
        g.preview(context, source, level - 1)
    except Exception as error:
        warnings.append(f"Preview LOD{level - 1}: {error}")
    return "; ".join(warnings)


def prepare_materials(context, source, level, settings):
    """Bind the material-only action to this level's current editable mesh, not its predecessor."""
    root, target = _owned_target(context, source, level, require_faces=True)
    if not isinstance(settings, materials.Settings):
        raise g.GenerationError("Invalid material settings")
    mesh = target.data
    try:
        after = materials.inspect(target, settings)
        fingerprint = materials.fingerprint(materials.used_materials(mesh))
    except materials.MaterialError as error:
        raise g.GenerationError(str(error)) from error
    token = hashlib.sha256(_json([
        context.scene.as_pointer(), context.view_layer.as_pointer(), source, root, root[g.SET_KEY],
        level, _object_state(target), target.active_material_index, settings.encoded(), fingerprint,
    ])).hexdigest()
    vector = settings.mode in {"BAKE", "ATLAS"} and len(mesh.uv_layers) >= 8
    return MaterialPlan(token, target.name, materials.draw_calls(mesh), after, vector)


def update_materials(context, source, level, settings, *, confirmed=False, token=""):
    """Swap a private mesh copy only after baking, validation and a fresh confirmation check."""
    if not confirmed or not token:
        raise g.GenerationError("Explicit confirmation is required to change LOD materials")
    plan = prepare_materials(context, source, level, settings)
    if plan.token != token:
        raise g.GenerationError("Material confirmation is stale; reopen the dialog")
    root, target = _owned_target(context, source, level, require_faces=True)
    old = target.data
    active = target.active_material_index
    restoring = settings.mode == "KEEP"
    assets = materials.owned_assets(old) if restoring else ([], [])
    with g._Staging() as staging:
        mesh = old.copy()
        staging.meshes.append(mesh)
        mesh.use_fake_user = False
        try:
            new_active = materials.apply(mesh, target.matrix_world, settings, staging, active=active)
        except materials.MaterialError as error:
            raise g.GenerationError(str(error)) from error
        mesh[g.MESH_SET_KEY] = root[g.SET_KEY]
        mesh[g.MESH_LEVEL_KEY] = level
        if materials.draw_calls(mesh) != plan.after or g.triangle_count(mesh) != g.triangle_count(old):
            raise g.GenerationError("Material output differs from the confirmed plan")
        if prepare_materials(context, source, level, settings).token != token:
            raise g.GenerationError("The target or shader changed while processing materials")
        try:
            _install_mesh(target, mesh)
            target.active_material_index = new_active
            if list(mesh.materials) != [slot.material for slot in target.material_slots]:
                raise g.GenerationError("Material installation changed object bindings")
        except Exception:
            target.data = old
            target.active_material_index = active
            raise
        staging.committed = True
    try:
        if _owned_disposable(old, root[g.SET_KEY], level):
            _remove_owned_mesh(old)
            _cleanup_assets(assets)
    except Exception as error:
        return f"Materials applied; previous data cleanup: {error}"
    return ""


def rebuild(
    context, source, level, ratio=0.5, *, confirmed=False, token="", settings=None, from_lod0=False,
):
    """Replace only the selected mesh after explicit, non-stale confirmation."""
    if not confirmed or not token:
        raise g.GenerationError("Explicit confirmation and a fresh rebuild token are required")
    plan = prepare(context, source, level, ratio, settings=settings, from_lod0=from_lod0)
    if token != plan.token:
        raise g.GenerationError("Rebuild confirmation is stale; reopen the confirmation dialog")
    ratio = plan.ratio
    root, previous, target = _preflight(context, source, level, ratio)
    settings = g._validate_settings(settings or simplify.Settings(), previous)
    old_mesh = target.data
    old_pointer = old_mesh.as_pointer()
    old_counts = list(root[g.TRIANGLES_KEY])
    metadata = {
        key: (key in target, target.get(key))
        for key in ("_lodgen_rebuild_ratio", g.RECIPE_KEY, g.REDUCTION_KEY, g.BUDGET_KEY)
    }
    with g._Staging() as staging:
        mesh, report = _build_candidate(
            context, previous, plan.effective_ratio, staging, settings, plan.requested_triangles,
        )
        triangles = g.triangle_count(mesh)
        if triangles == 0 or triangles > plan.input_triangles:
            raise g.GenerationError("The rebuilt level is empty or unexpectedly larger than its input")
        if len(mesh.materials) != len(target.material_slots):
            raise g.GenerationError("Rebuilding changed the material layout; the target was not replaced")
        # A handler/script may have edited the input or target during evaluation.
        if prepare(
            context, source, level, ratio, settings=settings, from_lod0=from_lod0,
        ).token != token:
            raise g.GenerationError("Scene data changed during rebuilding; the target was not replaced")
        mesh[g.MESH_SET_KEY] = root[g.SET_KEY]
        mesh[g.MESH_LEVEL_KEY] = level
        bindings = _bindings(target)
        try:
            _install_mesh(target, mesh)
            _record_rebuild(
                root, target, level, ratio, triangles, settings, report, budgets.Budget(ratio, from_lod0),
            )
            if _bindings(target) != bindings:
                raise g.GenerationError("Mesh replacement changed object bindings")
        except Exception:
            target.data = old_mesh
            root[g.TRIANGLES_KEY] = old_counts
            for key, (existed, value) in metadata.items():
                if existed:
                    target[key] = value
                elif key in target:
                    del target[key]
            raise
        staging.committed = True
    retained = True
    cleanup_warning = ""
    try:
        if _owned_disposable(old_mesh, root[g.SET_KEY], level):
            _remove_owned_mesh(old_mesh)
            retained = False
    except Exception as error:
        # Installation already succeeded. Do not falsely report a rollback, or
        # dereference an ID that a failing cleanup hook may already have freed.
        cleanup_warning = f"{type(error).__name__}: {error}"
        retained = any(mesh.as_pointer() == old_pointer for mesh in bpy.data.meshes)
    return RebuildResult(
        target.name, triangles, retained, cleanup_warning,
        report.limited, report.requested_triangles, report.reason,
        ("Shader inputs kept natively, not reprojected: " + ", ".join(report.appearance_unhandled))
        if report.appearance_unhandled else "",
    )
