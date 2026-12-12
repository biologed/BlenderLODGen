import unittest
from unittest import mock

import bpy

from lod_gen import generation as g
from lod_gen import rebuild as r
from test_generation import SceneTestCase, context_record, inventory, mesh_record, source_record


class RebuildTests(SceneTestCase):
    def make_set(self, count=4):
        source = self.sphere(subdivisions=4)
        return self.generate(source, count=count)

    def replace(self, source, level=2, ratio=0.25, **kwargs):
        token = kwargs.pop("token", None)
        if token is None:
            token = r.prepare(bpy.context, source, level, ratio).token
        return r.rebuild(bpy.context, source, level, ratio, token=token, confirmed=True, **kwargs)

    def test_prepare_leaves_no_data_or_context_changes(self):
        source, root, levels = self.make_set()
        before = inventory(), context_record(), source_record(source), [source_record(obj) for obj in levels]
        plan = r.prepare(bpy.context, source, 2, 0.25)
        self.assertEqual(plan.input_triangles, 640)
        self.assertEqual(plan.current_triangles, 320)
        self.assertEqual(before, (inventory(), context_record(), source_record(source), [source_record(obj) for obj in levels]))
        self.assertEqual(plan.token, r.prepare(bpy.context, source, 2, 0.25).token)

    def test_only_selected_mesh_is_replaced(self):
        source, root, levels = self.make_set()
        target = levels[2]
        old_pointer = target.data.as_pointer()
        old_counts = list(root[g.TRIANGLES_KEY])
        target["artist_note"] = "Keep this object"
        peers = [source_record(obj) for obj in [source, levels[0], levels[1], levels[3]]]
        context_before = context_record()
        object_pointer = target.as_pointer()
        result = self.replace(source)
        self.assertEqual(result.triangles, 160)
        self.assertFalse(result.retained_previous_mesh)
        self.assertIs(levels[2], target)
        self.assertEqual(target.as_pointer(), object_pointer)
        self.assertNotEqual(target.data.as_pointer(), old_pointer)
        self.assertNotIn(old_pointer, {mesh.as_pointer() for mesh in bpy.data.meshes})
        self.assertEqual(target["artist_note"], "Keep this object")
        self.assertEqual(peers, [source_record(obj) for obj in [source, levels[0], levels[1], levels[3]]])
        self.assertEqual(context_before, context_record())
        old_counts[2] = 160
        self.assertEqual(list(root[g.TRIANGLES_KEY]), old_counts)
        self.assertEqual(target.data[g.MESH_SET_KEY], root[g.SET_KEY])
        self.assertEqual(len(bpy.data.meshes), 5)

    def test_previous_hand_edits_are_input_and_later_edits_are_kept(self):
        source, root, levels = self.make_set()
        levels[1].data.vertices[0].co.x += 0.375
        levels[3].data.vertices[0].co.y -= 0.5
        before = source_record(levels[1]), source_record(levels[3])
        self.replace(source, ratio=1.0)
        self.assertEqual(before, (source_record(levels[1]), source_record(levels[3])))
        self.assertEqual(mesh_record(levels[2].data), mesh_record(levels[1].data))

    def test_material_overrides_groups_and_corner_data_preserved(self):
        bpy.ops.mesh.primitive_uv_sphere_add(segments=16, ring_count=8)
        source = bpy.context.object
        mesh = source.data
        mesh.uv_layers.new(name="PierUV")
        colors = mesh.color_attributes.new(name="Tint", type="FLOAT_COLOR", domain="CORNER")
        colors.data.foreach_set("color", [0.2, 0.4, 0.6, 1] * len(mesh.loops))
        for polygon in mesh.polygons:
            polygon.use_smooth = True
        mesh.normals_split_custom_set([(0, 0, 1)] * len(mesh.loops))
        source.vertex_groups.new(name="Pin").add(list(range(len(mesh.vertices))), 0.7, "REPLACE")
        mesh.materials.append(bpy.data.materials.new("Default"))
        material = bpy.data.materials.new("Override")
        source.material_slots[0].link = "OBJECT"
        source.material_slots[0].material = material
        _, root, levels = self.generate(source)
        levels[2].color = (0.25, 0.5, 0.75, 1)
        before = source_record(levels[1])
        self.replace(source, ratio=1)
        self.assertEqual(before, source_record(levels[1]))
        self.assertEqual(mesh_record(levels[2].data), mesh_record(levels[1].data))
        self.assertIs(levels[2].material_slots[0].material, material)
        self.assertEqual(levels[2].material_slots[0].link, "OBJECT")
        self.assertEqual([group.name for group in levels[2].vertex_groups], ["Pin"])
        self.assertEqual(tuple(levels[2].color), (0.25, 0.5, 0.75, 1))

    def test_explicit_confirmation_and_token_required(self):
        source, root, levels = self.make_set()
        before = inventory(), source_record(levels[2])
        token = r.prepare(bpy.context, source, 2).token
        for kwargs in ({}, {"confirmed": True}, {"token": token}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(g.GenerationError):
                    r.rebuild(bpy.context, source, 2, **kwargs)
                self.assertEqual(before, (inventory(), source_record(levels[2])))

    def test_stale_target_geometry_uv_attribute_and_weights_are_rejected(self):
        source = self.sphere(subdivisions=3)
        source.vertex_groups.new(name="Pin").add(list(range(len(source.data.vertices))), 0.7, "REPLACE")
        _, root, levels = self.generate(source)
        target = levels[2]
        target.data.uv_layers.new(name="HandUV")
        target.data.attributes.new(name="Label", type="STRING", domain="FACE")
        for name in ("ColorA", "ColorB"):
            target.data.color_attributes.new(name=name, type="FLOAT_COLOR", domain="CORNER")
        target.data.color_attributes.render_color_index = 0
        edits = [
            lambda: setattr(target.data.vertices[0].co, "x", target.data.vertices[0].co.x + 0.125),
            lambda: setattr(target.data.uv_layers["HandUV"].data[0].uv, "x", 0.25),
            lambda: setattr(
                target.data.attributes["Label"].data[0], "value",
                b"edited" if isinstance(target.data.attributes["Label"].data[0].value, bytes) else "edited",
            ),
            lambda: target.vertex_groups["Pin"].add([0], 0.9, "REPLACE"),
            lambda: setattr(target.data.color_attributes, "render_color_index", 1),
        ]
        for edit in edits:
            token = r.prepare(bpy.context, source, 2).token
            edit()
            before = inventory(), source_record(target)
            with self.assertRaisesRegex(g.GenerationError, "stale"):
                r.rebuild(bpy.context, source, 2, confirmed=True, token=token)
            self.assertEqual(before, (inventory(), source_record(target)))

    def test_changed_previous_level_or_ratio_invalidates_confirmation(self):
        source, root, levels = self.make_set()
        token = r.prepare(bpy.context, source, 2, 0.5).token
        levels[1].data.vertices[0].co.z += 0.125
        before = inventory(), source_record(levels[2])
        with self.assertRaisesRegex(g.GenerationError, "stale"):
            r.rebuild(bpy.context, source, 2, 0.5, confirmed=True, token=token)
        token = r.prepare(bpy.context, source, 2, 0.5).token
        with self.assertRaisesRegex(g.GenerationError, "stale"):
            r.rebuild(bpy.context, source, 2, 0.25, confirmed=True, token=token)
        self.assertEqual(before, (inventory(), source_record(levels[2])))

    def test_bulk_fingerprint_checks_booleans_smoothing_and_nonfinite_attributes(self):
        source, _, levels = self.make_set()
        mesh = levels[2].data
        mask = mesh.attributes.new(name="ArtistMask", type="BOOLEAN", domain="CORNER")
        token = r.prepare(bpy.context, source, 2).token
        mask.data[-1].value = True
        with self.assertRaisesRegex(g.GenerationError, "stale"):
            r.rebuild(bpy.context, source, 2, confirmed=True, token=token)
        token = r.prepare(bpy.context, source, 2).token
        mesh.polygons[-1].use_smooth = not mesh.polygons[-1].use_smooth
        with self.assertRaisesRegex(g.GenerationError, "stale"):
            r.rebuild(bpy.context, source, 2, confirmed=True, token=token)
        values = mesh.attributes.new(name="HandPaint", type="FLOAT", domain="CORNER")
        values.data[-1].value = float("nan")
        with self.assertRaisesRegex(g.GenerationError, "non-finite"):
            r.prepare(bpy.context, source, 2)
        self.assertIs(levels[2].data, mesh)

    def test_hidden_input_modifiers_are_evaluated_without_unhiding(self):
        source, root, levels = self.make_set()
        previous = levels[1]
        previous.hide_viewport = True
        modifier = previous.modifiers.new("Hand subdivision", "SUBSURF")
        modifier.levels = 1
        before = source_record(previous), previous.hide_viewport
        result = self.replace(source, ratio=0.5)
        self.assertGreater(result.triangles, 320)
        self.assertEqual(before, (source_record(previous), previous.hide_viewport))
        self.assertEqual(len(previous.modifiers), 1)

    def test_subsurf_uv_input_and_settings_still_invalidate_confirmation(self):
        source, root, levels = self.make_set()
        previous = levels[1]
        modifier = previous.modifiers.new("Hand subdivision", "SUBSURF")
        modifier.levels = 1
        token = r.prepare(bpy.context, source, 2).token
        self.assertEqual(token, r.prepare(bpy.context, source, 2).token)
        previous.data.uv_layers.active.data[0].uv.x += 0.125
        with self.assertRaisesRegex(g.GenerationError, "stale"):
            r.rebuild(bpy.context, source, 2, confirmed=True, token=token)
        token = r.prepare(bpy.context, source, 2).token
        modifier.uv_smooth = "NONE"
        with self.assertRaisesRegex(g.GenerationError, "stale"):
            r.rebuild(bpy.context, source, 2, confirmed=True, token=token)

    def test_shared_mesh_is_preserved_for_its_other_user(self):
        source, root, levels = self.make_set()
        old_mesh = levels[2].data
        other = bpy.data.objects.new("OtherUser", old_mesh)
        bpy.context.scene.collection.objects.link(other)
        before = mesh_record(old_mesh)
        result = self.replace(source)
        self.assertTrue(result.retained_previous_mesh)
        self.assertIs(other.data, old_mesh)
        self.assertEqual(before, mesh_record(old_mesh))
        self.assertIsNot(levels[2].data, old_mesh)

    def test_shared_target_object_rejected(self):
        source, root, levels = self.make_set()
        foreign = bpy.data.collections.new("OtherCollection")
        bpy.context.scene.collection.children.link(foreign)
        foreign.objects.link(levels[2])
        before = inventory(), source_record(levels[2])
        with self.assertRaisesRegex(g.GenerationError, "shared"):
            r.prepare(bpy.context, source, 2)
        self.assertEqual(before, (inventory(), source_record(levels[2])))

    def test_shared_scene_and_instanced_root_rejected(self):
        source, root, levels = self.make_set()
        other_scene = bpy.data.scenes.new("OtherScene")
        other_scene.collection.children.link(root)
        before = inventory(), source_record(levels[2])
        with self.assertRaises(g.GenerationError):
            r.prepare(bpy.context, source, 2)
        self.assertEqual(before, (inventory(), source_record(levels[2])))
        other_scene.collection.children.unlink(root)
        instance = bpy.data.objects.new("Instance", None)
        instance.instance_type = "COLLECTION"
        instance.instance_collection = root
        bpy.context.scene.collection.objects.link(instance)
        before = inventory(), source_record(levels[2])
        with self.assertRaises(g.GenerationError):
            r.prepare(bpy.context, source, 2)
        self.assertEqual(before, (inventory(), source_record(levels[2])))

    def test_ambiguous_level_rejected_without_touching_foreign_objects(self):
        source, root, levels = self.make_set()
        duplicate = levels[2].copy()
        root.objects.link(duplicate)
        before = inventory(), source_record(levels[2])
        with self.assertRaisesRegex(g.GenerationError, "ambiguous"):
            r.prepare(bpy.context, source, 2)
        self.assertEqual(before, (inventory(), source_record(levels[2])))

    def test_mismatched_transforms_materials_groups_and_target_modifiers_rejected(self):
        source, root, levels = self.make_set()
        target = levels[2]
        changes = [
            (lambda: setattr(target.location, "x", 5), lambda: setattr(target.location, "x", 0)),
            (lambda: target.data.materials.append(bpy.data.materials.new("Different")), lambda: target.data.materials.clear()),
            (lambda: target.vertex_groups.new(name="Different"), lambda: target.vertex_groups.clear()),
            (lambda: target.modifiers.new("Target subdivision", "SUBSURF"), lambda: target.modifiers.clear()),
        ]
        for change, restore in changes:
            change()
            bpy.context.view_layer.update()
            before = inventory(), source_record(target)
            with self.assertRaises(g.GenerationError):
                r.prepare(bpy.context, source, 2)
            self.assertEqual(before, (inventory(), source_record(target)))
            restore()

    def test_lod0_invalid_level_and_edit_mode_rejected(self):
        source, root, levels = self.make_set()
        for level in (0, -1, 4, True):
            before = inventory()
            with self.assertRaises(g.GenerationError):
                r.prepare(bpy.context, source, level)
            self.assertEqual(before, inventory())
        bpy.context.view_layer.objects.active = source
        source.select_set(True)
        bpy.ops.object.mode_set(mode="EDIT")
        before = inventory(), context_record()
        with self.assertRaises(g.GenerationError):
            r.prepare(bpy.context, source, 2)
        self.assertFalse(bpy.ops.lodgen.rebuild.poll())
        self.assertEqual(before, (inventory(), context_record()))

    def test_evaluation_failure_after_allocation_rolls_back(self):
        source, root, levels = self.make_set()
        token = r.prepare(bpy.context, source, 2).token
        before = inventory(), context_record(), source_record(levels[2]), list(root[g.TRIANGLES_KEY])
        original = g._evaluated_mesh
        calls = 0

        def fail(context, obj, staging):
            nonlocal calls
            mesh = original(context, obj, staging)
            calls += 1
            if calls == 3:
                raise RuntimeError("Injected evaluated candidate failure")
            return mesh

        with mock.patch.object(g, "_evaluated_mesh", side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, "Injected"):
                r.rebuild(bpy.context, source, 2, confirmed=True, token=token)
        self.assertEqual(before, (inventory(), context_record(), source_record(levels[2]), list(root[g.TRIANGLES_KEY])))

    def test_failure_after_install_and_metadata_write_restores_old_mesh(self):
        source, root, levels = self.make_set()
        levels[2]["_lodgen_rebuild_ratio"] = 0.35
        token = r.prepare(bpy.context, source, 2, 0.25).token
        before = inventory(), context_record(), source_record(levels[2]), list(root[g.TRIANGLES_KEY])
        original = r._record_rebuild

        def fail(*args):
            original(*args)
            raise RuntimeError("Injected commit failure")

        with mock.patch.object(r, "_record_rebuild", side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, "Injected"):
                r.rebuild(bpy.context, source, 2, 0.25, confirmed=True, token=token)
        self.assertEqual(before, (inventory(), context_record(), source_record(levels[2]), list(root[g.TRIANGLES_KEY])))
        self.assertAlmostEqual(levels[2]["_lodgen_rebuild_ratio"], 0.35)

    def test_input_edit_during_evaluation_is_kept_but_target_not_replaced(self):
        source, root, levels = self.make_set()
        token = r.prepare(bpy.context, source, 2).token
        before = inventory(), source_record(levels[2])
        original_x = levels[1].data.vertices[0].co.x
        original = r._build_candidate

        def change_input(*args):
            mesh = original(*args)
            levels[1].data.vertices[0].co.x += 0.125
            return mesh

        with mock.patch.object(r, "_build_candidate", side_effect=change_input):
            with self.assertRaisesRegex(g.GenerationError, "changed"):
                r.rebuild(bpy.context, source, 2, confirmed=True, token=token)
        self.assertEqual(before, (inventory(), source_record(levels[2])))
        self.assertAlmostEqual(levels[1].data.vertices[0].co.x, original_x + 0.125)

    def test_legacy_and_fake_user_meshes_retained(self):
        source, root, levels = self.make_set()
        old_mesh = levels[2].data
        del old_mesh[g.MESH_SET_KEY]
        del old_mesh[g.MESH_LEVEL_KEY]
        result = self.replace(source)
        self.assertTrue(result.retained_previous_mesh)
        self.assertIn(old_mesh.name, bpy.data.meshes)
        pinned = levels[2].data
        pinned.use_fake_user = True
        result = self.replace(source)
        self.assertTrue(result.retained_previous_mesh)
        self.assertTrue(pinned.use_fake_user)
        self.assertIn(pinned.name, bpy.data.meshes)

    def test_repeated_rebuilds_do_not_leak_temporary_or_owned_old_meshes(self):
        source, root, levels = self.make_set()
        initial_counts = {kind: len(values) for kind, values in inventory().items()}
        for ratio in (0.25, 0.5, 0.75):
            self.replace(source, ratio=ratio)
            self.assertEqual(initial_counts, {kind: len(values) for kind, values in inventory().items()})
            self.assertTrue(all(mesh.users > 0 for mesh in bpy.data.meshes))

    def test_cleanup_warning_does_not_falsely_report_rollback(self):
        source, root, levels = self.make_set()
        old_mesh = levels[2].data
        with mock.patch.object(r, "_remove_owned_mesh", side_effect=RuntimeError("Pinned by external code")):
            result = self.replace(source)
        self.assertTrue(result.cleanup_warning)
        self.assertIsNot(levels[2].data, old_mesh)
        self.assertEqual(g.triangle_count(levels[2].data), 160)
        self.assertEqual(root[g.TRIANGLES_KEY][2], 160)

    def test_cleanup_hook_error_after_removal_does_not_dereference_freed_id(self):
        source, root, levels = self.make_set()
        original = r._remove_owned_mesh

        def fail_after_removal(mesh):
            original(mesh)
            raise ValueError("Cleanup hook failed after removing the old ID")

        with mock.patch.object(r, "_remove_owned_mesh", side_effect=fail_after_removal):
            result = self.replace(source)
        self.assertTrue(result.cleanup_warning)
        self.assertFalse(result.retained_previous_mesh)
        self.assertEqual(g.triangle_count(levels[2].data), 160)
        self.assertEqual(len(bpy.data.meshes), 5)

    def test_operator_requires_confirmation_and_preserves_preview_context(self):
        source, root, levels = self.make_set()
        bpy.context.scene.lodgen_props.objects.add().object_ref = source
        bpy.context.scene.lodgen_list_index = 0
        g.preview(bpy.context, source, 2)
        before = inventory(), context_record(), source_record(levels[2])
        self.assertEqual(bpy.ops.lodgen.rebuild(level=2, ratio=0.25), {"CANCELLED"})
        self.assertEqual(before, (inventory(), context_record(), source_record(levels[2])))
        token = r.prepare(bpy.context, source, 2, 0.25).token
        context_before = context_record()
        self.assertEqual(
            bpy.ops.lodgen.rebuild(level=2, ratio=0.25, confirm_replace=True, request_token=token),
            {"FINISHED"},
        )
        self.assertEqual(context_before, context_record())
        self.assertFalse(levels[2].hide_get())

    def test_native_undo_redo_restores_mesh_and_metadata(self):
        source, root, levels = self.make_set()
        source_name, target_name = source.name, levels[2].name
        before_mesh = mesh_record(levels[2].data)
        before_counts = list(root[g.TRIANGLES_KEY])
        bpy.ops.ed.undo_push(message="Before single-level rebuild")
        self.replace(source)
        after_mesh = mesh_record(levels[2].data)
        after_counts = list(root[g.TRIANGLES_KEY])
        bpy.ops.ed.undo_push(message="After single-level rebuild")
        self.assertEqual(bpy.ops.ed.undo(), {"FINISHED"})
        restored_source = bpy.data.objects[source_name]
        restored_target = bpy.data.objects[target_name]
        self.assertEqual(mesh_record(restored_target.data), before_mesh)
        self.assertEqual(list(g.source_sets(bpy.context.scene, restored_source)[0][g.TRIANGLES_KEY]), before_counts)
        self.assertEqual(bpy.ops.ed.redo(), {"FINISHED"})
        restored_source = bpy.data.objects[source_name]
        restored_target = bpy.data.objects[target_name]
        self.assertEqual(mesh_record(restored_target.data), after_mesh)
        self.assertEqual(list(g.source_sets(bpy.context.scene, restored_source)[0][g.TRIANGLES_KEY]), after_counts)
