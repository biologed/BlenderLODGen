"""Synthetic scenes only. Imported while the actual installer ZIP is on sys.path."""

import unittest
from unittest import mock

import bpy
from mathutils import Euler

from lod_gen import generation as core
from lod_gen import main as addon_ui


def inventory():
    return {
        kind: {(item.as_pointer(), item.name) for item in getattr(bpy.data, kind)}
        for kind in ("objects", "meshes", "collections")
    }


def mesh_record(mesh):
    return (
        tuple(tuple(vertex.co) for vertex in mesh.vertices),
        tuple(tuple(polygon.vertices) for polygon in mesh.polygons),
        tuple(polygon.material_index for polygon in mesh.polygons),
        tuple((uv.name, tuple(tuple(item.uv) for item in uv.data)) for uv in mesh.uv_layers),
        mesh.uv_layers.active.name if mesh.uv_layers.active else None,
        tuple(uv.name for uv in mesh.uv_layers if uv.active_render),
        tuple(tuple(normal.vector) for normal in mesh.corner_normals),
        tuple(tuple((group.group, group.weight) for group in vertex.groups) for vertex in mesh.vertices),
        tuple((attribute.name, attribute.domain, attribute.data_type) for attribute in mesh.attributes),
    )


def context_record():
    return (
        bpy.context.mode,
        bpy.context.view_layer.objects.active,
        frozenset(bpy.context.selected_objects),
    )


def source_record(source):
    return (
        mesh_record(source.data),
        source.data,
        source.parent,
        tuple(tuple(row) for row in source.matrix_world),
        source.hide_get(),
        source.hide_render,
        tuple(source.users_collection),
        tuple((slot.link, slot.material) for slot in source.material_slots),
    )


class SceneTestCase(unittest.TestCase):
    def setUp(self):
        self.assertTrue(bpy.app.background)
        if bpy.context.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        bpy.context.scene.lodgen_props.objects.clear()
        for scene in list(bpy.data.scenes):
            if scene != bpy.context.scene:
                bpy.data.scenes.remove(scene)
        for obj in list(bpy.data.objects):
            bpy.data.objects.remove(obj, do_unlink=True)
        for collection in list(bpy.data.collections):
            bpy.data.collections.remove(collection)
        for mesh in list(bpy.data.meshes):
            bpy.data.meshes.remove(mesh)
        for material in list(bpy.data.materials):
            bpy.data.materials.remove(material)
        for layer in list(bpy.context.scene.view_layers)[1:]:
            bpy.context.scene.view_layers.remove(layer)

    def tearDown(self):
        if bpy.context.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")

    def sphere(self, name="Source", subdivisions=3):
        bpy.ops.mesh.primitive_ico_sphere_add(subdivisions=subdivisions)
        obj = bpy.context.object
        obj.name = name
        return obj

    def generate(self, source, count=3, ratio=0.5):
        return core.generate(bpy.context, [source], count=count, ratio=ratio)[0]

    def assertMatrixEqual(self, first, second):
        for row_a, row_b in zip(first, second):
            for a, b in zip(row_a, row_b):
                self.assertAlmostEqual(a, b, places=5)


class GenerationTests(SceneTestCase):
    def test_constant_ratio_to_previous_level(self):
        source = self.sphere(subdivisions=5)
        _, root, levels = self.generate(source, count=6)
        counts = [core.triangle_count(obj.data) for obj in levels]
        self.assertEqual(counts, [5120, 2560, 1280, 640, 320, 160])
        self.assertEqual(list(root[core.TRIANGLES_KEY]), counts)
        self.assertIs(root[core.SOURCE_KEY], source)
        self.assertEqual(len({obj.data.as_pointer() for obj in levels}), 6)
        self.assertTrue(all(obj.data is not source.data for obj in levels))

    def test_parent_rotation_delta_and_negative_scale_preserved(self):
        source = self.sphere()
        parent = bpy.data.objects.new("Parent", None)
        bpy.context.scene.collection.objects.link(parent)
        parent.location = (7, -3, 5)
        parent.rotation_euler = (0.3, 0.1, 0.5)
        parent.scale = (1.5, 0.7, 2)
        source.parent = parent
        source.matrix_parent_inverse = Euler((0.2, 0.1, 0.4)).to_matrix().to_4x4()
        source.location = (11, -7, 3)
        source.rotation_mode = "QUATERNION"
        source.rotation_quaternion = Euler((0.4, 0.2, 0.8)).to_quaternion()
        source.scale = (-2, 0.5, 1.3)
        source.delta_location = (0.25, 0.5, -0.75)
        source.delta_rotation_quaternion = Euler((0.1, 0.2, 0.3)).to_quaternion()
        source.delta_scale = (1.1, 0.9, 1)
        bpy.context.view_layer.update()
        before = source_record(source)
        _, _, levels = self.generate(source)
        self.assertEqual(before, source_record(source))
        for obj in levels:
            self.assertMatrixEqual(obj.matrix_world, source.matrix_world)
            self.assertIs(obj.parent, parent)
            self.assertEqual(obj.rotation_mode, "QUATERNION")
            self.assertMatrixEqual(obj.matrix_parent_inverse, source.matrix_parent_inverse)

    def test_uv_normals_colors_groups_and_object_material_override(self):
        bpy.ops.mesh.primitive_uv_sphere_add(segments=16, ring_count=8)
        source = bpy.context.object
        mesh = source.data
        for name in ("PierUV", "ArchiveUV"):
            uv = mesh.uv_layers.new(name=name)
            uv.data.foreach_set("uv", [
                component for index in range(len(mesh.loops))
                for component in ((index % 19) / 18, (index % 23) / 22)
            ])
        attribute = mesh.attributes.new(name="AuthorId", type="INT", domain="FACE")
        attribute.data.foreach_set("value", list(range(len(mesh.polygons))))
        colors = mesh.color_attributes.new(name="Tint", type="FLOAT_COLOR", domain="CORNER")
        colors.data.foreach_set("color", [0.2, 0.4, 0.6, 1] * len(mesh.loops))
        for polygon in mesh.polygons:
            polygon.use_smooth = True
        mesh.normals_split_custom_set([(0, 0, 1)] * len(mesh.loops))
        source.vertex_groups.new(name="Pin").add(list(range(len(mesh.vertices))), 0.7, "REPLACE")
        first = bpy.data.materials.new("MeshMaterial")
        second = bpy.data.materials.new("ObjectOverride")
        mesh.materials.append(first)
        source.material_slots[0].link = "OBJECT"
        source.material_slots[0].material = second
        bpy.context.view_layer.update()
        before = source_record(source)
        _, _, levels = self.generate(source)
        self.assertEqual(before, source_record(source))
        self.assertEqual(mesh_record(levels[0].data), mesh_record(mesh))
        for obj in levels:
            self.assertEqual({uv.name for uv in obj.data.uv_layers}, {"UVMap", "PierUV", "ArchiveUV"})
            self.assertTrue(obj.data.has_custom_normals)
            self.assertIn("AuthorId", obj.data.attributes)
            self.assertIn("Tint", obj.data.color_attributes)
            self.assertEqual([group.name for group in obj.vertex_groups], ["Pin"])
            self.assertIs(obj.material_slots[0].material, second)
        self.assertEqual(
            [item.value for item in levels[0].data.attributes["AuthorId"].data],
            [item.value for item in mesh.attributes["AuthorId"].data],
        )
        self.assertEqual(
            [tuple(item.color) for item in levels[0].data.color_attributes["Tint"].data],
            [tuple(item.color) for item in mesh.color_attributes["Tint"].data],
        )

    def test_name_collisions_do_not_adopt_or_delete_foreign_data(self):
        first = self.sphere("Bolt")
        second = self.sphere("Bolt.001")
        unrelated = bpy.data.collections.new("LODGen — Bolt")
        bpy.context.scene.collection.children.link(unrelated)
        also = bpy.data.collections.new("Bolt")
        bpy.context.scene.collection.children.link(also)
        sentinel = bpy.data.objects.new("UserAuthored", None)
        unrelated.objects.link(sentinel)
        also.objects.link(sentinel)
        results = core.generate(bpy.context, [first, second])
        self.assertEqual(len(results), 2)
        self.assertNotEqual(results[0][1][core.SET_KEY], results[1][1][core.SET_KEY])
        self.assertEqual(sum(len(result[2]) for result in results), 6)
        self.assertIs(bpy.data.objects.get("UserAuthored"), sentinel)
        self.assertEqual(set(sentinel.users_collection), {unrelated, also})
        self.assertIsNot(results[0][1], unrelated)

    def test_existing_manually_edited_set_is_not_replaced_even_after_rename(self):
        source = self.sphere()
        _, root, levels = self.generate(source)
        levels[1].data.vertices[0].co.x += 0.25
        source.name = "RenamedSource"
        before = inventory(), mesh_record(levels[1].data), context_record()
        with self.assertRaisesRegex(core.GenerationError, "never overwritten"):
            self.generate(source)
        self.assertEqual(before, (inventory(), mesh_record(levels[1].data), context_record()))
        self.assertIs(core.source_sets(bpy.context.scene, source)[0], root)

    def test_entire_batch_is_preflighted(self):
        source = self.sphere()
        non_mesh = bpy.data.objects.new("NotMesh", None)
        bpy.context.scene.collection.objects.link(non_mesh)
        before = inventory(), source_record(source), context_record()
        with self.assertRaises(core.GenerationError):
            core.generate(bpy.context, [source, non_mesh])
        self.assertEqual(before, (inventory(), source_record(source), context_record()))

    def test_existing_source_blocks_entire_mixed_batch(self):
        existing = self.sphere("Existing")
        self.generate(existing)
        new = self.sphere("New")
        before = inventory(), source_record(new), context_record()
        with self.assertRaises(core.GenerationError):
            core.generate(bpy.context, [new, existing])
        self.assertEqual(before, (inventory(), source_record(new), context_record()))
        self.assertEqual(core.source_sets(bpy.context.scene, new), [])

    def test_exception_after_allocating_second_source_rolls_back_whole_batch(self):
        first = self.sphere("First")
        second = self.sphere("Second")
        before = inventory(), source_record(first), source_record(second), context_record()
        original = core._evaluated_mesh
        calls = 0

        def fail_after_allocation(context, obj, staging):
            nonlocal calls
            mesh = original(context, obj, staging)
            calls += 1
            if calls == 4:
                raise RuntimeError("Injected after allocating second source")
            return mesh

        with mock.patch.object(core, "_evaluated_mesh", side_effect=fail_after_allocation):
            with self.assertRaisesRegex(RuntimeError, "Injected"):
                core.generate(bpy.context, [first, second])
        self.assertEqual(before, (inventory(), source_record(first), source_record(second), context_record()))

    def test_no_temporary_meshes_and_no_generation_context_or_visibility_changes(self):
        source = self.sphere()
        before = context_record(), source_record(source)
        initial_meshes = len(bpy.data.meshes)
        _, _, levels = self.generate(source, count=4)
        self.assertEqual(len(bpy.data.meshes), initial_meshes + 4)
        self.assertTrue(all(mesh.users > 0 for mesh in bpy.data.meshes))
        self.assertEqual(before, (context_record(), source_record(source)))
        self.assertTrue(all(obj.hide_get() and obj.hide_render for obj in levels))

    def test_shared_source_mesh_is_not_changed(self):
        source = self.sphere()
        other = source.copy()
        bpy.context.scene.collection.objects.link(other)
        shared = source.data
        before = mesh_record(shared), shared.users
        self.generate(source)
        self.assertEqual(before, (mesh_record(shared), shared.users))
        self.assertIs(other.data, shared)
        self.assertIs(source.data, shared)

    def test_source_fake_user_flags_do_not_pin_temporary_meshes(self):
        source = self.sphere()
        source.use_fake_user = True
        source.data.use_fake_user = True
        _, _, levels = self.generate(source)
        self.assertTrue(source.use_fake_user)
        self.assertTrue(source.data.use_fake_user)
        self.assertEqual(len(bpy.data.meshes), 1 + len(levels))
        self.assertTrue(all(not obj.data.use_fake_user for obj in levels))
        self.assertTrue(all(not obj.use_fake_user for obj in levels))

    def test_modifiers_baked_only_into_snapshot(self):
        bpy.ops.mesh.primitive_cube_add()
        source = bpy.context.object
        modifier = source.modifiers.new("Source subdivision", "SUBSURF")
        modifier.levels = 1
        before = source_record(source)
        _, _, levels = self.generate(source)
        self.assertEqual(before, source_record(source))
        self.assertEqual(len(source.modifiers), 1)
        self.assertGreater(core.triangle_count(levels[0].data), core.triangle_count(source.data))
        self.assertTrue(all(not obj.modifiers for obj in levels))

    def test_preview_is_view_layer_local_and_does_not_change_render_flags(self):
        source = self.sphere()
        second_layer = bpy.context.scene.view_layers.new("OtherLayer")
        _, root, levels = self.generate(source)
        foreign = bpy.data.objects.new("ForeignInRoot", None)
        root.objects.link(foreign)
        bpy.context.view_layer.update()
        original_render = source.hide_render
        core.preview(bpy.context, source, 1)
        self.assertTrue(source.hide_get())
        self.assertEqual([obj.hide_get() for obj in levels], [True, False, True])
        self.assertTrue(all(obj.hide_get(view_layer=second_layer) for obj in levels))
        self.assertFalse(source.hide_get(view_layer=second_layer))
        self.assertEqual(source.hide_render, original_render)
        self.assertTrue(all(obj.hide_render for obj in levels))
        self.assertFalse(foreign.hide_get())
        self.assertIs(bpy.context.view_layer.objects.active, levels[1])
        core.preview(bpy.context, source, -1)
        self.assertFalse(source.hide_get())
        self.assertTrue(all(obj.hide_get() for obj in levels))
        self.assertIs(bpy.context.view_layer.objects.active, source)

    def test_hidden_collection_preview_rejected_before_visibility_changes(self):
        source = self.sphere()
        _, root, levels = self.generate(source)
        root.hide_viewport = True
        before = context_record(), source.hide_get(), [obj.hide_get() for obj in levels]
        with self.assertRaises(core.GenerationError):
            core.preview(bpy.context, source, 1)
        self.assertEqual(before, (context_record(), source.hide_get(), [obj.hide_get() for obj in levels]))

    def test_edit_mode_rejected_without_switching_modes(self):
        source = self.sphere()
        bpy.ops.object.mode_set(mode="EDIT")
        before = inventory(), context_record()
        with self.assertRaises(core.GenerationError):
            self.generate(source)
        self.assertFalse(bpy.ops.lodgen.generate_lods.poll())
        self.assertEqual(before, (inventory(), context_record()))

    def test_invalid_budget_values_rejected(self):
        source = self.sphere()
        before = inventory()
        for ratio, count in [(0, 3), (-0.5, 3), (float("nan"), 3), (1.1, 3), (0.5, 0), (0.5, 9), (0.5, True)]:
            with self.subTest(ratio=ratio, count=count):
                with self.assertRaises(core.GenerationError):
                    self.generate(source, ratio=ratio, count=count)
                self.assertEqual(before, inventory())

    def test_shape_keys_rigs_nodes_constraints_and_animation_rejected(self):
        for kind in ("shape", "armature", "nodes", "constraint", "animation"):
            with self.subTest(kind=kind):
                source = self.sphere(kind)
                if kind == "shape":
                    source.shape_key_add(name="Basis")
                elif kind == "armature":
                    source.modifiers.new("Rig", "ARMATURE")
                elif kind == "nodes":
                    source.modifiers.new("Nodes", "NODES")
                elif kind == "constraint":
                    source.constraints.new("COPY_LOCATION")
                else:
                    source.keyframe_insert(data_path="location", frame=1)
                before = inventory()
                with self.assertRaises(core.GenerationError):
                    self.generate(source)
                self.assertEqual(before, inventory())

    def test_non_finite_evaluated_geometry_rolls_back(self):
        source = self.sphere()
        source.data.vertices[0].co.x = float("nan")
        before = inventory()
        with self.assertRaisesRegex(core.GenerationError, "non-finite"):
            self.generate(source)
        self.assertEqual(before, inventory())

    def test_empty_evaluated_geometry_rolls_back(self):
        source = self.sphere()
        group = source.vertex_groups.new(name="Empty")
        modifier = source.modifiers.new("Hide all vertices", "MASK")
        modifier.vertex_group = group.name
        before = inventory(), context_record(), source_record(source)
        with self.assertRaisesRegex(core.GenerationError, "became empty"):
            self.generate(source)
        self.assertEqual(before, (inventory(), context_record(), source_record(source)))

    def test_duplicate_input_and_operator_integration(self):
        source = self.sphere()
        self.assertEqual(bpy.ops.lodgen.add_selected(), {"FINISHED"})
        self.assertEqual(bpy.ops.lodgen.add_selected(), {"FINISHED"})
        self.assertEqual(len(bpy.context.scene.lodgen_props.objects), 1)
        self.assertEqual(bpy.ops.lodgen.generate_lods(), {"FINISHED"})
        self.assertEqual(bpy.ops.lodgen.preview(level=1), {"FINISHED"})
        self.assertEqual(bpy.ops.lodgen.generate_lods(), {"CANCELLED"})
        self.assertEqual(bpy.ops.lodgen.preview(level=-1), {"FINISHED"})
        self.assertEqual(bpy.ops.lodgen.remove_selected(), {"FINISHED"})
        self.assertEqual(len(bpy.context.scene.lodgen_props.objects), 0)
        other = self.sphere("DuplicateInput")
        self.assertEqual(len(core.generate(bpy.context, [other, other])), 1)
        self.assertFalse(source.hide_get())

    def test_registration_collision_rejected_before_changing_existing_properties(self):
        before = set(bpy.types.Scene.bl_rna.properties.keys())
        with self.assertRaisesRegex(RuntimeError, "already enabled"):
            addon_ui.register()
        self.assertEqual(before, set(bpy.types.Scene.bl_rna.properties.keys()))
        self.assertTrue(hasattr(bpy.types.Scene, "lodgen_props"))
