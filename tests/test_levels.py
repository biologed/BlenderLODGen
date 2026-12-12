from unittest import mock

import bpy

from lod_gen import generation as g, main as ui, rebuild as r
from test_generation import SceneTestCase, context_record, inventory, mesh_record


class LevelCountTests(SceneTestCase):
    def setUp(self):
        super().setUp()
        self.props = bpy.context.scene.lodgen_props
        self.props.property_unset("iterations")

    def test_default_generation_stops_at_lod2(self):
        source = self.sphere()
        self.assertEqual(self.props.iterations, 3)
        self.assertEqual(bpy.ops.lodgen.add_selected(), {"FINISHED"})
        self.assertEqual(bpy.ops.lodgen.generate_lods(), {"FINISHED"})
        root, = g.source_sets(bpy.context.scene, source)
        self.assertEqual(root[g.COUNT_KEY], 3)
        self.assertEqual([o[g.LEVEL_KEY] for o in root.all_objects], [0, 1, 2])
        self.assertFalse(any(row.far_lod for row in self.props.objects[0].levels))

    def test_slider_controls_the_new_batch_only(self):
        first = self.sphere("First", 4)
        second = self.sphere("Second", 4)
        first.select_set(True)
        bpy.ops.lodgen.add_selected()
        self.assertEqual(len(self.props.objects), 2)
        for count in (1, 8, 3, 5):
            self.props.iterations = count
            for entry in self.props.objects:
                self.assertEqual([row.level for row in entry.levels], list(range(-1, count)))
        self.assertEqual(bpy.ops.lodgen.generate_lods(), {"FINISHED"})
        before = inventory(), context_record()
        self.props.iterations = 2
        self.assertEqual(before, (inventory(), context_record()))
        for source in (first, second):
            root, = g.source_sets(bpy.context.scene, source)
            self.assertEqual(len(root.all_objects), 5)
        for entry in self.props.objects:
            self.assertEqual([row.level for row in entry.levels], [-1, 0, 1, 2, 3, 4])
        self.props.objects.add().object_ref = self.sphere("Another")
        self.assertEqual([row.level for row in self.props.objects[-1].levels], [-1, 0, 1])

    def test_saved_plan_from_old_implicit_four_level_default_survives_load(self):
        self.props.iterations = 4
        entry = self.props.objects.add()
        entry.object_ref = self.sphere()
        entry.levels[4].remaining_percent = 41
        self.props.property_unset("iterations")
        ui._load_levels(None)
        self.assertEqual(self.props.iterations, 4)
        self.assertEqual(entry.levels[4].remaining_percent, 41)


class DeleteLevelTests(SceneTestCase):
    def make_set(self, level=3, count=4):
        source, root, levels = self.generate(self.sphere("Part", 4), count=count)
        scene = bpy.context.scene
        entry = scene.lodgen_props.objects.add()
        entry.object_ref = source
        scene.lodgen_list_index = 0
        entry.level_index = level + 1
        return source, root, levels, entry

    def delete(self, source, level):
        plan = r.prepare_delete(bpy.context, source, level)
        self.assertEqual(bpy.ops.lodgen.delete_level(confirm_delete=True, request_token=plan.token), {"FINISHED"})

    def test_delete_last_keeps_earlier_edits_and_previews_previous(self):
        source, root, levels, entry = self.make_set()
        levels[2].data.vertices[0].co.z += 0.1
        peers = [source, *levels[:3]]
        before = [(o.data, mesh_record(o.data)) for o in peers]
        counts = list(root[g.TRIANGLES_KEY])
        old_ids = inventory()
        self.delete(source, 3)
        self.assertEqual(before, [(o.data, mesh_record(o.data)) for o in peers])
        self.assertEqual(list(root[g.TRIANGLES_KEY]), counts[:3])
        self.assertEqual(root[g.COUNT_KEY], 3)
        self.assertEqual([row.level for row in entry.levels], [-1, 0, 1, 2])
        self.assertEqual(entry.level_index, 3)
        self.assertTrue(ui._previewing(bpy.context, levels[2]))
        for kind, ids in inventory().items():
            self.assertEqual(len(old_ids[kind] - ids), 1)
            self.assertFalse(ids - old_ids[kind])

    def test_middle_deletion_compacts_rows_and_ids_without_rebuilding(self):
        source, root, levels, entry = self.make_set(2, 5)
        later, custom = levels[3:]
        custom.name = "Hand named"
        custom.users_collection[0].name = "Custom collection"
        later.data.vertices[7].co.x += 0.375
        later.data.edges[3].use_edge_sharp = True
        later.data.update()
        row = entry.levels[4]
        row.remaining_percent = 62
        row.far_lod = True
        row.outer_shell = True
        row.bend_error_percent = 2.5
        row.material_mode = "SIMPLIFY"
        row.resize_textures = True
        row.texture_size = "256"
        meshes = [(o.data, mesh_record(o.data)) for o in (later, custom)]
        counts = list(root[g.TRIANGLES_KEY])
        self.delete(source, 2)
        self.assertEqual(list(root[g.TRIANGLES_KEY]), counts[:2] + counts[3:])
        self.assertEqual([g.level_object(root, i) for i in range(4)], levels[:2] + [later, custom])
        self.assertEqual([(o.data, mesh_record(o.data)) for o in (later, custom)], meshes)
        self.assertEqual(later.name, "Part_LOD2")
        self.assertEqual(later.users_collection[0].name, "Part — LOD2")
        self.assertEqual(custom.name, "Hand named")
        self.assertEqual(custom.users_collection[0].name, "Custom collection")
        self.assertEqual([o.data[g.MESH_LEVEL_KEY] for o in (later, custom)], [2, 3])
        self.assertTrue(ui._previewing(bpy.context, levels[1]))
        ui._load_levels(None)
        row = entry.levels[3]
        self.assertEqual((row.level, row.remaining_percent, row.far_lod, row.bend_error_percent), (2, 62, True, 2.5))
        self.assertTrue(row.outer_shell)
        self.assertEqual((row.material_mode, row.resize_textures, row.texture_size), ("SIMPLIFY", True, "256"))
        entry.level_index = 3
        self.assertTrue(ui._previewing(bpy.context, later))
        plan = r.prepare(bpy.context, source, 2)
        self.assertEqual(plan.input_triangles, g.triangle_count(levels[1].data))
        r.rebuild(bpy.context, source, 2, confirmed=True, token=plan.token)
        self.assertEqual(len(bpy.data.meshes), 5)

    def test_delete_down_to_lod0_and_reject_protected_rows(self):
        source, root, levels, entry = self.make_set(1, 2)
        self.delete(source, 1)
        self.assertEqual(root[g.COUNT_KEY], 1)
        self.assertTrue(ui._previewing(bpy.context, levels[0]))
        before = inventory()
        for level in (0, -1):
            entry.level_index = level + 1
            with self.assertRaises(g.GenerationError):
                r.prepare_delete(bpy.context, source, level)
            self.assertEqual(bpy.ops.lodgen.delete_level(confirm_delete=True, request_token="invalid"), {"CANCELLED"})
        self.assertEqual(before, inventory())

    def test_removing_first_derived_level_keeps_absolute_targets_and_pinned_data(self):
        source, root, levels, entry = self.make_set(1)
        entry.relative_budget = False
        row = entry.levels[3]
        row.remaining_percent = 21
        requested = ui._level_details(entry, row)["target_triangles"]
        pinned = levels[1].data
        pinned.use_fake_user = True
        self.delete(source, 1)
        self.assertIn(pinned.name, bpy.data.meshes)
        self.assertTrue(pinned.use_fake_user)
        self.assertTrue(ui._previewing(bpy.context, levels[0]))
        self.assertEqual(g.level_object(root, 1), levels[2])
        self.assertFalse(entry.relative_budget)
        details = ui._level_details(entry, entry.levels[2])
        self.assertEqual(details["target_triangles"], requested)
        self.assertEqual(details["input_triangles"], g.triangle_count(levels[0].data))

    def test_missing_stale_or_retargeted_confirmation_never_deletes(self):
        source, root, levels, entry = self.make_set()
        token = r.prepare_delete(bpy.context, source, 3).token
        before = inventory()
        self.assertEqual(bpy.ops.lodgen.delete_level(request_token=token), {"CANCELLED"})
        self.assertEqual(bpy.ops.lodgen.delete_level(confirm_delete=True), {"CANCELLED"})
        entry.level_index = 3
        self.assertEqual(bpy.ops.lodgen.delete_level(confirm_delete=True, request_token=token), {"CANCELLED"})
        entry.level_index = 4
        levels[3].data.vertices[0].co.x += 1
        self.assertEqual(bpy.ops.lodgen.delete_level(confirm_delete=True, request_token=token), {"CANCELLED"})
        levels[3].select_set(False)
        with self.assertRaises(g.GenerationError):
            r.prepare_delete(bpy.context, source, 3)
        self.assertEqual(before, inventory())
        self.assertEqual(root[g.COUNT_KEY], 4)

    def test_foreign_content_dependencies_and_blocked_preview_are_protected(self):
        source, root, levels, _ = self.make_set()
        target = levels[3]
        child = target.users_collection[0]
        other = bpy.data.objects.new("Attachment", None)
        child.objects.link(other)
        with self.assertRaises(g.GenerationError):
            r.prepare_delete(bpy.context, source, 3)
        child.objects.unlink(other)
        bpy.context.scene.collection.objects.link(other)
        other.parent = target
        with self.assertRaises(g.GenerationError):
            r.prepare_delete(bpy.context, source, 3)
        other.parent = None
        levels[2].hide_viewport = True
        with self.assertRaises(g.GenerationError):
            r.prepare_delete(bpy.context, source, 3)
        levels[2].hide_viewport = False
        target.data[g.MESH_LEVEL_KEY] = 3.0
        with self.assertRaises(g.GenerationError):
            r.prepare_delete(bpy.context, source, 3)
        target.data[g.MESH_LEVEL_KEY] = 3
        del target.data[g.MESH_SET_KEY]
        with self.assertRaises(g.GenerationError):
            r.prepare_delete(bpy.context, source, 3)
        self.assertIs(g.level_object(root, 3), target)
        self.assertTrue(ui._previewing(bpy.context, target))

    def test_shared_mesh_survives_but_cannot_be_renumbered(self):
        source, root, levels, entry = self.make_set(2)
        shared = levels[3].data
        other = bpy.data.objects.new("Other", shared)
        bpy.context.scene.collection.objects.link(other)
        with self.assertRaises(g.GenerationError):
            r.prepare_delete(bpy.context, source, 2)
        entry.level_index = 4
        self.delete(source, 3)
        self.assertIs(other.data, shared)
        self.assertEqual(shared.users, 1)
        self.assertEqual(root[g.COUNT_KEY], 3)

    def test_numbering_failure_rolls_back_before_deleting_ids(self):
        source, root, levels, entry = self.make_set(1)
        plan = r.prepare_delete(bpy.context, source, 1)
        before = inventory(), context_record(), list(root[g.TRIANGLES_KEY])
        numbering = r._number_levels

        def fail(root, counts, later, start):
            numbering(root, counts, later, start)
            if start == 1:
                raise RuntimeError("Injected numbering error")

        with mock.patch.object(r, "_number_levels", side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, "Injected"):
                r.delete_level(bpy.context, source, 1, confirmed=True, token=plan.token)
        self.assertEqual(before, (inventory(), context_record(), list(root[g.TRIANGLES_KEY])))
        self.assertEqual([g.level_object(root, i) for i in range(4)], levels)
        self.assertEqual([o.data[g.MESH_LEVEL_KEY] for o in levels], list(range(4)))
        self.assertEqual(entry.level_index, 2)

    def test_native_undo_and_redo_restore_chain_and_selection(self):
        source, _, levels, _ = self.make_set(2)
        old = mesh_record(levels[2].data)
        successor = mesh_record(levels[3].data)
        bpy.ops.ed.undo_push(message="Before delete")
        self.delete(source, 2)
        bpy.ops.ed.undo_push(message="After delete")
        for action, expected, index, mesh in ((bpy.ops.ed.undo, 4, 3, old), (bpy.ops.ed.redo, 3, 2, successor)):
            self.assertEqual(action(), {"FINISHED"})
            entry = ui._active_entry(bpy.context)
            self.assertEqual(ui._level_count(entry), expected)
            self.assertEqual(len(entry.levels), expected + 1)
            self.assertEqual(entry.level_index, index)
            self.assertEqual(mesh_record(ui._level_object(entry, 2).data), mesh)
            self.assertTrue(ui._previewing(bpy.context, ui._level_object(entry, index - 1)))
