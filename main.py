import json
import math

import bpy
from bpy.props import BoolProperty, CollectionProperty, EnumProperty, FloatProperty, IntProperty, PointerProperty, StringProperty
from bpy.types import Operator, Panel, PropertyGroup, UIList

from . import generation
from . import rebuild as rebuilding
from . import simplify


class LODGenObject(PropertyGroup):
    object_ref: PointerProperty(name="Object", type=bpy.types.Object)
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


def _entry_settings(entry):
    if entry is None:
        return simplify.Settings()
    return simplify.Settings(
        entry.profile, entry.protected_group, entry.planar_angle, entry.bounds_error_percent / 100,
        entry.surface_transfer,
    )


class LODGenProperties(PropertyGroup):
    objects: CollectionProperty(type=LODGenObject)
    decimation_scale: FloatProperty(
        name="Ratio to Previous",
        description="Remaining triangles relative to the previous level: 0.5 gives 100%, 50%, 25%, 12.5%",
        default=0.5,
        min=0.01,
        max=1.0,
    )
    iterations: IntProperty(
        name="Levels (Including LOD0)",
        description="Create this many editable snapshots; existing sets are never overwritten",
        default=3,
        min=1,
        max=generation.MAX_LEVELS,
    )
    rebuild_level: IntProperty(
        name="Target LOD", default=1, min=1, max=generation.MAX_LEVELS - 1,
        description="Only this derived level will be replaced; LOD0 is protected",
    )
    rebuild_ratio: FloatProperty(
        name="Rebuild Ratio", default=0.5, min=0.01, max=1.0,
        description="Remaining triangles relative to the previous level, including its hand edits",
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


class LODGEN_UL_ObjectList(UIList):
    def draw_item(self, context, layout, data, item, icon,
                  active_data, active_propname, index):
        obj = item.object_ref
        layout.label(text=obj.name if obj else "<missing>", icon="MESH_DATA")
        layout.prop(item, "profile", text="")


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
                context.scene.lodgen_list_index = len(props.objects) - 1
                added += 1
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
        try:
            results = generation.generate(
                context,
                [item.object_ref for item in props.objects],
                ratio=props.decimation_scale,
                count=props.iterations,
                settings_by_source={
                    item.object_ref: _entry_settings(item) for item in props.objects
                    if item.object_ref is not None
                },
            )
        except generation.GenerationError as error:
            self.report({"WARNING"}, str(error))
            return {"CANCELLED"}
        except Exception as error:
            self.report({"ERROR"}, f"Generation failed; new data rolled back: {error}")
            return {"CANCELLED"}
        self.report({"INFO"}, f"Created {len(results)} LOD set(s); use Preview to inspect them")
        limited = [
            obj for _, _, levels in results for obj in levels[1:]
            if json.loads(obj[generation.REDUCTION_KEY])["limited"]
        ]
        if limited:
            self.report({"WARNING"}, f"{len(limited)} level(s) kept extra triangles for protection or minimum mesh size")
        if any(
            json.loads(obj[generation.REDUCTION_KEY]).get("appearance_unhandled")
            for _, _, levels in results for obj in levels[1:]
        ):
            self.report({"WARNING"}, "Some shader inputs are not reprojected; inspect the reduction metadata")
        return {"FINISHED"}


class LODGEN_OT_Preview(Operator):
    bl_idname = "lodgen.preview"
    bl_label = "Preview LOD"
    bl_description = "Show and select this level in the active view layer; render visibility is unchanged"
    bl_options = {"REGISTER", "UNDO"}

    level: IntProperty(default=-1, min=-1, max=generation.MAX_LEVELS - 1)

    @classmethod
    def poll(cls, context):
        return context.mode == "OBJECT" and _active_source(context) is not None

    def execute(self, context):
        try:
            generation.preview(context, _active_source(context), self.level)
        except generation.GenerationError as error:
            self.report({"WARNING"}, str(error))
            return {"CANCELLED"}
        return {"FINISHED"}


class LODGEN_OT_Rebuild(Operator):
    bl_idname = "lodgen.rebuild"
    bl_label = "Rebuild One LOD"
    bl_description = "Confirm replacement of one level from the previous LOD; all other levels stay untouched"
    # No last-operation adjustment panel: every replacement needs a fresh token.
    bl_options = {"UNDO"}

    level: IntProperty(default=1, min=1, max=generation.MAX_LEVELS - 1)
    ratio: FloatProperty(default=0.5, min=0.01, max=1.0)
    confirm_replace: BoolProperty(
        name="Discard mesh edits on this LOD",
        default=False, options={"SKIP_SAVE"},
    )
    request_token: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    source_label: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    target_label: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    current_triangles: IntProperty(options={"HIDDEN", "SKIP_SAVE"})
    input_triangles: IntProperty(options={"HIDDEN", "SKIP_SAVE"})
    recipe_label: StringProperty(options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def poll(cls, context):
        return context.mode == "OBJECT" and _active_source(context) is not None

    def invoke(self, context, event):
        self.confirm_replace = False
        self.request_token = ""
        try:
            plan = rebuilding.prepare(
                context, _active_source(context), self.level, self.ratio,
                settings=_entry_settings(_active_entry(context)),
            )
        except generation.GenerationError as error:
            self.report({"WARNING"}, str(error))
            return {"CANCELLED"}
        self.request_token = plan.token
        self.source_label = plan.source_name
        self.target_label = plan.target_name
        self.current_triangles = plan.current_triangles
        self.input_triangles = plan.input_triangles
        self.recipe_label = plan.recipe
        return context.window_manager.invoke_props_dialog(self, width=460)

    def draw(self, context):
        layout = self.layout
        layout.label(text=f"Source entry: {self.source_label}")
        layout.label(text=f"Replace: {self.target_label} ({self.current_triangles:,} tri)")
        layout.label(text=f"Input: LOD{self.level - 1}, {self.input_triangles:,} tri")
        recipe = json.loads(self.recipe_label) if self.recipe_label else {}
        layout.label(text=f"Profile: {recipe.get('profile', 'GENERAL')}")
        if recipe.get("protected_group"):
            layout.label(text=f"Fixed vertices: {recipe['protected_group']}")
        layout.label(text=f"Ratio: {self.ratio:.1%} — target about {int(self.input_triangles * self.ratio):,} tri")
        layout.label(text="Protection can keep more triangles than the target.")
        layout.label(text="Source, LOD0 and other levels will not be rebuilt.")
        layout.label(text="Selected mesh edits, UVs and normals will be replaced.", icon="ERROR")
        layout.prop(self, "confirm_replace")

    def execute(self, context):
        try:
            result = rebuilding.rebuild(
                context, _active_source(context), self.level, self.ratio,
                confirmed=self.confirm_replace, token=self.request_token,
                settings=_entry_settings(_active_entry(context)),
            )
        except generation.GenerationError as error:
            self.report({"WARNING"}, str(error))
            return {"CANCELLED"}
        except Exception as error:
            self.report({"ERROR"}, f"Rebuild failed; target mesh restored: {error}")
            return {"CANCELLED"}
        self.report({"INFO"}, f"Rebuilt {result.target_name}: {result.triangles:,} triangles; other levels kept")
        if result.limited:
            self.report(
                {"WARNING"},
                f"Requested {result.requested_triangles:,} tri; kept {result.triangles:,}: {result.reason}",
            )
        if result.appearance_warning:
            self.report({"WARNING"}, result.appearance_warning)
        if result.cleanup_warning:
            self.report({"WARNING"}, f"Rebuild succeeded, but old-mesh cleanup reported: {result.cleanup_warning}")
        elif result.retained_previous_mesh:
            self.report({"INFO"}, "Previous mesh retained: shared, pinned, asset, or unverified ownership")
        return {"FINISHED"}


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
        row.template_list("LODGEN_UL_ObjectList", "", props, "objects", context.scene, "lodgen_list_index")
        column = row.column(align=True)
        column.operator("lodgen.add_selected", icon="ADD", text="")
        column.operator("lodgen.remove_selected", icon="REMOVE", text="")
        entry = _active_entry(context)
        source = entry.object_ref if entry else None
        if entry and source:
            box = layout.box()
            box.label(text="Recipe for this source entry")
            box.prop(entry, "profile")
            box.prop(entry, "surface_transfer")
            if entry.profile == "HARD_SURFACE":
                box.prop(entry, "planar_angle")
            if entry.profile != "GENERAL":
                box.prop(entry, "bounds_error_percent")
            box.prop_search(entry, "protected_group", source, "vertex_groups")
            box.label(text="Protection weights: 1 = fixed, 0 = free")
            box.label(text="Applies to creation / next confirmed rebuild")
        layout.prop(props, "decimation_scale")
        layout.prop(props, "iterations")
        layout.operator("lodgen.generate_lods", icon="MOD_DECIM")
        layout.label(text="Create only — existing levels are kept", icon="LOCKED")
        roots = generation.source_sets(context.scene, source) if source else []
        if len(roots) == 1:
            box = layout.box()
            box.label(text="Preview (creation counts)")
            box.operator("lodgen.preview", text="Source").level = -1
            counts = roots[0].get(generation.TRIANGLES_KEY, [])
            grid = box.grid_flow(columns=2, align=True)
            for level, count in enumerate(counts):
                grid.operator("lodgen.preview", text=f"LOD{level}: {count:,} tri").level = level
            if len(counts) > 1:
                box = layout.box()
                box.label(text="Rebuild one derived level")
                box.prop(props, "rebuild_level")
                box.prop(props, "rebuild_ratio")
                inputs = [
                    obj for obj in roots[0].all_objects
                    if obj.get(generation.SET_KEY) == roots[0].get(generation.SET_KEY)
                    and obj.get(generation.LEVEL_KEY) == props.rebuild_level - 1
                ]
                if entry and len(inputs) == 1:
                    box.prop_search(entry, "protected_group", inputs[0], "vertex_groups", text="Input Protect Group")
                row = box.row()
                row.enabled = 1 <= props.rebuild_level < len(counts)
                operator = row.operator("lodgen.rebuild", text=f"Rebuild LOD{props.rebuild_level}…", icon="FILE_REFRESH")
                operator.level = props.rebuild_level
                operator.ratio = props.rebuild_ratio
                box.label(text="Input: previous LOD; confirmation required")


classes = (
    LODGenObject,
    LODGenProperties,
    LODGEN_UL_ObjectList,
    LODGEN_OT_AddSelected,
    LODGEN_OT_RemoveSelected,
    LODGEN_OT_GenerateLODs,
    LODGEN_OT_Preview,
    LODGEN_OT_Rebuild,
    LODGEN_PT_MainPanel,
)


def register():
    if hasattr(bpy.types.Scene, "lodgen_props") or hasattr(bpy.types.Scene, "lodgen_list_index"):
        raise RuntimeError(
            "LODGen is already enabled; disable the existing installation before enabling this fork"
        )
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.lodgen_props = PointerProperty(type=LODGenProperties)
    bpy.types.Scene.lodgen_list_index = IntProperty(default=0, min=0)


def unregister():
    del bpy.types.Scene.lodgen_list_index
    del bpy.types.Scene.lodgen_props
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
