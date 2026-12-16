import json
import math
import textwrap
from contextlib import contextmanager

import bpy
from bpy.app.handlers import persistent
from bpy.props import BoolProperty, CollectionProperty, EnumProperty, FloatProperty, IntProperty, PointerProperty, StringProperty
from bpy.types import Operator, Panel, PropertyGroup, UIList

from . import generation
from . import rebuild as rebuilding
from . import simplify
from . import budgets
from . import materials
from . import sections


_sync_depth = 0


@contextmanager
def _quiet_updates():
    global _sync_depth
    _sync_depth += 1
    try:
        yield
    finally:
        _sync_depth -= 1


def _root(entry):
    source = entry.object_ref
    roots = generation.source_sets(entry.id_data, source) if source else []
    return roots[0] if len(roots) == 1 else None


def _level_count(entry):
    root = _root(entry)
    count = root.get(generation.COUNT_KEY) if root else entry.id_data.lodgen_props.iterations
    return count if type(count) is int and 1 <= count <= generation.MAX_LEVELS else 0


def _level_object(entry, level):
    if level == -1:
        return entry.object_ref
    root = _root(entry)
    if root is not None:
        try:
            obj = generation.level_object(root, level)
            return obj if obj.type == "MESH" else None
        except generation.GenerationError:
            pass
    return None


def _active_level(entry):
    index = entry.level_index if entry else -1
    return entry.levels[index] if entry and 0 <= index < len(entry.levels) else None


def _saved_budget(obj, default):
    if obj is None:
        return default
    try:
        if generation.BUDGET_KEY in obj:
            return budgets.Budget.decode(obj[generation.BUDGET_KEY])
        if "_lodgen_rebuild_ratio" in obj:
            return budgets.Budget(obj["_lodgen_rebuild_ratio"]).validate()
        report = json.loads(obj.get(generation.REDUCTION_KEY, "{}"))
        if not isinstance(report, dict):
            raise ValueError("Invalid reduction report")
        if report.get("input_triangles", 0) > 0:
            if default.requested(report["input_triangles"], 0) == report["requested_triangles"]:
                # Integer requests such as floor(28003 * .5) do not encode the
                # original fraction exactly. Retain the known default if it
                # reproduces that request, rather than displaying 49.998%.
                return default
            return budgets.Budget(report["requested_triangles"] / report["input_triangles"]).validate()
    except (ValueError, KeyError, TypeError):
        pass
    return default


def _saved_shape_settings(obj):
    if obj is not None:
        try:
            recipe = json.loads(obj.get(generation.RECIPE_KEY, "{}"))
            if isinstance(recipe, dict):
                error = recipe.get("far_error")
                if type(error) not in (float, int) or not 0 < error <= 0.05 + 1e-8:
                    error = 0
                mode = recipe.get("sections")
                if mode not in tuple(item[0] for item in sections.MODES):
                    mode = "OFF"
                return error, recipe.get("outer_shell") is True, mode
        except (ValueError, TypeError):
            pass
    return 0, False, "OFF"


def _sync_levels(entry, *, reset=False):
    """Synchronize UI data only, outside draw; never write a mesh or owned metadata."""
    props = entry.id_data.lodgen_props
    count = _level_count(entry)
    with _quiet_updates():
        if entry.ui_message.startswith("Increasing LOD0 targets cannot be converted"):
            entry.ui_message = ""
        if reset:
            entry.levels.clear()
        initializing = not entry.levels
        root = _root(entry)
        default = budgets.Budget(props.decimation_scale)
        saved = [
            _saved_budget(_level_object(entry, level), default) for level in range(1, count)
        ]
        if not entry.levels:
            entry.from_lod0 = bool(saved) and all(budget.from_lod0 for budget in saved)
        while len(entry.levels) > count + 1:
            entry.levels.remove(len(entry.levels) - 1)
        while len(entry.levels) < count + 1:
            row = entry.levels.add()
            row.level = len(entry.levels) - 2
            row.remaining_percent = 100
            if row.level < 1:
                continue
            if root is None:
                row.far_lod = row.level == 3
                row.sections = "RINGS" if row.level == 1 else "COARSE"
            else:
                error, row.outer_shell, row.sections = _saved_shape_settings(_level_object(entry, row.level))
                if error:
                    row.far_lod = True
                    row.bend_error_percent = error * 100
            budget = saved[row.level - 1]
            ratio = budget.ratio
            if root is None and entry.from_lod0:
                ratio = props.decimation_scale ** row.level
            elif budget.from_lod0 != entry.from_lod0:
                # Mixed-basis API/legacy sets cannot always be expressed by one
                # checkbox. Show a conservative editable request, not a rebuild.
                obj = _level_object(entry, row.level)
                previous = _level_object(entry, row.level - 1)
                baseline = _level_object(entry, 0)
                if obj and previous and baseline:
                    basis_count = generation.triangle_count(baseline.data if budget.from_lod0 else previous.data)
                    ui_count = generation.triangle_count(baseline.data if entry.from_lod0 else previous.data)
                    ratio = budgets.convert_percent(ratio * 100, basis_count, ui_count) / 100
                entry.ui_message = "Mixed saved budget bases: review imported percentages before rebuilding"
            row.remaining_percent = 100 * ratio
            row.budget_edited = root is not None
        entry.level_index = min(entry.level_index, max(0, len(entry.levels) - 1))
        if initializing and bpy.context.scene == entry.id_data:
            active = bpy.context.view_layer.objects.active
            for row in entry.levels:
                if active is not None and _level_object(entry, row.level) == active:
                    entry.level_index = row.level + 1
                    break


def _source_changed(entry, context):
    if _sync_depth:
        return
    with _quiet_updates():
        entry.from_lod0 = False
        entry.level_index = 0
        entry.ui_message = ""
        entry.levels.clear()
    _sync_levels(entry)


def _percent_changed(row, context):
    if not _sync_depth:
        row.budget_edited = True


def _conversion_counts(entry, context):
    """Count the actual rebuild inputs, including supported hidden modifiers."""
    count = _level_count(entry)
    objects = [_level_object(entry, level) for level in range(count - 1)]
    if not objects or any(obj is None for obj in objects):
        raise generation.GenerationError("Enable/restore the missing LOD inputs before converting budgets")
    with generation._Staging() as staging:
        counts = []
        for obj in objects:
            if obj.modifiers:
                if context is None or context.scene != entry.id_data or context.mode != "OBJECT":
                    raise generation.GenerationError("Switch to Object Mode to evaluate modifier budget inputs")
                generation._validate_static_mesh(obj)
                _, mesh = rebuilding._snapshot(context, obj, staging)
            else:
                mesh = obj.data
            counts.append(generation.triangle_count(mesh))
    return counts


def _basis_changed(entry, context):
    if _sync_depth:
        return
    entry.ui_message = ""
    try:
        rows = [row for row in entry.levels if row.level > 0]
        if _root(entry) is None:
            percentages = [ratio * 100 for ratio in budgets.convert(
                [row.remaining_percent / 100 for row in rows], to_lod0=entry.from_lod0,
            )]
        elif rows:
            counts = _conversion_counts(entry, context)
            percentages = [
                budgets.convert_percent(
                    row.remaining_percent,
                    counts[index] if entry.from_lod0 else counts[0],
                    counts[0] if entry.from_lod0 else counts[index],
                )
                for index, row in enumerate(rows)
            ]
        else:
            percentages = []
    except (ValueError, generation.GenerationError) as error:
        with _quiet_updates():
            entry.from_lod0 = not entry.from_lod0
        entry.ui_message = str(error)
        return
    with _quiet_updates():
        for row, percent in zip(rows, percentages):
            row.remaining_percent = percent


def _relative_get(entry):
    return not entry.from_lod0


def _relative_set(entry, value):
    # Keep existing scene settings/API compatible, but expose the user's
    # convention: checked = previous LOD, unchecked = absolute LOD0.
    entry.from_lod0 = not value


def _defaults_changed(props, context):
    if _sync_depth:
        return
    with _quiet_updates():
        for entry in props.objects:
            if _root(entry) is not None:
                continue
            for row in entry.levels:
                if row.level > 0 and not row.budget_edited:
                    ratio = props.decimation_scale ** row.level if entry.from_lod0 else props.decimation_scale
                    row.remaining_percent = 100 * ratio


def _count_changed(props, context):
    if not _sync_depth:
        for entry in props.objects:
            if _root(entry) is None:
                _sync_levels(entry)


def _preview_entry(context, entry, level):
    generation.preview(
        context, entry.object_ref, level,
        sources=(item.object_ref for item in context.scene.lodgen_props.objects),
    )


def _preview_selection(entry, context, *, source_changed=False):
    if _sync_depth or context is None or context.scene != entry.id_data:
        return
    row = _active_level(entry)
    if row is None:
        return
    entry.ui_message = ""
    level = row.level
    if level >= 0 and _root(entry) is None:
        if not source_changed:
            return  # Editing a planned row has no viewport side effects.
        level = -1  # The source itself exists even before the first build.
    try:
        _preview_entry(context, entry, level)
    except generation.GenerationError as error:
        entry.ui_message = str(error)


def _source_index_changed(scene, context):
    if not _sync_depth:
        entry = _active_entry(context) if context and context.scene == scene else None
        if entry:
            _sync_levels(entry)
            _preview_selection(entry, context, source_changed=True)


class LODGenLevel(PropertyGroup):
    level: IntProperty(default=-1, min=-1, max=generation.MAX_LEVELS - 1)
    remaining_percent: FloatProperty(
        name="Target (%)", subtype="PERCENTAGE", default=50, min=0, soft_max=100, precision=2,
        description="Requested triangle budget, not the current mesh percentage; applied only on creation or confirmed rebuild. Above 100% never upsamples",
        update=_percent_changed,
    )
    budget_edited: BoolProperty(default=False, options={"HIDDEN"})
    sections: EnumProperty(name="Shape", items=sections.MODES, default="OFF")
    far_lod: BoolProperty(
        name="Far LOD · Straighten Bends", default=False,
        description="Only this level: simplify shallow bends on long parts before Collapse; may finish below target",
    )
    bend_error_percent: FloatProperty(
        name="Bend Error (%)", default=3.5, min=0.01, max=5, precision=2,
        description="Maximum sampled surface deviation of the bend pass, as a percentage of each part's length",
    )
    outer_shell: BoolProperty(
        name="Far LOD · Outer Shell", default=False,
        description="Experimental: remove low-visibility surfaces and tiny bevels on opaque props viewed from outside. Can leave open backs and change thickness",
    )
    material_mode: EnumProperty(
        name="Materials", items=materials.MODES, default="KEEP",
        description="For this derived level only. Existing meshes use a separate confirmed material action",
    )
    resize_textures: BoolProperty(
        name="Resize Textures", default=False,
        description="Cap Base Color images on this level; off reuses originals for mipmapping",
    )
    texture_size: EnumProperty(
        name="Texture Resolution", default="1024",
        items=[(str(n), str(n), f"{n} pixels: longest side for Resize, square for Bake or Atlas") for n in materials.SIZES],
    )


class LODGenObject(PropertyGroup):
    object_ref: PointerProperty(name="Object", type=bpy.types.Object, update=_source_changed)
    levels: CollectionProperty(type=LODGenLevel)
    level_index: IntProperty(default=0, min=0, update=_preview_selection)
    from_lod0: BoolProperty(
        name="Budget From LOD0", default=False, update=_basis_changed, options={"HIDDEN"},
        description="Internal absolute-budget setting retained for existing files and scripts",
    )
    relative_budget: BoolProperty(
        name="Relative Budget", default=True, get=_relative_get, set=_relative_set,
        description="Checked: target is a percentage of the previous LOD. Unchecked: percentage of LOD0. Switching preserves targets for existing inputs; never rebuilds",
    )
    ui_message: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    profile: EnumProperty(name="Profile", items=simplify.PROFILES, default="GENERAL")
    protected_group: StringProperty(
        name="Protect Group",
        description="Existing vertex group with binary weights: 1 = fixed vertex, 0 = free",
    )
    planar_angle: FloatProperty(
        name="Planar Angle", subtype="ANGLE", default=math.radians(1),
        min=0.0, max=math.radians(15),
    )
    bounds_error_percent: FloatProperty(
        name="Bounds Error (%)", default=5.0, min=0.0, max=25.0,
        description="Maximum change of each measured component extent; not a full silhouette guarantee",
    )
    surface_transfer: BoolProperty(
        name="Transfer UV / Corner Fields", default=True,
        description="Reproject UV and numeric corner shader attributes within UV charts, protecting flat color boundaries; not a full material bake",
    )


def _entry_settings(entry, level=None):
    if entry is None:
        return simplify.Settings()
    row = next((row for row in entry.levels if row.level == level), None)
    return simplify.Settings(
        entry.profile, entry.protected_group, entry.planar_angle, entry.bounds_error_percent / 100,
        entry.surface_transfer, row.bend_error_percent / 100 if row and row.far_lod else 0,
        bool(row and row.outer_shell), row.sections if row else "OFF",
    )


class LODGenProperties(PropertyGroup):
    objects: CollectionProperty(type=LODGenObject)
    decimation_scale: FloatProperty(
        name="Default New-Level Ratio",
        description="Seed unedited budgets for new sets; individual percentages are edited in the level list",
        default=0.5,
        min=0.01,
        max=1.0,
        update=_defaults_changed,
    )
    iterations: IntProperty(
        name="LOD Count",
        description="Number of levels in new sets, including LOD0. Use Delete LOD to shorten an existing set",
        default=3,
        min=1,
        max=generation.MAX_LEVELS,
        update=_count_changed,
    )


def _active_source(context):
    entry = _active_entry(context)
    return entry.object_ref if entry else None


def _active_entry(context):
    props = context.scene.lodgen_props
    index = context.scene.lodgen_list_index
    if 0 <= index < len(props.objects):
        return props.objects[index]
    return None


def _level_budget(entry, row):
    try:
        return budgets.Budget(row.remaining_percent / 100, entry.from_lod0).validate()
    except ValueError as error:
        raise generation.GenerationError(str(error)) from error


def _material_settings(row):
    size = int(row.texture_size)
    if row.material_mode in materials.SIMPLE and not row.resize_textures:
        size = 0
    return materials.Settings(row.material_mode, size)


def _level_details(entry, row):
    """Read editable-mesh statistics; no evaluation or data writes during draw."""
    root = _root(entry)
    previous = _level_object(entry, row.level - 1) if root else None
    baseline = _level_object(entry, 0) if root else entry.object_ref
    if baseline is None or (root and previous is None):
        raise generation.GenerationError("The budget input or LOD0 is missing / ambiguous")
    base_count = generation.triangle_count(baseline.data)
    input_count = generation.triangle_count(previous.data) if previous else base_count
    if root is None:
        # A new chain has no guarded results yet. Predict only nominal targets;
        # creation still uses each actual generated input, not these estimates.
        for earlier in entry.levels:
            if 0 < earlier.level < row.level:
                input_count = min(input_count, _level_budget(entry, earlier).requested(input_count, base_count))
    if base_count < 1 or input_count < 1:
        raise generation.GenerationError("The budget input is empty")
    obj = _level_object(entry, row.level)
    actual = generation.triangle_count(obj.data) if obj else None
    try:
        report = json.loads(obj.get(generation.REDUCTION_KEY, "{}")) if obj else {}
        if not isinstance(report, dict):
            report = {}
    except (ValueError, TypeError):
        report = {}
    return {
        "input_triangles": input_count,
        "basis_triangles": base_count if entry.from_lod0 else input_count,
        "target_triangles": _level_budget(entry, row).requested(input_count, base_count),
        "actual_triangles": actual,
        "actual_lod0_percent": 100 * actual / base_count if actual is not None else None,
        "actual_previous_percent": 100 * actual / input_count if actual is not None else None,
        "modifiers": bool(baseline.modifiers or (previous and previous.modifiers) or (obj and obj.modifiers)),
        "report": report,
    }


def _previewing(context, obj):
    space = context.space_data
    viewport = space if space and space.type == "VIEW_3D" else None
    return bool(
        obj and context.view_layer.objects.active == obj
        and obj.select_get(view_layer=context.view_layer)
        and obj.visible_get(view_layer=context.view_layer, viewport=viewport)
    )


def _selected_state(context):
    entry = _active_entry(context)
    row = _active_level(entry)
    if entry is None or entry.object_ref is None or row is None or row.level < 1:
        raise generation.GenerationError("Select an existing derived LOD in the level list")
    if not _previewing(context, _level_object(entry, row.level)):
        raise generation.GenerationError(f"Show and select LOD{row.level} in the viewport before rebuilding")
    return json.dumps([
        entry.object_ref.as_pointer(), row.level, _level_budget(entry, row).encoded(),
        _entry_settings(entry, row.level).encoded(),
    ])


class LODGEN_UL_ObjectList(UIList):
    def draw_item(self, context, layout, data, item, icon,
                  active_data, active_propname, index):
        obj = item.object_ref
        layout.label(text=obj.name if obj else "<missing>", icon="MESH_DATA")
        layout.prop(item, "profile", text="")


class LODGEN_UL_LevelList(UIList):
    def draw_item(self, context, layout, data, item, icon,
                  active_data, active_propname, index):
        obj = _level_object(data, item.level)
        name = "Source" if item.level == -1 else f"LOD{item.level}"
        if item.level > 0 and (item.far_lod or item.outer_shell):
            name += " · Far"
        row = layout.row()
        row.label(text=name, icon="LOCKED" if item.level < 1 else "MESH_DATA")
        if obj and obj.type == "MESH":
            suffix = " + modifiers" if obj.modifiers else ""
            count = generation.triangle_count(obj.data)
            basis = _level_object(data, 0 if data.from_lod0 else max(0, item.level - 1))
            basis_count = generation.triangle_count(basis.data) if basis else 0
            percentage = f" · {100 * count / basis_count:.2f}%" if item.level >= 0 and basis_count else ""
            row.label(text=f"{count:,} tri{percentage}{suffix}")
        elif _root(data) is not None:
            row.label(text="Missing / ambiguous", icon="ERROR")
        elif item.level > 0:
            basis = "LOD0" if data.from_lod0 else "prev."
            row.label(text=f"{item.remaining_percent:.3g}% {basis} · planned")
        else:
            row.label(text="Snapshot · planned")


class LODGEN_OT_RefreshLevels(Operator):
    bl_idname = "lodgen.refresh_levels"
    bl_label = "Refresh Level List"
    bl_description = "Read the owned levels without replacing meshes or existing budget settings"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return _active_entry(context) is not None

    def execute(self, context):
        _sync_levels(_active_entry(context))
        return {"FINISHED"}


class LODGEN_OT_AddSelected(Operator):
    bl_idname = "lodgen.add_selected"
    bl_label = "Add Selected Meshes"
    bl_description = "Add selected source meshes, excluding generated levels"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return context.mode == "OBJECT" and bool(context.selected_objects)

    def execute(self, context):
        props = context.scene.lodgen_props
        added = 0
        for obj in context.selected_objects:
            if obj.type != "MESH" or obj.get(generation.SET_KEY):
                continue
            if not any(item.object_ref == obj for item in props.objects):
                props.objects.add().object_ref = obj
                added += 1
        if added:
            # Adding a batch is not list navigation. Keep the viewport selection.
            with _quiet_updates():
                context.scene.lodgen_list_index = len(props.objects) - 1
        self.report({"INFO"}, f"Added {added} source mesh(es)")
        return {"FINISHED"}


class LODGEN_OT_RemoveSelected(Operator):
    bl_idname = "lodgen.remove_selected"
    bl_label = "Remove Active Entry"
    bl_description = "Remove the active entry from the list, not the scene"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        index = context.scene.lodgen_list_index
        return 0 <= index < len(context.scene.lodgen_props.objects)

    def execute(self, context):
        props = context.scene.lodgen_props
        props.objects.remove(context.scene.lodgen_list_index)
        with _quiet_updates():
            context.scene.lodgen_list_index = max(0, min(context.scene.lodgen_list_index, len(props.objects) - 1))
        return {"FINISHED"}


class LODGEN_OT_GenerateLODs(Operator):
    bl_idname = "lodgen.generate_lods"
    bl_label = "Create New LOD Sets"
    bl_description = "Create static LOD snapshots; never overwrite existing levels or change source visibility"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return context.mode == "OBJECT" and bool(context.scene.lodgen_props.objects)

    def execute(self, context):
        props = context.scene.lodgen_props
        hidden = []
        try:
            # List navigation can close the local eye on planned sources.
            # Evaluate the whole listed batch, retaining all other visibility guards.
            for entry in props.objects:
                _sync_levels(entry)
                obj = entry.object_ref
                if (obj and obj.type == "MESH" and obj.name in context.view_layer.objects
                        and obj.hide_get(view_layer=context.view_layer) and _root(entry) is None):
                    hidden.append(obj)
                    obj.hide_set(False, view_layer=context.view_layer)
            if hidden:
                context.view_layer.update()
            results = generation.generate(
                context,
                [item.object_ref for item in props.objects],
                ratio=props.decimation_scale,
                count=props.iterations,
                settings_by_source={
                    item.object_ref: _entry_settings(item) for item in props.objects
                    if item.object_ref is not None
                },
                budgets_by_source={
                    entry.object_ref: [
                        _level_budget(entry, row) for row in entry.levels if row.level > 0
                    ] for entry in props.objects if entry.object_ref is not None
                },
                far_errors_by_source={
                    entry.object_ref: {
                        row.level: row.bend_error_percent / 100 for row in entry.levels if row.level > 0 and row.far_lod
                    } for entry in props.objects if entry.object_ref is not None
                },
                shells_by_source={
                    entry.object_ref: {row.level: True for row in entry.levels if row.level > 0 and row.outer_shell}
                    for entry in props.objects if entry.object_ref is not None
                },
                sections_by_source={
                    entry.object_ref: {row.level: row.sections for row in entry.levels if row.level > 0}
                    for entry in props.objects if entry.object_ref is not None
                },
                materials_by_source={
                    entry.object_ref: {
                        row.level: _material_settings(row) for row in entry.levels
                        if row.level > 0 and row.material_mode != "KEEP"
                    } for entry in props.objects if entry.object_ref is not None
                },
            )
        except generation.GenerationError as error:
            self.report({"WARNING"}, str(error))
            return {"CANCELLED"}
        except Exception as error:
            self.report({"ERROR"}, f"Generation failed; new data rolled back: {error}")
            return {"CANCELLED"}
        finally:
            for obj in hidden:
                obj.hide_set(True, view_layer=context.view_layer)
        self.report({"INFO"}, f"Created {len(results)} LOD set(s); use Preview to inspect them")
        limited = [
            obj for _, _, levels in results for obj in levels[1:]
            if json.loads(obj[generation.REDUCTION_KEY])["limited"]
        ]
        if limited:
            self.report({"WARNING"}, f"{len(limited)} level(s) could not reach their requested budgets; inspect reduction metadata")
        if any(
            json.loads(obj[generation.REDUCTION_KEY]).get("appearance_unhandled")
            for _, _, levels in results for obj in levels[1:]
        ):
            self.report({"WARNING"}, "Some shader inputs are not reprojected; inspect the reduction metadata")
        return {"FINISHED"}


class LODGEN_OT_Preview(Operator):
    bl_idname = "lodgen.preview"
    bl_label = "Preview LOD"
    bl_description = "Show only this mesh and level from the list in the active view layer"
    bl_options = {"REGISTER", "UNDO"}

    level: IntProperty(default=-1, min=-1, max=generation.MAX_LEVELS - 1)

    @classmethod
    def poll(cls, context):
        return context.mode == "OBJECT" and _active_source(context) is not None

    def execute(self, context):
        try:
            _preview_entry(context, _active_entry(context), self.level)
        except generation.GenerationError as error:
            self.report({"WARNING"}, str(error))
            return {"CANCELLED"}
        entry = _active_entry(context)
        _sync_levels(entry)
        with _quiet_updates():
            entry.level_index = self.level + 1
            entry.ui_message = ""
        return {"FINISHED"}


def _delete_request(context):
    entry = _active_entry(context)
    row = _active_level(entry)
    if not row or row.level < 1 or not _root(entry):
        raise generation.GenerationError("Select an existing LOD1 or higher; Source and LOD0 are protected")
    if [r.level for r in entry.levels] != list(range(-1, _level_count(entry))):
        raise generation.GenerationError("Refresh the level list before deleting a level")
    if not _previewing(context, _level_object(entry, row.level)):
        raise generation.GenerationError(f"Show and select LOD{row.level} in the viewport first")
    return entry, row.level


class LODGEN_OT_DeleteLevel(Operator):
    bl_idname = "lodgen.delete_level"
    bl_label = "Delete Selected LOD"
    bl_description = "Delete the previewed LOD from this set; later levels move down without rebuilding"
    bl_options = {"UNDO"}

    confirm_delete: BoolProperty(default=False, options={"HIDDEN", "SKIP_SAVE"})
    request_token: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    target_label: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    level: IntProperty(options={"HIDDEN", "SKIP_SAVE"})
    count: IntProperty(options={"HIDDEN", "SKIP_SAVE"})
    triangles: IntProperty(options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def poll(cls, context):
        return context.mode == "OBJECT" and _active_source(context) is not None

    def invoke(self, context, event):
        self.confirm_delete = False
        self.request_token = ""
        try:
            entry, level = _delete_request(context)
            plan = rebuilding.prepare_delete(context, entry.object_ref, level)
        except generation.GenerationError as error:
            self.report({"WARNING"}, str(error))
            return {"CANCELLED"}
        self.request_token = plan.token
        self.target_label = plan.target_name
        self.level, self.count, self.triangles = plan.level, plan.count, plan.triangles
        return context.window_manager.invoke_props_dialog(
            self, width=420, title=f"Delete LOD{level}?",
            confirm_text=f"Delete LOD{level}", cancel_default=True,
        )

    def draw(self, context):
        layout = self.layout
        layout.label(text=f"{self.target_label} · {self.triangles:,} tri", icon="TRASH")
        layout.label(text=f"Delete this object and its edits. Levels: {self.count} → {self.count - 1}")
        if self.level + 1 < self.count:
            layout.label(text="Later levels move down one number without rebuilding.")
            layout.label(text="Relative budgets use the new previous level.")
        layout.label(text=f"Preview LOD{self.level - 1} after deletion.")

    def execute(self, context):
        try:
            entry, level = _delete_request(context)
            warning = rebuilding.delete_level(
                context, entry.object_ref, level, token=self.request_token,
                confirmed=self.options.is_invoke or self.confirm_delete,
            )
        except generation.GenerationError as error:
            self.report({"WARNING"}, str(error))
            return {"CANCELLED"}
        except Exception as error:
            self.report({"ERROR"}, f"Level deletion failed: {error}")
            return {"CANCELLED"}
        with _quiet_updates():
            # Move the rows themselves, including unsaved budgets, Far and material settings.
            entry.levels.remove(level + 1)
            for index in range(level + 1, len(entry.levels)):
                entry.levels[index].level = index - 1
            entry.level_index = level  # Source occupies row 0.
            entry.ui_message = warning
        self.report({"WARNING"} if warning else {"INFO"}, warning or f"Deleted LOD{level} from {entry.object_ref.name}")
        return {"FINISHED"}


class LODGEN_OT_Rebuild(Operator):
    bl_idname = "lodgen.rebuild"
    bl_label = "Rebuild One LOD"
    bl_description = "Confirm replacement of one level from the previous LOD; all other levels stay untouched"
    # No last-operation adjustment panel: every replacement needs a fresh token.
    bl_options = {"UNDO"}

    level: IntProperty(default=1, min=1, max=generation.MAX_LEVELS - 1)
    ratio: FloatProperty(default=0.5, min=0, soft_max=1.0)
    from_lod0: BoolProperty(default=False)
    use_selected: BoolProperty(default=False, options={"HIDDEN", "SKIP_SAVE"})
    selection_key: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    confirm_replace: BoolProperty(default=False, options={"HIDDEN", "SKIP_SAVE"})
    request_token: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    source_label: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    target_label: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    current_triangles: IntProperty(options={"HIDDEN", "SKIP_SAVE"})
    input_triangles: IntProperty(options={"HIDDEN", "SKIP_SAVE"})
    basis_triangles: IntProperty(options={"HIDDEN", "SKIP_SAVE"})
    requested_triangles: IntProperty(options={"HIDDEN", "SKIP_SAVE"})
    all_fixed: IntProperty(options={"HIDDEN", "SKIP_SAVE"})
    recipe_label: StringProperty(options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def poll(cls, context):
        return context.mode == "OBJECT" and _active_source(context) is not None

    def _request(self, context, *, opening=False):
        if not self.use_selected:
            return self.level, budgets.Budget(self.ratio, self.from_lod0)
        key = _selected_state(context)
        if opening:
            self.selection_key = key
        elif self.selection_key != key:
            raise generation.GenerationError("Selection or settings changed; reopen the confirmation dialog")
        entry = _active_entry(context)
        row = _active_level(entry)
        # A second float32 round-trip through the operator's ratio would turn
        # e.g. 35% of 1,280 into 447 instead of the 448 shown in the panel.
        return row.level, _level_budget(entry, row)

    def invoke(self, context, event):
        self.confirm_replace = False
        self.request_token = ""
        try:
            # Operator Search has no button properties. It must not silently
            # pick the default LOD1 while another row is being previewed.
            if not self.properties.is_property_set("level"):
                self.use_selected = True
            level, budget = self._request(context, opening=True)
            plan = rebuilding.prepare(
                context, _active_source(context), level, budget.ratio,
                settings=_entry_settings(_active_entry(context), level),
                from_lod0=budget.from_lod0,
            )
        except generation.GenerationError as error:
            self.report({"WARNING"}, str(error))
            return {"CANCELLED"}
        self.request_token = plan.token
        self.level = plan.level
        self.ratio = plan.ratio
        self.from_lod0 = plan.from_lod0
        self.source_label = plan.source_name
        self.target_label = plan.target_name
        self.current_triangles = plan.current_triangles
        self.input_triangles = plan.input_triangles
        self.basis_triangles = plan.basis_triangles
        self.requested_triangles = plan.requested_triangles
        self.all_fixed = plan.all_fixed
        self.recipe_label = plan.recipe
        return context.window_manager.invoke_props_dialog(
            self, width=460, title=f"Replace LOD{level} mesh?",
            confirm_text=f"Replace LOD{level}", cancel_default=True,
        )

    def draw(self, context):
        layout = self.layout
        layout.label(text=f"Source entry: {self.source_label}")
        layout.label(text=f"Replace: {self.target_label} ({self.current_triangles:,} tri)")
        layout.label(text=f"Input: LOD{self.level - 1}, {self.input_triangles:,} tri")
        recipe = json.loads(self.recipe_label) if self.recipe_label else {}
        layout.label(text=f"Profile: {recipe.get('profile', 'GENERAL')}")
        if recipe.get("sections") and not recipe.get("outer_shell"):
            layout.label(text="Shape: " + next(name for key, name, _ in sections.MODES if key == recipe["sections"]))
        if recipe.get("far_error") and self.requested_triangles < self.input_triangles and not self.all_fixed:
            layout.label(text=f"Far LOD: bend pass up to {recipe['far_error']:.2%} of part length")
            layout.label(text="Straightening can finish below the requested target.")
        if recipe.get("outer_shell") and self.requested_triangles < self.input_triangles and not self.all_fixed:
            layout.label(text="Experimental Outer Shell: can open backs and remove thickness.")
        if recipe.get("protected_group"):
            layout.label(text=f"Fixed vertices: {recipe['protected_group']}")
        basis = "LOD0" if self.from_lod0 else f"LOD{self.level - 1}"
        layout.label(text=f"Budget: {self.ratio:.3%} of {basis} ({self.basis_triangles:,} tri)")
        layout.label(text=f"Requested target: {self.requested_triangles:,} tri")
        if self.requested_triangles > self.input_triangles:
            layout.label(text="Above available input: no upsampling or detail restoration.", icon="ERROR")
        elif self.all_fixed:
            layout.label(text=f"All {self.all_fixed:,} vertices fixed: no reduction.", icon="ERROR")
        else:
            layout.label(text="Protection can keep more triangles than the target.")
        layout.label(text="Source, LOD0 and other levels will not be rebuilt.")
        layout.label(text=f"Discard edits, UVs and normals on LOD{self.level} only.", icon="ERROR")

    def execute(self, context):
        try:
            level, budget = self._request(context)
            # The interactive invoke path reaches execute only on the dialog's
            # explicit Replace action. Direct EXEC calls still require opt-in.
            result = rebuilding.rebuild(
                context, _active_source(context), level, budget.ratio,
                confirmed=self.options.is_invoke or self.confirm_replace, token=self.request_token,
                settings=_entry_settings(_active_entry(context), level),
                from_lod0=budget.from_lod0,
            )
        except generation.GenerationError as error:
            self.report({"WARNING"}, str(error))
            return {"CANCELLED"}
        except Exception as error:
            self.report({"ERROR"}, f"Rebuild failed; target mesh restored: {error}")
            return {"CANCELLED"}
        before = f"{self.current_triangles:,} → " if self.current_triangles else ""
        status = f"Rebuilt {result.target_name}: {before}{result.triangles:,} tri"
        if result.limited:
            self.report({"WARNING"}, f"{status} (target {result.requested_triangles:,}): {result.reason}")
        else:
            self.report({"INFO"}, status)
        if result.appearance_warning:
            self.report({"WARNING"}, result.appearance_warning)
        if result.cleanup_warning:
            self.report({"WARNING"}, f"Rebuild succeeded, but old-mesh cleanup reported: {result.cleanup_warning}")
        elif result.retained_previous_mesh:
            self.report({"INFO"}, "Previous mesh retained: shared, pinned, asset, or unverified ownership")
        return {"FINISHED"}


def _material_request(context):
    entry = _active_entry(context)
    row = _active_level(entry)
    if not row or row.level < 1:
        raise generation.GenerationError("Select an existing derived LOD")
    obj = _level_object(entry, row.level)
    if not _previewing(context, obj):
        raise generation.GenerationError(f"Show and select LOD{row.level} in the viewport first")
    settings = materials.Settings() if materials.KEY in obj.data else _material_settings(row)
    return entry.object_ref, row.level, settings


class LODGEN_OT_Materials(Operator):
    bl_idname = "lodgen.materials"
    bl_label = "Apply or Restore LOD Materials"
    bl_description = "Only change this LOD's materials and generated mapping; keep current geometry and original UVs"
    bl_options = {"UNDO"}

    request_token: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    confirm_change: BoolProperty(default=False, options={"HIDDEN", "SKIP_SAVE"})
    target_label: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    recipe: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    before: IntProperty(options={"HIDDEN", "SKIP_SAVE"})
    after: IntProperty(options={"HIDDEN", "SKIP_SAVE"})
    vector: BoolProperty(options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def poll(cls, context):
        return context.mode == "OBJECT" and _active_source(context) is not None

    def invoke(self, context, event):
        self.request_token = ""
        self.confirm_change = False
        try:
            source, level, settings = _material_request(context)
            plan = rebuilding.prepare_materials(context, source, level, settings)
        except generation.GenerationError as error:
            self.report({"WARNING"}, str(error))
            return {"CANCELLED"}
        self.request_token = plan.token
        self.target_label = plan.target_name
        self.before, self.after, self.vector = plan.before, plan.after, plan.vector
        self.recipe = settings.encoded()
        verb = "Restore" if settings.mode == "KEEP" else "Apply"
        return context.window_manager.invoke_props_dialog(
            self, width=455, title=f"{verb} materials on LOD{level}?",
            confirm_text=f"{verb} on LOD{level}", cancel_default=True,
        )

    def draw(self, context):
        layout = self.layout
        mode, size = json.loads(self.recipe)
        layout.label(text=self.target_label)
        layout.label(text=next(label for key, label, _ in materials.MODES if key == mode))
        layout.label(text=f"Estimated draw calls per pass: {self.before} → {self.after}")
        if mode == "KEEP":
            layout.label(text="Restore slots and remove generated mapping on this level.")
        elif mode in materials.SIMPLE:
            if mode == "TILED":
                layout.label(text="Approximate compatible color multipliers at face corners.")
            label = f"Cap longest side at {size} px." if size else "Reuse original images."
            layout.label(text=f"Base Color: {label}")
        elif mode in {"BAKE", "ATLAS"}:
            count = 1 if mode == "ATLAS" else self.before
            layout.label(text=f"Packed Base Color: {count} × {size} × {size} px, no lighting.")
            if self.vector:
                layout.label(text="8 UV maps in use: coordinates stored as a corner vector.", icon="INFO")
        if mode in materials.SIMPLE or mode in {"BAKE", "ATLAS"}:
            layout.label(text="Drop detail maps; use metallic and roughness socket defaults.")
        layout.label(text="Keep current geometry and original UV maps. No LOD rebuild.")

    def execute(self, context):
        try:
            source, level, settings = _material_request(context)
            warning = rebuilding.update_materials(
                context, source, level, settings, token=self.request_token,
                confirmed=self.options.is_invoke or self.confirm_change,
            )
        except generation.GenerationError as error:
            self.report({"WARNING"}, str(error))
            return {"CANCELLED"}
        except Exception as error:
            self.report({"ERROR"}, f"Material operation failed: {error}")
            return {"CANCELLED"}
        if warning:
            self.report({"WARNING"}, warning)
        else:
            obj = _level_object(_active_entry(context), level)
            verb = "Restored" if settings.mode == "KEEP" else "Applied"
            self.report({"INFO"}, f"{verb} LOD{level} materials · approx. {materials.draw_calls(obj.data)} draws/pass")
        return {"FINISHED"}


def _draw_materials(layout, row, obj, existing, needs_preview):
    box = layout.box()
    if obj:
        calls = materials.draw_calls(obj.data)
        box.label(text=f"Est. draw calls: {calls} / pass", icon="MATERIAL")
    if row.level < 1:
        return
    applied = obj and materials.KEY in obj.data
    if applied:
        data = obj.data[materials.KEY]
        if hasattr(data, "get"):
            label = next((name for key, name, _ in materials.MODES if key == data.get("mode")), "Unknown")
            box.label(text=f"{label} · {data.get('before')} → {calls} draws")
            if data.get("textures"):
                cap = "max " if data.get("mode") in materials.SIMPLE else ""
                box.label(text=f"Packed: {data['textures']} · {cap}{data.get('size')} px")
            if data.get("vector"):
                box.label(text="Bake UV: corner vector (8 UVs full)")
        box.label(text="Restore before rebuilding geometry")
    else:
        box.prop(row, "material_mode", text="Materials")
        if row.material_mode in materials.SIMPLE:
            if row.material_mode == "TILED":
                box.label(text="Tiling + corner tint if compatible")
            box.prop(row, "resize_textures")
            if row.resize_textures:
                box.prop(row, "texture_size", text="Max px")
        elif row.material_mode in {"BAKE", "ATLAS"}:
            box.prop(row, "texture_size", text="Size (px)")
            box.label(text="Base Color · packed, no lighting")
        if not existing and row.material_mode != "KEEP":
            box.label(text="Applied after geometry creation")
        if row.material_mode == "KEEP":
            return
    if existing:
        action = box.row()
        action.enabled = bool(obj and not needs_preview)
        text = "Restore Original Materials…" if applied else f"Apply Materials to LOD{row.level}…"
        action.operator("lodgen.materials", text=text, icon="MATERIAL")


class LODGEN_PT_MainPanel(Panel):
    bl_label = "LODGen"
    bl_idname = "LODGEN_PT_main"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Create"

    def draw(self, context):
        layout = self.layout
        props = context.scene.lodgen_props
        row = layout.row()
        row.template_list(
            "LODGEN_UL_ObjectList", "", props, "objects", context.scene, "lodgen_list_index", rows=3,
        )
        column = row.column(align=True)
        column.operator("lodgen.add_selected", icon="ADD", text="")
        column.operator("lodgen.remove_selected", icon="REMOVE", text="")
        entry = _active_entry(context)
        source = entry.object_ref if entry else None
        root = _root(entry) if source else None
        box = layout.box()
        span = "LOD0 only" if props.iterations == 1 else f"LOD0 – LOD{props.iterations - 1}"
        box.label(text=f"New sets · {span}")
        box.prop(props, "iterations", slider=True)
        if root is None:
            box.prop(props, "decimation_scale")
        if entry and source:
            count = _level_count(entry)
            row = layout.row(align=True)
            label = "1 level" if count == 1 else f"{count} levels"
            row.label(text=f"Current set · {label}" if root else "Planned levels")
            row.operator("lodgen.refresh_levels", text="", icon="FILE_REFRESH")
            layout.template_list(
                "LODGEN_UL_LevelList", "", entry, "levels", entry, "level_index",
                rows=min(6, max(3, len(entry.levels))),
            )
            if len(entry.levels) != count + 1:
                layout.label(text="Level metadata changed; refresh the list", icon="ERROR")
            if count > 1:
                layout.prop(entry, "relative_budget")
            selected = _active_level(entry)
            target = _level_object(entry, selected.level) if root and selected else None
            needs_preview = target is not None and not _previewing(context, target)
            if needs_preview:
                name = "Source" if selected.level == -1 else f"LOD{selected.level}"
                layout.label(text=f"{name} is not active in the viewport", icon="ERROR")
                layout.operator("lodgen.preview", text=f"Show {name} in Viewport", icon="HIDE_OFF").level = selected.level
            if root and selected and selected.level > 0:
                row = layout.row()
                row.enabled = bool(target and not needs_preview)
                row.operator("lodgen.delete_level", text=f"Delete LOD{selected.level}…", icon="TRASH")
            if entry.ui_message:
                message = layout.column(align=True)
                for line in textwrap.wrap(entry.ui_message, width=32):
                    message.label(text=line)
            box = layout.box()
            if selected and selected.level > 0:
                level = selected.level
                box.label(text=f"LOD{level} · next operation")
                box.prop(selected, "remaining_percent")
                shape = box.row()
                shape.enabled = not selected.outer_shell
                shape.prop(selected, "sections")
                if selected.outer_shell:
                    box.label(text="Outer Shell uses the full mesh", icon="INFO")
                box.prop(selected, "far_lod")
                if selected.far_lod:
                    box.prop(selected, "bend_error_percent")
                    box.label(text="Of part length · may go below target")
                box.prop(selected, "outer_shell")
                if selected.outer_shell:
                    box.label(text="Experimental · opaque exteriors only")
                    box.label(text="Can leave open backs")
                basis = "LOD0" if entry.from_lod0 else f"LOD{level - 1}"
                box.label(text=f"Budget basis: {basis}")
                previous = _level_object(entry, level - 1)
                details = None
                try:
                    details = _level_details(entry, selected)
                    requested = details["target_triangles"]
                    label = "Approx. next target" if details["modifiers"] else "Next target"
                    box.label(text=f"{label}: {requested:,} tri (before guards)")
                    box.label(text=f"{selected.remaining_percent:.3g}% × {details['basis_triangles']:,} tri ({basis})")
                    box.label(text=f"Input: LOD{level - 1}, {details['input_triangles']:,} tri")
                    if details["actual_triangles"] is not None:
                        box.separator()
                        box.label(text=f"Current mesh: {details['actual_triangles']:,} tri")
                        box.label(text=f"Actual: {details['actual_lod0_percent']:.2f}% of LOD0")
                        box.label(text=f"Actual: {details['actual_previous_percent']:.2f}% of LOD{level - 1}")
                    if details["modifiers"]:
                        box.label(text="Editable counts; evaluated counts on confirmation")
                    elif requested > details["input_triangles"]:
                        box.label(text="Above input: no upsampling / restored detail", icon="ERROR")
                except generation.GenerationError as error:
                    box.label(text=str(error), icon="ERROR")
                if root:
                    row = box.row()
                    row.enabled = bool(previous and target and materials.KEY not in target.data
                                       and not needs_preview and selected.remaining_percent > 0)
                    operator = row.operator("lodgen.rebuild", text=f"Rebuild Selected LOD{level}…", icon="FILE_REFRESH")
                    operator.use_selected = True
                    box.label(text="Only this level · confirm to replace")
                else:
                    box.label(text="Planned · applied when creating the set")
                report = details["report"] if details else {}
                if type(report.get("requested_triangles")) is int and type(report.get("actual_triangles")) is int:
                    box.separator()
                    box.label(text=f"Last target: {report['requested_triangles']:,} tri")
                    box.label(text=f"Last result: {report['actual_triangles']:,} tri")
                    if type(report.get("section_triangles_saved")) is int and report["section_triangles_saved"]:
                        box.label(text=f"Shape pass: −{report['section_triangles_saved']:,} tri")
                        if report.get("section_parts"):
                            box.label(text=f"Regular sections: {report['section_parts']} parts")
                        if report.get("panel_joints"):
                            box.label(text=f"Panel joints merged: {report['panel_joints']}")
                        if report.get("sphere_boxes"):
                            box.label(text=f"Spheres to boxes: {report['sphere_boxes']}")
                    if type(report.get("bend_triangles_saved")) is int and report["bend_triangles_saved"]:
                        box.label(text=f"Bend pass: −{report['bend_triangles_saved']:,} tri")
                    if type(report.get("shell_triangles_saved")) is int and report["shell_triangles_saved"]:
                        box.label(text=f"Outer Shell: −{report['shell_triangles_saved']:,} tri")
                        loss = report.get("shell_coverage_loss")
                        if type(loss) in (float, int):
                            box.label(text=f"Sampled coverage loss: {loss:.2%}")
                    elif report.get("shell_skipped"):
                        box.label(text="Outer Shell skipped · regular pass")
                    if report.get("input_triangles") == report["actual_triangles"]:
                        box.label(text="No reduction on last build", icon="INFO")
                    if report.get("limited"):
                        warning = box.column(align=True)
                        warning.alert = True
                        for line in textwrap.wrap(report.get("reason") or "Budget limited by protection", width=32):
                            warning.label(text=line)
                else:
                    box.label(text="Protection may keep extra triangles")
            elif selected and selected.level == 0:
                box.label(text="LOD0 · 100% snapshot", icon="LOCKED")
                box.label(text="No reduction or rebuild on this level")
                box.label(text="Editing Source does not refresh LOD0")
            else:
                box.label(text="Source · original object", icon="LOCKED")
                box.label(text="Creation and rebuild never replace it")
            if selected:
                _draw_materials(layout, selected, target or (source if selected.level == -1 else None),
                                root is not None, needs_preview)
            if selected and selected.level != 0:
                box = layout.box()
                box.label(text="Reduction recipe · shared by this source")
                box.prop(entry, "profile")
                box.prop(entry, "surface_transfer")
                if entry.profile == "HARD_SURFACE":
                    box.prop(entry, "planar_angle")
                if entry.profile != "GENERAL" or selected.far_lod or selected.outer_shell or selected.sections != "OFF":
                    box.prop(entry, "bounds_error_percent")
                previous = _level_object(entry, selected.level - 1) if selected.level > 0 else None
                box.prop_search(entry, "protected_group", previous or source, "vertex_groups")
                box.label(text="Protection group: 1 = fixed, 0 = free")
                box.label(text="Settings alone never rebuild a mesh")
        layout.operator("lodgen.generate_lods", icon="MOD_DECIM")
        layout.label(text="Create only — existing sets are kept", icon="LOCKED")


classes = (
    LODGenLevel,
    LODGenObject,
    LODGenProperties,
    LODGEN_UL_ObjectList,
    LODGEN_UL_LevelList,
    LODGEN_OT_RefreshLevels,
    LODGEN_OT_AddSelected,
    LODGEN_OT_RemoveSelected,
    LODGEN_OT_GenerateLODs,
    LODGEN_OT_Preview,
    LODGEN_OT_DeleteLevel,
    LODGEN_OT_Rebuild,
    LODGEN_OT_Materials,
    LODGEN_PT_MainPanel,
)


@persistent
def _load_levels(_):
    with _quiet_updates():
        for scene in bpy.data.scenes:
            if not scene.library and not scene.override_library:
                props = scene.lodgen_props
                # Older files may have saved four planned rows but no explicit
                # count because four was then the RNA default. Keep those plans.
                if not props.is_property_set("iterations"):
                    planned = max((len(e.levels) - 1 for e in props.objects if e.object_ref and not _root(e)), default=0)
                    if props.iterations < planned <= generation.MAX_LEVELS:
                        props.iterations = planned
                for entry in props.objects:
                    _sync_levels(entry)


def _initialize_levels():
    if not hasattr(bpy.types.Scene, "lodgen_props"):
        return None
    # addon_utils.enable() runs register() with restricted bpy.data/context.
    # Populate UI rows only after Blender has restored access to the scenes.
    if not hasattr(bpy.data, "scenes"):
        return 0.1
    _load_levels(None)
    return None


def register():
    if hasattr(bpy.types.Scene, "lodgen_props") or hasattr(bpy.types.Scene, "lodgen_list_index"):
        raise RuntimeError(
            "LODGen is already enabled; disable the existing installation before enabling this fork"
        )
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.lodgen_props = PointerProperty(type=LODGenProperties)
    bpy.types.Scene.lodgen_list_index = IntProperty(default=0, min=0, update=_source_index_changed)
    bpy.app.handlers.load_post.append(_load_levels)
    if hasattr(bpy.data, "scenes"):
        _initialize_levels()
    else:
        bpy.app.timers.register(_initialize_levels, first_interval=0.0)


def unregister():
    if bpy.app.timers.is_registered(_initialize_levels):
        bpy.app.timers.unregister(_initialize_levels)
    bpy.app.handlers.load_post.remove(_load_levels)
    del bpy.types.Scene.lodgen_list_index
    del bpy.types.Scene.lodgen_props
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
