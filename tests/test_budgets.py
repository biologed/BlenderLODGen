import json
import unittest
from unittest import mock

import bpy

from lod_gen import budgets as b
from lod_gen import generation as g
from lod_gen import main as ui
from lod_gen import rebuild as r
from test_generation import SceneTestCase, context_record, inventory, mesh_record, source_record


class BudgetTests(SceneTestCase):
    def generate_schedule(self, source, ratios, *, absolute=False):
        return g.generate(
            bpy.context, [source], count=len(ratios) + 1,
            budgets_by_source={source: [b.Budget(ratio, absolute) for ratio in ratios]},
        )[0]

    def test_individual_relative_budgets(self):
        source = self.sphere(subdivisions=5)
        _, root, levels = self.generate_schedule(source, [0.75, 0.4, 0.5])
        self.assertEqual(list(root[g.TRIANGLES_KEY]), [5120, 3840, 1536, 768])
        self.assertEqual([b.Budget.decode(obj[g.BUDGET_KEY]).ratio for obj in levels[1:]], [0.75, 0.4, 0.5])

    def test_absolute_targets_are_not_multiplied_by_the_previous_level(self):
        source = self.sphere(subdivisions=5)
        _, root, levels = self.generate_schedule(source, [0.5, 0.25, 0.125], absolute=True)
        self.assertEqual(list(root[g.TRIANGLES_KEY]), [5120, 2560, 1280, 640])
        self.assertTrue(all(b.Budget.decode(obj[g.BUDGET_KEY]).from_lod0 for obj in levels[1:]))

    def test_integer_targets_are_not_rounded_down_a_second_time(self):
        source = self.sphere(subdivisions=4)
        _, _, levels = self.generate_schedule(source, [0.7, 0.031])
        for obj in levels[1:]:
            report = json.loads(obj[g.REDUCTION_KEY])
            budget = b.Budget.decode(obj[g.BUDGET_KEY])
            self.assertEqual(report["requested_triangles"], max(1, int(report["input_triangles"] * budget.ratio)))

    def test_absolute_target_above_input_keeps_the_input_without_upsampling(self):
        source = self.sphere(subdivisions=4)
        _, _, levels = self.generate_schedule(source, [0.25, 0.75], absolute=True)
        report = json.loads(levels[2][g.REDUCTION_KEY])
        self.assertEqual(report["requested_triangles"], 960)
        self.assertEqual(report["actual_triangles"], 320)
        self.assertTrue(report["limited"])
        self.assertIn("without upsampling", report["reason"])
        self.assertEqual(mesh_record(levels[1].data), mesh_record(levels[2].data))
        self.assertIsNot(levels[1].data, levels[2].data)

    def test_invalid_schedules_preflight_the_entire_batch(self):
        first, second = self.sphere("First"), self.sphere("Second")
        before = inventory(), context_record(), source_record(first), source_record(second)
        invalid = (
            None, [], [b.Budget()], [b.Budget(), b.Budget(0)], [b.Budget(), b.Budget(float("nan"))],
            [b.Budget(), b.Budget(float("inf"))], [b.Budget(), b.Budget(True)],
            [b.Budget(), b.Budget(0.5, "LOD0")], [b.Budget(), 0.5],
        )
        for schedule in invalid:
            with self.subTest(schedule=schedule):
                with self.assertRaises(g.GenerationError):
                    g.generate(
                        bpy.context, [first, second],
                        budgets_by_source={first: [b.Budget(), b.Budget()], second: schedule},
                    )
                self.assertEqual(before, (inventory(), context_record(), source_record(first), source_record(second)))

    def test_each_source_has_an_independent_schedule(self):
        first, second = self.sphere("First", 4), self.sphere("Second", 4)
        results = g.generate(
            bpy.context, [first, second],
            budgets_by_source={
                first: [b.Budget(0.5), b.Budget(0.25)],
                second: [b.Budget(0.5, True), b.Budget(0.25, True)],
            },
        )
        self.assertEqual([list(root[g.TRIANGLES_KEY]) for _, root, _ in results], [[1280, 640, 160], [1280, 640, 320]])

    def test_absolute_rebuild_uses_lod0_budget_but_previous_geometry(self):
        source = self.sphere(subdivisions=4)
        _, root, levels = self.generate(source, count=4)
        levels[2].data.vertices[0].co.x += 0.1
        before = [source_record(obj) for obj in (source, levels[0], levels[1], levels[2])]
        plan = r.prepare(bpy.context, source, 3, 0.125, from_lod0=True)
        self.assertEqual((plan.basis_triangles, plan.input_triangles, plan.requested_triangles), (1280, 320, 160))
        r.rebuild(bpy.context, source, 3, 0.125, from_lod0=True, confirmed=True, token=plan.token)
        self.assertEqual(g.triangle_count(levels[3].data), 160)
        self.assertEqual(before, [source_record(obj) for obj in (source, levels[0], levels[1], levels[2])])
        self.assertEqual(b.Budget.decode(levels[3][g.BUDGET_KEY]), b.Budget(0.125, True))
        # Source is not the budget reference, even if subsequently subdivided.
        source.modifiers.new("Source only", "SUBSURF")
        self.assertEqual(r.prepare(bpy.context, source, 2, 0.25, from_lod0=True).basis_triangles, 1280)

    def test_absolute_rebuild_above_input_preserves_previous_hand_edits(self):
        source = self.sphere(subdivisions=4)
        _, _, levels = self.generate(source)
        levels[1].data.vertices[0].co.y += 0.15
        previous = source_record(levels[1])
        plan = r.prepare(bpy.context, source, 2, 0.75, from_lod0=True)
        result = r.rebuild(bpy.context, source, 2, 0.75, from_lod0=True, confirmed=True, token=plan.token)
        self.assertTrue(result.limited)
        self.assertEqual(result.requested_triangles, 960)
        self.assertEqual(previous, source_record(levels[1]))
        self.assertEqual(mesh_record(levels[1].data), mesh_record(levels[2].data))

    def test_relative_target_above_100_percent_never_upsamples(self):
        source = self.sphere(subdivisions=4)
        _, _, levels = self.generate(source)
        plan = r.prepare(bpy.context, source, 2, 1.5)
        self.assertEqual(plan.requested_triangles, 960)
        result = r.rebuild(bpy.context, source, 2, 1.5, confirmed=True, token=plan.token)
        self.assertTrue(result.limited)
        self.assertIn("without upsampling", result.reason)
        self.assertEqual(mesh_record(levels[1].data), mesh_record(levels[2].data))

    def test_basis_and_lod0_edits_invalidate_absolute_confirmation(self):
        source = self.sphere(subdivisions=4)
        _, _, levels = self.generate(source)
        token = r.prepare(bpy.context, source, 2, 0.25, from_lod0=True).token
        before = inventory(), source_record(levels[2])
        with self.assertRaisesRegex(g.GenerationError, "stale"):
            r.rebuild(bpy.context, source, 2, 0.25, from_lod0=False, confirmed=True, token=token)
        levels[0].data.vertices[0].co.z += 0.125
        with self.assertRaisesRegex(g.GenerationError, "stale"):
            r.rebuild(bpy.context, source, 2, 0.25, from_lod0=True, confirmed=True, token=token)
        self.assertEqual(before, (inventory(), source_record(levels[2])))

    def test_absolute_baseline_evaluates_hidden_lod0_modifiers_without_leaks(self):
        source = self.sphere(subdivisions=4)
        _, _, levels = self.generate(source)
        levels[0].hide_viewport = True
        levels[0].modifiers.new("Hand subdivision", "SUBSURF").levels = 1
        before = inventory(), context_record(), source_record(levels[0])
        plan = r.prepare(bpy.context, source, 2, 0.125, from_lod0=True)
        # Catmull-Clark makes three quads (six triangles) from each triangle.
        self.assertEqual(plan.basis_triangles, 7680)
        self.assertEqual(before, (inventory(), context_record(), source_record(levels[0])))

    def test_budget_metadata_is_rolled_back_after_install_failure(self):
        source = self.sphere(subdivisions=4)
        _, root, levels = self.generate(source)
        token = r.prepare(bpy.context, source, 2, 0.25, from_lod0=True).token
        before = inventory(), source_record(levels[2]), levels[2][g.BUDGET_KEY], list(root[g.TRIANGLES_KEY])
        record = r._record_rebuild

        def fail(*args):
            record(*args)
            raise RuntimeError("Injected budget metadata failure")

        with mock.patch.object(r, "_record_rebuild", side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, "Injected"):
                r.rebuild(bpy.context, source, 2, 0.25, from_lod0=True, confirmed=True, token=token)
        self.assertEqual(before, (inventory(), source_record(levels[2]), levels[2][g.BUDGET_KEY], list(root[g.TRIANGLES_KEY])))

    def test_bad_budget_metadata_is_refused_as_data_not_executed(self):
        for payload in ('[]', '"not an object"', '{"basis":"OTHER","ratio":0.5}',
                        '{"basis":"LOD0"}', '{"basis":"LOD0","ratio":0}'):
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    b.Budget.decode(payload)


class LevelListTests(SceneTestCase):
    def setUp(self):
        super().setUp()
        props = bpy.context.scene.lodgen_props
        props.iterations = 4
        props.decimation_scale = 0.5

    def add_entry(self, source):
        props = bpy.context.scene.lodgen_props
        entry = props.objects.add()
        entry.object_ref = source
        with ui._quiet_updates():
            bpy.context.scene.lodgen_list_index = len(props.objects) - 1
        return entry

    def test_planned_rows_and_mode_conversion_preserve_nominal_targets(self):
        source = self.sphere()
        entry = self.add_entry(source)
        self.assertEqual([row.level for row in entry.levels], [-1, 0, 1, 2, 3])
        before = inventory(), context_record(), source_record(source)
        for row, percent in zip(list(entry.levels)[2:], [60, 40, 25]):
            row.remaining_percent = percent
        entry.relative_budget = False
        for row, percent in zip(list(entry.levels)[2:], [60, 24, 6]):
            self.assertAlmostEqual(row.remaining_percent, percent, places=5)
        entry.relative_budget = True
        for row, percent in zip(list(entry.levels)[2:], [60, 40, 25]):
            self.assertAlmostEqual(row.remaining_percent, percent, places=5)
        entry.level_index = 4  # Still planned: no object to reveal.
        self.assertEqual(before, (inventory(), context_record(), source_record(source)))

    def test_one_and_eight_level_lists_and_zero_budget_rejection(self):
        entry = self.add_entry(self.sphere(subdivisions=4))
        props = bpy.context.scene.lodgen_props
        props.iterations = 1
        self.assertEqual([row.level for row in entry.levels], [-1, 0])
        props.iterations = 8
        self.assertEqual([row.level for row in entry.levels], list(range(-1, 8)))
        entry.levels[8].remaining_percent = 0
        before = inventory(), context_record(), source_record(entry.object_ref)
        self.assertEqual(bpy.ops.lodgen.generate_lods(), {"CANCELLED"})
        self.assertEqual(before, (inventory(), context_record(), source_record(entry.object_ref)))

    def test_default_absolute_display_and_individual_budget_creation(self):
        source = self.sphere(subdivisions=4)
        entry = self.add_entry(source)
        entry.relative_budget = False
        self.assertEqual([row.remaining_percent for row in list(entry.levels)[2:]], [50, 25, 12.5])
        entry.levels[3].remaining_percent = 20
        self.assertEqual(bpy.ops.lodgen.generate_lods(), {"FINISHED"})
        root = g.source_sets(bpy.context.scene, source)[0]
        self.assertEqual(list(root[g.TRIANGLES_KEY]), [1280, 640, 256, 160])

    def test_new_defaults_do_not_overwrite_individual_edits_or_existing_sets(self):
        source = self.sphere(subdivisions=4)
        entry = self.add_entry(source)
        entry.levels[3].remaining_percent = 75
        bpy.context.scene.lodgen_props.decimation_scale = 0.25
        self.assertEqual([row.remaining_percent for row in list(entry.levels)[2:]], [25, 75, 25])
        self.assertEqual(bpy.ops.lodgen.generate_lods(), {"FINISHED"})
        saved = [row.remaining_percent for row in entry.levels]
        bpy.context.scene.lodgen_props.decimation_scale = 0.8
        bpy.context.scene.lodgen_props.iterations = 2
        self.assertEqual([row.remaining_percent for row in entry.levels], saved)
        self.assertEqual(len(entry.levels), 5)

    def test_increasing_planned_schedule_does_not_make_the_checkbox_snap_back(self):
        entry = self.add_entry(self.sphere())
        entry.relative_budget = False
        entry.levels[3].remaining_percent = 75
        entry.relative_budget = True
        self.assertTrue(entry.relative_budget)
        self.assertEqual(entry.levels[3].remaining_percent, 150)
        self.assertFalse(entry.ui_message)

    def test_relative_checkbox_direction_and_legacy_storage_are_consistent(self):
        entry = self.add_entry(self.sphere())
        self.assertTrue(entry.relative_budget)
        self.assertFalse(entry.from_lod0)
        self.assertFalse(entry.is_property_readonly("relative_budget"))
        self.assertTrue(entry.bl_rna.properties["relative_budget"].default)
        entry.relative_budget = False
        self.assertTrue(entry.from_lod0)
        entry.relative_budget = True
        self.assertFalse(entry.from_lod0)

    def test_50_50_25_relative_and_50_25_6_25_absolute_generate_the_same_chain(self):
        first = self.add_entry(self.sphere("Relative", 5))
        second = self.add_entry(self.sphere("Absolute", 5))
        for entry in (first, second):
            for row, value in zip(list(entry.levels)[2:], [50, 50, 25]):
                row.remaining_percent = value
        second.relative_budget = False
        self.assertEqual([row.remaining_percent for row in list(second.levels)[2:]], [50, 25, 6.25])
        self.assertEqual(bpy.ops.lodgen.generate_lods(), {"FINISHED"})
        for entry in (first, second):
            root = g.source_sets(bpy.context.scene, entry.object_ref)[0]
            self.assertEqual(list(root[g.TRIANGLES_KEY]), [5120, 2560, 1280, 320])

    def test_existing_chain_conversion_preserves_targets_using_actual_inputs(self):
        source, root, levels = self.generate(self.sphere(subdivisions=4), count=4, ratio=0.75)
        entry = self.add_entry(source)
        for row, value in zip(list(entry.levels)[2:], [50, 50, 25]):
            row.remaining_percent = value
        targets = [ui._level_details(entry, row)["target_triangles"] for row in list(entry.levels)[2:]]
        before = inventory(), context_record(), [source_record(obj) for obj in [source] + levels]
        self.assertEqual(targets, [640, 480, 180])
        entry.relative_budget = False
        self.assertEqual([row.remaining_percent for row in list(entry.levels)[2:]], [50, 37.5, 14.0625])
        self.assertEqual(targets, [ui._level_details(entry, row)["target_triangles"] for row in list(entry.levels)[2:]])
        entry.relative_budget = True
        self.assertEqual([row.remaining_percent for row in list(entry.levels)[2:]], [50, 50, 25])
        self.assertEqual(before, (inventory(), context_record(), [source_record(obj) for obj in [source] + levels]))

    def test_nonmonotonic_existing_targets_do_not_lock_the_relative_checkbox(self):
        source, _, levels = self.generate(self.sphere(subdivisions=4), count=4)
        entry = self.add_entry(source)
        entry.relative_budget = False
        entry.levels[4].remaining_percent = 75
        targets = [ui._level_details(entry, row)["target_triangles"] for row in list(entry.levels)[2:]]
        entry.ui_message = "Increasing LOD0 targets cannot be converted to ratios of at most 100%"
        entry.relative_budget = True
        self.assertTrue(entry.relative_budget)
        self.assertEqual(entry.levels[4].remaining_percent, 300)
        self.assertFalse(entry.ui_message)
        self.assertEqual(targets, [ui._level_details(entry, row)["target_triangles"] for row in list(entry.levels)[2:]])

    def test_repeated_mode_switches_do_not_drift_integer_targets_on_odd_inputs(self):
        source, _, _ = self.generate(self.sphere(subdivisions=4), count=4, ratio=0.7)
        entry = self.add_entry(source)
        for row, value in zip(list(entry.levels)[2:], [50, 33.333, 25]):
            row.remaining_percent = value
        targets = [ui._level_details(entry, row)["target_triangles"] for row in list(entry.levels)[2:]]
        for _ in range(20):
            entry.relative_budget = not entry.relative_budget
            self.assertEqual(targets, [ui._level_details(entry, row)["target_triangles"] for row in list(entry.levels)[2:]])

    def test_mode_switch_evaluates_actual_modifier_inputs_without_touching_them(self):
        source, _, levels = self.generate(self.sphere(subdivisions=4), count=4)
        levels[1].modifiers.new("Hand subdivision", "SUBSURF").levels = 1
        entry = self.add_entry(source)
        entry.levels[3].remaining_percent = 25
        before = inventory(), context_record(), [source_record(obj) for obj in [source] + levels]
        # 640 triangles -> Catmull-Clark 3840; 25% of that is 960,
        # i.e. 75% of the actual 1280-triangle LOD0.
        entry.relative_budget = False
        self.assertEqual(entry.levels[3].remaining_percent, 75)
        entry.relative_budget = True
        self.assertEqual(entry.levels[3].remaining_percent, 25)
        self.assertEqual(before, (inventory(), context_record(), [source_record(obj) for obj in [source] + levels]))

    def test_actual_mesh_percentages_are_not_mislabeled_as_target_percentages(self):
        source, _, levels = self.generate(self.sphere(subdivisions=4), count=4, ratio=0.75)
        entry = self.add_entry(source)
        entry.levels[3].remaining_percent = 50
        report = json.loads(levels[2][g.REDUCTION_KEY])
        report.update(requested_triangles=300, limited=True, reason="a component exceeded the oriented-bounds tolerance")
        levels[2][g.REDUCTION_KEY] = json.dumps(report)
        before = inventory(), context_record(), [source_record(obj) for obj in levels]
        details = ui._level_details(entry, entry.levels[3])
        self.assertEqual(details["target_triangles"], 480)
        self.assertEqual(details["actual_triangles"], 720)
        self.assertEqual(details["actual_lod0_percent"], 56.25)
        self.assertEqual(details["actual_previous_percent"], 75)
        self.assertEqual(details["report"]["requested_triangles"], 300)
        self.assertTrue(details["report"]["limited"])
        self.assertEqual(before, (inventory(), context_record(), [source_record(obj) for obj in levels]))

    def test_list_selection_previews_every_level_and_keeps_render_flags(self):
        source, root, levels = self.generate(self.sphere(), count=4)
        entry = self.add_entry(source)
        second_layer = bpy.context.scene.view_layers.new("Other")
        layer_flags = [obj.hide_get(view_layer=second_layer) for obj in [source] + levels]
        flags = [obj.hide_render for obj in [source] + levels]
        for level in (0, 1, 2, 3, -1):
            entry.level_index = level + 1
            target = source if level == -1 else levels[level]
            self.assertIs(bpy.context.view_layer.objects.active, target)
            self.assertEqual(set(bpy.context.selected_objects), {target})
            self.assertEqual([obj.hide_get() for obj in levels], [obj != target for obj in levels])
            self.assertFalse(target.hide_get())
            self.assertEqual(layer_flags, [obj.hide_get(view_layer=second_layer) for obj in [source] + levels])
            self.assertEqual(flags, [obj.hide_render for obj in [source] + levels])
        self.assertFalse(entry.ui_message)

    def test_preview_operator_and_list_index_stay_in_sync(self):
        source, _, levels = self.generate(self.sphere(), count=4)
        entry = self.add_entry(source)
        self.assertEqual(bpy.ops.lodgen.preview(level=3), {"FINISHED"})
        self.assertEqual(entry.level_index, 4)
        self.assertIs(bpy.context.view_layer.objects.active, levels[3])

    def test_selecting_level_reopens_only_owned_eyes_in_this_view_layer(self):
        source, root, levels = self.generate(self.sphere(), count=4)
        entry = self.add_entry(source)
        entry.level_index = 4
        other = bpy.context.scene.view_layers.new("Other")
        layer = bpy.context.view_layer.layer_collection.children[root.name]
        second = other.layer_collection.children[root.name]
        for parent in (layer, second):
            parent.hide_viewport = True
            for child in parent.children:
                child.hide_viewport = True
        flags = [obj.hide_render for obj in [source] + levels]
        entry.level_index = 3
        self.assertFalse(entry.ui_message)
        self.assertTrue(ui._previewing(bpy.context, levels[2]))
        self.assertFalse(layer.hide_viewport)
        self.assertEqual([child.hide_viewport for child in layer.children], [True, True, False, True])
        self.assertTrue(second.hide_viewport)
        self.assertTrue(all(child.hide_viewport for child in second.children))
        self.assertEqual([obj.hide_render for obj in [source] + levels], flags)

    def test_hidden_foreign_content_or_locked_child_prevents_partial_reveal(self):
        source, root, levels = self.generate(self.sphere(), count=4)
        entry = self.add_entry(source)
        layer = bpy.context.view_layer.layer_collection.children[root.name]
        layer.hide_viewport = True
        layer.children[2].collection.hide_select = True
        before = context_record(), [obj.hide_get() for obj in [source] + levels]
        entry.level_index = 3
        self.assertTrue(entry.ui_message)
        self.assertTrue(layer.hide_viewport)
        layer.children[2].collection.hide_select = False
        root.objects.link(bpy.data.objects.new("User object", None))
        entry.level_index = 2
        self.assertTrue(entry.ui_message)
        self.assertTrue(layer.hide_viewport)
        self.assertEqual(before, (context_record(), [obj.hide_get() for obj in [source] + levels]))

    def test_live_mesh_counts_not_creation_counts_are_available_to_the_list(self):
        source, root, levels = self.generate(self.sphere(), count=4)
        entry = self.add_entry(source)
        original_count = root[g.TRIANGLES_KEY][2]
        levels[2].data = levels[0].data.copy()
        self.assertEqual(g.triangle_count(ui._level_object(entry, 2).data), root[g.TRIANGLES_KEY][0])
        self.assertNotEqual(g.triangle_count(ui._level_object(entry, 2).data), original_count)

    def test_legacy_budget_import_changes_only_ui_properties(self):
        source, root, levels = self.generate(self.sphere(), count=4)
        for obj in levels[1:]:
            del obj[g.BUDGET_KEY]
        before = inventory(), context_record(), [source_record(obj) for obj in [source] + levels]
        entry = self.add_entry(source)
        self.assertEqual([row.remaining_percent for row in list(entry.levels)[2:]], [50, 50, 50])
        self.assertEqual(before, (inventory(), context_record(), [source_record(obj) for obj in [source] + levels]))
        self.assertTrue(all(g.BUDGET_KEY not in obj for obj in levels))

    def test_legacy_integer_request_uses_default_only_if_it_reproduces_the_request(self):
        source = self.sphere()
        source[g.REDUCTION_KEY] = json.dumps({"input_triangles": 28003, "requested_triangles": 14001})
        self.assertEqual(ui._saved_budget(source, b.Budget()), b.Budget())
        imported = ui._saved_budget(source, b.Budget(0.75))
        self.assertAlmostEqual(imported.ratio, 14001 / 28003)

    def test_initial_list_selection_reads_the_active_lod_without_preview_side_effects(self):
        source, root, levels = self.generate(self.sphere(), count=4)
        g.preview(bpy.context, source, 3)
        before = inventory(), context_record(), [source_record(obj) for obj in [source] + levels]
        entry = self.add_entry(source)
        self.assertEqual(entry.level_index, 4)
        self.assertEqual(before, (inventory(), context_record(), [source_record(obj) for obj in [source] + levels]))

    def test_bad_saved_budget_falls_back_without_touching_its_metadata(self):
        source, root, levels = self.generate(self.sphere(), count=4)
        levels[2][g.BUDGET_KEY] = "[]"
        levels[3][g.BUDGET_KEY] = '{"basis":"LOD0"}'
        before = inventory(), context_record(), [source_record(obj) for obj in levels]
        entry = self.add_entry(source)
        self.assertEqual(entry.levels[3].remaining_percent, 50)
        self.assertEqual(entry.levels[4].remaining_percent, 50)
        self.assertEqual(levels[2][g.BUDGET_KEY], "[]")
        self.assertEqual(before, (inventory(), context_record(), [source_record(obj) for obj in levels]))

    def test_source_entry_selection_restores_its_chosen_level(self):
        first, _, first_levels = self.generate(self.sphere("First"), count=4)
        first_entry = self.add_entry(first)
        first_entry.level_index = 3
        second, _, second_levels = self.generate(self.sphere("Second"), count=4)
        second_entry = self.add_entry(second)
        second_entry.level_index = 4
        managed = [first, second, *first_levels, *second_levels]
        self.assertEqual([o for o in managed if not o.hide_get()], [second_levels[3]])
        bpy.context.scene.lodgen_list_index = 0
        self.assertIs(bpy.context.view_layer.objects.active, first_levels[2])
        self.assertEqual([o for o in managed if not o.hide_get()], [first_levels[2]])
        self.assertEqual(first_entry.level_index, 3)
        bpy.context.scene.lodgen_list_index = 1
        self.assertIs(bpy.context.view_layer.objects.active, second_levels[3])
        self.assertEqual([o for o in managed if not o.hide_get()], [second_levels[3]])
        self.assertEqual(second_entry.level_index, 4)

    def test_mesh_navigation_isolates_only_listed_meshes_and_their_levels_in_this_layer(self):
        first, root, levels = self.generate(self.sphere("First"))
        second, _, other_levels = self.generate(self.sphere("Second"))
        self.add_entry(first)
        self.add_entry(second)
        first.name = "Renamed"
        levels[2].name = "Custom name"
        foreign = self.sphere("First_LOD2")
        root.objects.link(foreign)
        outside, _, outside_levels = self.generate(self.sphere("Outside"))
        levels[2].hide_set(False)
        outside_levels[1].hide_set(False)
        second.hide_set(True)
        other_layer = bpy.context.scene.view_layers.new("Other")
        bpy.context.view_layer.update()
        managed = [first, second, *levels, *other_levels]
        def untouched():
            return (
                [o.hide_get(view_layer=other_layer) for o in managed],
                [o.hide_render for o in managed],
                [o.hide_get() for o in [foreign, outside, *outside_levels]],
            )
        before = untouched()
        bpy.context.scene.lodgen_list_index = 1
        self.assertEqual([o for o in managed if not o.hide_get()], [second])
        self.assertEqual(bpy.context.selected_objects, [second])
        levels[0].hide_set(False)
        self.assertEqual(bpy.ops.lodgen.preview(level=1), {"FINISHED"})
        self.assertEqual([o for o in managed if not o.hide_get()], [other_levels[1]])
        self.assertEqual(before, untouched())

    def test_failed_mesh_switch_leaves_the_previous_preview_in_place(self):
        first, _, levels = self.generate(self.sphere("First"))
        second, _, other_levels = self.generate(self.sphere("Second"))
        self.add_entry(second)
        self.add_entry(first).level_index = 2
        second.hide_select = True
        managed = [first, second, *levels, *other_levels]
        before = context_record(), [o.hide_get() for o in managed]
        bpy.context.scene.lodgen_list_index = 0
        self.assertTrue(ui._active_entry(bpy.context).ui_message)
        self.assertEqual(before, (context_record(), [o.hide_get() for o in managed]))
        self.assertTrue(ui._previewing(bpy.context, levels[1]))

    def test_browsing_planned_meshes_keeps_batch_generation_and_visibility(self):
        first, second = self.sphere("First"), self.sphere("Second")
        first.select_set(True)
        before = context_record()
        self.assertEqual(bpy.ops.lodgen.add_selected(), {"FINISHED"})
        self.assertEqual(before, context_record())
        scene = bpy.context.scene
        entries = scene.lodgen_props.objects
        entries[0].level_index = 3
        for index in (0, 1, 0):
            scene.lodgen_list_index = index
            target = entries[index].object_ref
            self.assertEqual([o for o in (first, second) if not o.hide_get()], [target])
            self.assertTrue(ui._previewing(bpy.context, target))
        self.assertEqual(entries[0].level_index, 3)
        before = context_record(), [source_record(o) for o in (first, second)]
        entries[1].levels[2].remaining_percent = 0
        self.assertEqual(bpy.ops.lodgen.generate_lods(), {"CANCELLED"})
        self.assertEqual(before, (context_record(), [source_record(o) for o in (first, second)]))
        entries[1].levels[2].remaining_percent = 50
        self.assertEqual(bpy.ops.lodgen.generate_lods(), {"FINISHED"})
        self.assertEqual(before, (context_record(), [source_record(o) for o in (first, second)]))
        self.assertTrue(all(len(g.source_sets(scene, o)) == 1 for o in (first, second)))

    def test_absolute_saved_budgets_are_imported_and_not_reset_on_refresh(self):
        source = self.sphere()
        g.generate(
            bpy.context, [source], count=4,
            budgets_by_source={source: [b.Budget(0.5, True), b.Budget(0.25, True), b.Budget(0.125, True)]},
        )
        entry = self.add_entry(source)
        self.assertTrue(entry.from_lod0)
        self.assertFalse(entry.relative_budget)
        self.assertEqual([row.remaining_percent for row in list(entry.levels)[2:]], [50, 25, 12.5])
        entry.levels[4].remaining_percent = 10
        self.assertEqual(bpy.ops.lodgen.refresh_levels(), {"FINISHED"})
        ui._load_levels(None)
        self.assertEqual(entry.levels[4].remaining_percent, 10)

    def test_missing_and_excluded_level_selection_does_not_change_visibility(self):
        source, root, levels = self.generate(self.sphere(), count=4)
        entry = self.add_entry(source)
        root.hide_viewport = True
        before = context_record(), [obj.hide_get() for obj in [source] + levels]
        entry.level_index = 4
        self.assertTrue(entry.ui_message)
        self.assertEqual(before, (context_record(), [obj.hide_get() for obj in [source] + levels]))
        root.hide_viewport = False
        del levels[3][g.LEVEL_KEY]
        before = context_record(), [obj.hide_get() for obj in [source] + levels]
        entry.level_index = 4
        self.assertIn("ambiguous", entry.ui_message)
        self.assertEqual(before, (context_record(), [obj.hide_get() for obj in [source] + levels]))

    def test_edit_mode_selection_does_not_switch_mode_or_touch_meshes(self):
        source, _, levels = self.generate(self.sphere(), count=4)
        entry = self.add_entry(source)
        bpy.ops.object.mode_set(mode="EDIT")
        before = inventory(), context_record()
        entry.level_index = 3
        self.assertEqual(before, (inventory(), context_record()))
        self.assertIn("Object Mode", entry.ui_message)

    def test_selected_level_operator_rebuilds_lod3_and_only_lod3(self):
        source, root, levels = self.generate(self.sphere(subdivisions=4), count=4)
        entry = self.add_entry(source)
        entry.from_lod0 = True
        entry.level_index = 4
        entry.levels[4].remaining_percent = 12.5
        peers = [source_record(obj) for obj in [source] + levels[:3]]
        old_pointer = levels[3].data.as_pointer()
        plan = r.prepare(bpy.context, source, 3, 0.125, from_lod0=True)
        self.assertEqual(bpy.ops.lodgen.rebuild(
            use_selected=True, selection_key=ui._selected_state(bpy.context),
            level=3, ratio=0.125, from_lod0=True, confirm_replace=True, request_token=plan.token,
        ), {"FINISHED"})
        self.assertNotEqual(old_pointer, levels[3].data.as_pointer())
        self.assertEqual(peers, [source_record(obj) for obj in [source] + levels[:3]])
        self.assertIs(bpy.context.view_layer.objects.active, levels[3])

    def test_changed_ui_selection_or_budget_refuses_an_old_confirmation(self):
        source, root, levels = self.generate(self.sphere(), count=4)
        entry = self.add_entry(source)
        entry.level_index = 4
        plan = r.prepare(bpy.context, source, 3)
        key = ui._selected_state(bpy.context)
        for change in (
            lambda: setattr(entry, "level_index", 3),
            lambda: setattr(entry.levels[4], "remaining_percent", 25),
            lambda: setattr(entry, "from_lod0", True),
        ):
            change()
            before = inventory(), [source_record(obj) for obj in levels]
            self.assertEqual(bpy.ops.lodgen.rebuild(
                use_selected=True, selection_key=key,
                level=3, confirm_replace=True, request_token=plan.token,
            ), {"CANCELLED"})
            self.assertEqual(before, (inventory(), [source_record(obj) for obj in levels]))

    def test_selected_confirmation_rejects_a_hidden_or_inactive_target(self):
        source, root, levels = self.generate(self.sphere(), count=4)
        entry = self.add_entry(source)
        entry.level_index = 3
        key = ui._selected_state(bpy.context)
        plan = r.prepare(bpy.context, source, 2)
        layer = bpy.context.view_layer.layer_collection.children[root.name]
        for case in ("hidden", "inactive"):
            if case == "hidden":
                layer.children[2].hide_viewport = True
                bpy.context.view_layer.update()
            else:
                self.assertEqual(bpy.ops.lodgen.preview(level=2), {"FINISHED"})
                bpy.context.view_layer.objects.active = levels[1]
            before = inventory(), context_record(), source_record(levels[2])
            self.assertEqual(bpy.ops.lodgen.rebuild(
                use_selected=True, selection_key=key,
                level=2, confirm_replace=True, request_token=plan.token,
            ), {"CANCELLED"})
            self.assertEqual(before, (inventory(), context_record(), source_record(levels[2])))

    def test_selected_operator_preserves_exact_panel_target_and_requires_confirmation(self):
        source, _, levels = self.generate(self.sphere(subdivisions=4), count=4)
        entry = self.add_entry(source)
        entry.level_index = 2
        row = entry.levels[2]
        row.remaining_percent = 35
        self.assertEqual(ui._level_details(entry, row)["target_triangles"], 448)
        plan = r.prepare(bpy.context, source, 1, 0.35)
        kwargs = dict(
            use_selected=True, selection_key=ui._selected_state(bpy.context),
            level=1, ratio=0.35, request_token=plan.token,
        )
        before = inventory(), source_record(levels[1])
        self.assertEqual(bpy.ops.lodgen.rebuild(**kwargs), {"CANCELLED"})
        self.assertEqual(before, (inventory(), source_record(levels[1])))
        self.assertEqual(bpy.ops.lodgen.rebuild(confirm_replace=True, **kwargs), {"FINISHED"})
        self.assertEqual(json.loads(levels[1][g.REDUCTION_KEY])["requested_triangles"], 448)


if __name__ == "__main__":
    unittest.main()
