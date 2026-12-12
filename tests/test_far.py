import json
import math
from unittest import mock

import bpy

from lod_gen import appearance, far, generation as g, main as ui, rebuild as r, simplify as s
from test_generation import SceneTestCase, inventory, source_record


class FarTests(SceneTestCase):
    def boards(self, *bends, open_first=False):
        vertices, faces = [], []
        for number, bend in enumerate(bends):
            start = len(vertices)
            for ring in range(7):
                sag = bend * math.sin(math.pi * ring / 6) if 0 < ring < 6 else 0
                for y, z in ((-0.15, 0), (0.15, 0), (0.15, 0.12), (-0.15, 0.12)):
                    vertices.append((ring, y + number, z - sag))
                if ring:
                    for j in range(4):
                        a = start + 4 * (ring - 1) + j
                        b = start + 4 * (ring - 1) + (j + 1) % 4
                        faces.append((a, b, b + 4, a + 4))
            faces.extend((tuple(start + j for j in (3, 2, 1, 0)), tuple(start + j for j in (24, 25, 26, 27))))
            if open_first and number == 0:
                faces.pop()
        mesh = bpy.data.meshes.new("Curved slats")
        mesh.from_pydata(vertices, [], faces)
        obj = bpy.data.objects.new("Slats", mesh)
        bpy.context.scene.collection.objects.link(obj)
        mesh.uv_layers.new(name="Grain")
        for face in mesh.polygons:
            axis = max(range(3), key=lambda i: abs(face.normal[i]))
            for i in face.loop_indices:
                v = mesh.vertices[mesh.loops[i].vertex_index]
                mesh.uv_layers.active.data[i].uv = tuple(x for j, x in enumerate(v.co) if j != axis)
        bpy.context.view_layer.update()
        return obj

    def texture(self, source, extension):
        material = bpy.data.materials.new("Grain")
        if material.node_tree is None:
            material.use_nodes = True
        tree = material.node_tree
        shader = next(node for node in tree.nodes if node.type == "BSDF_PRINCIPLED")
        uv = tree.nodes.new("ShaderNodeUVMap")
        uv.uv_map = "Grain"
        image = tree.nodes.new("ShaderNodeTexImage")
        image.image = bpy.data.images.new("Grain", width=4, height=4)
        image.extension = extension
        tree.links.new(uv.outputs["UV"], image.inputs["Vector"])
        tree.links.new(image.outputs["Color"], shader.inputs["Base Color"])
        source.data.materials.append(material)
        return image

    def entry(self, source):
        scene = bpy.context.scene
        scene.lodgen_props.iterations = 4
        entry = scene.lodgen_props.objects.add()
        entry.object_ref = source
        entry.profile = "THIN"
        scene.lodgen_list_index = 0
        return entry

    def test_far_rebuild_straightens_only_the_selected_level(self):
        source = self.boards(0.1)
        _, _, levels = self.generate(source, ratio=1, count=4)
        entry = self.entry(source)
        self.assertFalse(any(row.far_lod for row in entry.levels))
        entry.level_index = 4
        row = entry.levels[4]
        peers = [source] + levels[:3]
        before = [source_record(obj) for obj in peers]
        row.remaining_percent = 50
        row.far_lod = True
        settings = ui._entry_settings(entry, 3)
        plan = r.prepare(bpy.context, source, 3, 0.5, settings=settings)
        self.assertEqual(bpy.ops.lodgen.rebuild(
            use_selected=True, selection_key=ui._selected_state(bpy.context),
            request_token=plan.token, confirm_replace=True,
        ), {"FINISHED"})
        self.assertEqual(before, [source_record(obj) for obj in peers])
        report = json.loads(levels[3][g.REDUCTION_KEY])
        self.assertEqual(report["straightened_parts"], 1)
        self.assertEqual(report["actual_triangles"], 12)
        self.assertFalse(report["limited"])
        self.assertEqual(report["input_triangles"] - report["bend_triangles_saved"], 12)
        self.assertEqual(
            {tuple(v.co) for v in levels[3].data.vertices},
            {tuple(v.co) for v in source.data.vertices if v.co.x in (0, 6)},
        )
        self.assertEqual(levels[3].data.uv_layers.active.name, "Grain")
        self.assertTrue(all(mesh.users for mesh in bpy.data.meshes))
        ui._sync_levels(entry, reset=True)
        self.assertEqual([row.far_lod for row in entry.levels], [False, False, False, False, True])

    def test_creation_uses_far_only_on_planned_lod3_and_carries_uvs(self):
        source = self.boards(0.1)
        entry = self.entry(source)
        self.assertEqual([row.far_lod for row in entry.levels], [False, False, False, False, True])
        entry.levels[2].remaining_percent = entry.levels[3].remaining_percent = 100
        bpy.context.scene.lodgen_props.iterations = 5
        self.assertEqual(bpy.ops.lodgen.generate_lods(), {"FINISHED"})
        root = g.source_sets(bpy.context.scene, source)[0]
        self.assertEqual(list(root[g.TRIANGLES_KEY])[:4], [52, 52, 52, 12])
        for level in range(5):
            obj = g.level_object(root, level)
            self.assertEqual("far_error" in json.loads(obj[g.RECIPE_KEY]), level == 3)
            self.assertFalse(any(a.name.startswith("__lodgen_") for a in obj.data.attributes))
            self.assertFalse(obj.vertex_groups)
            self.assertTrue(all(math.isfinite(x) for item in obj.data.uv_layers.active.data for x in item.uv))

    def test_error_measured_per_piece_and_in_world_space(self):
        source = self.boards(0.04, 0.12)
        source.scale.z = 2
        source.rotation_euler = (0.25, 1.1, 0.6)
        bpy.context.view_layer.update()
        before = source_record(source)
        _, _, levels = g.generate(
            bpy.context, [source], ratio=0.98, count=2,
            settings_by_source={source: s.Settings("THIN", far_error=0.025)},
        )[0]
        mesh = levels[1].data
        self.assertEqual(len(s._parts(mesh)[0]), 2)
        self.assertEqual(len([v for v in mesh.vertices if v.co.y < 0.5]), 8)
        self.assertEqual(
            {tuple(v.co) for v in mesh.vertices if v.co.y > 0.5},
            {tuple(v.co) for v in source.data.vertices if v.co.y > 0.5},
        )
        self.assertEqual(source_record(source), before)

    def test_straightened_board_retains_sharp_sides_and_smooth_diagonals(self):
        source = self.boards(0.08)
        source.data.shade_smooth()
        source.data.set_sharp_from_angle(angle=math.radians(30))
        source.data.update()
        _, _, levels = g.generate(
            bpy.context, [source], count=2, far_errors_by_source={source: {1: 0.035}},
        )[0]
        result = levels[1]
        self.assertEqual(json.loads(result[g.REDUCTION_KEY])["straightened_parts"], 1)
        self.assertEqual(g.triangle_count(result.data), 12)
        self.assertEqual(sum(edge.use_edge_sharp for edge in result.data.edges), 12)
        self.assertEqual(result.data.calc_smooth_groups()[1], 6)
        self.assertFalse(any(a.name.startswith("__lodgen_") for a in result.data.attributes))

    def test_one_open_joint_stays_intact_beside_a_simplified_span(self):
        source = self.boards(0.08, 0.06, open_first=True)
        _, _, levels = g.generate(
            bpy.context, [source], ratio=0.99, count=2, far_errors_by_source={source: {1: 0.03}},
        )[0]
        result = levels[1]
        self.assertEqual(json.loads(result[g.REDUCTION_KEY])["straightened_parts"], 1)
        self.assertEqual(
            {tuple(v.co) for v in result.data.vertices if v.co.y < 0.5},
            {tuple(v.co) for v in source.data.vertices if v.co.y < 0.5},
        )
        self.assertEqual(len([v for v in result.data.vertices if v.co.y > 0.5]), 8)

    def test_octagonal_rail_keeps_its_end_profile_without_uvs(self):
        vertices, faces = [], []
        for ring in range(7):
            for j in range(8):
                angle = math.tau * j / 8
                vertices.append((ring, 0.2 * math.cos(angle), 0.2 * math.sin(angle) - 0.01 * ring * (6 - ring)))
                if ring:
                    a, b = 8 * (ring - 1) + j, 8 * (ring - 1) + (j + 1) % 8
                    faces.append((a, b, b + 8, a + 8))
        faces.extend((tuple(reversed(range(8))), tuple(range(48, 56))))
        mesh = bpy.data.meshes.new("Rail")
        mesh.from_pydata(vertices, [], faces)
        source = bpy.data.objects.new("Rail", mesh)
        bpy.context.scene.collection.objects.link(source)
        bpy.context.view_layer.update()
        ends = {tuple(v.co) for v in mesh.vertices if v.co.x in (0, 6)}
        _, _, levels = g.generate(
            bpy.context, [source], ratio=0.1, count=2, far_errors_by_source={source: {1: 0.035}},
        )[0]
        result = levels[1]
        self.assertEqual({tuple(v.co) for v in result.data.vertices}, ends)
        self.assertEqual(g.triangle_count(result.data), 28)
        self.assertEqual(json.loads(result[g.REDUCTION_KEY])["straightened_parts"], 1)
        self.assertFalse(any(attr.name.startswith("__lodgen_") for attr in result.data.attributes))

    def test_mirrored_tiles_reproject_but_a_clipped_atlas_keeps_its_seam(self):
        for extension in ("MIRROR", "CLIP"):
            source = self.boards(0.06)
            self.texture(source, extension)
            uv = source.data.uv_layers.active.data
            for face in source.data.polygons:
                if face.center.x >= 3:
                    for i in face.loop_indices:
                        uv[i].uv.x += 2
            _, _, levels = g.generate(
                bpy.context, [source], ratio=0.98, count=2, far_errors_by_source={source: {1: 0.03}},
            )[0]
            result = levels[1].data
            self.assertEqual(len(result.vertices), 8 if extension == "MIRROR" else 12)
            for face in result.polygons:
                if abs(face.normal.x) < 0.5:
                    values = [result.uv_layers.active.data[i].uv.x for i in face.loop_indices]
                    # The 3D chord projects onto a slightly inclined end
                    # segment; allow the sub-texel difference, not a tile jump.
                    self.assertAlmostEqual(max(values) - min(values), 6 if extension == "MIRROR" else 3, delta=0.002)

    def test_base_tile_atlas_respects_a_small_uv_cut_even_with_repeat_enabled(self):
        source = self.boards(0.06)
        self.texture(source, "REPEAT")
        for face in source.data.polygons:
            for i in face.loop_indices:
                uv = source.data.uv_layers.active.data[i].uv
                uv.x = 0.1 + uv.x / 8 + (0.025 if face.center.x >= 3 else 0)
                uv.y += 0.5
        _, _, levels = g.generate(
            bpy.context, [source], ratio=0.98, count=2, far_errors_by_source={source: {1: 0.035}},
        )[0]
        result = levels[1].data
        self.assertEqual(len(result.vertices), 12)
        self.assertEqual(
            {round(item.uv.x, 3) for loop, item in zip(result.loops, result.uv_layers.active.data)
             if result.vertices[loop.vertex_index].co.x == 3},
            {0.475, 0.5},
        )

    def test_material_border_and_marked_seam_stay_on_an_untextured_strip(self):
        source = self.boards(0.07, 0.07)
        mesh = source.data
        for name in ("Oak", "Iron"):
            mesh.materials.append(bpy.data.materials.new(name))
        for face in mesh.polygons:
            face.material_index = int(face.center.y < 0.5 and face.center.x >= 3)
        for edge in mesh.edges:
            edge.use_seam = all(mesh.vertices[v].co.x == 3 and mesh.vertices[v].co.y > 0.5 for v in edge.vertices)
        _, _, levels = g.generate(
            bpy.context, [source], ratio=0.98, count=2, far_errors_by_source={source: {1: 0.035}},
        )[0]
        result = levels[1].data
        self.assertEqual(len(result.vertices), 24)
        self.assertEqual(sum(edge.use_seam for edge in result.edges), 4)
        self.assertEqual(list(result.materials), list(mesh.materials))
        for face in result.polygons:
            xs = [result.vertices[i].co.x for i in face.vertices]
            self.assertFalse(min(xs) < 3 < max(xs))
            self.assertEqual(face.material_index, int(face.center.y < 0.5 and face.center.x >= 3))

    def test_uv_fold_is_rejected_locally_even_with_continuous_shared_edges(self):
        self.check_fold(s.Settings(far_error=0.03))

    def test_outer_shell_rejects_a_fold_even_without_uv_transfer(self):
        self.check_fold(s.Settings(far_error=0.03, outer_shell=True, surface_transfer=False))

    def check_fold(self, settings):
        source = self.boards(0.1, 0.1)
        # A continuous fold makes both ends map to u=0. Removing its
        # middle would leave a geometrically valid but UV-degenerate side.
        for face in source.data.polygons:
            if face.center.y < 0.5 and face.center.x >= 3 and abs(face.normal.x) < 0.5:
                for i in face.loop_indices:
                    uv = source.data.uv_layers.active.data[i].uv
                    uv.x = 6 - uv.x
        _, _, levels = g.generate(
            bpy.context, [source], ratio=0.98, count=2, settings_by_source={source: settings},
        )[0]
        result = levels[1]
        self.assertEqual(json.loads(result[g.REDUCTION_KEY])["straightened_parts"], 1)
        self.assertEqual(len([v for v in result.data.vertices if v.co.y < 0.5]), 28)
        self.assertEqual(len([v for v in result.data.vertices if v.co.y > 0.5]), 8)

    def test_bend_fallback_keeps_the_ends_and_strips_internal_data_without_transfer(self):
        source = self.boards(0.08)
        source.data.attributes.new(name="__lodgen_side_artist", type="INT", domain="FACE")
        source.vertex_groups.new(name="Keep").add([0], 1, "REPLACE")
        settings = s.Settings("THIN", protected_group="Keep", surface_transfer=False, far_error=0.03)
        _, _, levels = g.generate(
            bpy.context, [source], ratio=0.01, count=2, settings_by_source={source: settings},
        )[0]
        result = levels[1]
        report = json.loads(result[g.REDUCTION_KEY])
        self.assertTrue(report["limited"])
        self.assertEqual(report["actual_triangles"], 12)
        self.assertEqual(report["straightened_parts"], 1)
        self.assertEqual([group.name for group in result.vertex_groups], ["Keep"])
        self.assertEqual([w.weight for v in result.data.vertices for w in v.groups], [1])
        self.assertEqual([a.name for a in result.data.attributes if a.name.startswith("__lodgen_")],
                         ["__lodgen_side_artist"])
        self.assertTrue(all(mesh.users for mesh in bpy.data.meshes))

    def test_bad_post_collapse_uvs_fall_back_to_the_checked_chord(self):
        source = self.boards(0.08)
        transfer = appearance.Reference.transfer

        def damaged(ref, mesh, **kwargs):
            result = transfer(ref, mesh, **kwargs)
            if not kwargs.get("uv_only"):
                for item in mesh.uv_layers.active.data:
                    item.uv = (0, 0)
            return result

        with mock.patch.object(appearance.Reference, "transfer", damaged):
            _, _, levels = g.generate(
                bpy.context, [source], ratio=0.1, count=2, far_errors_by_source={source: {1: 0.03}},
            )[0]
        result = levels[1]
        report = json.loads(result[g.REDUCTION_KEY])
        self.assertIn("UV scale", report["reason"])
        self.assertEqual(report["actual_triangles"], 12)
        self.assertTrue(any(item.uv.x > 5 for item in result.data.uv_layers.active.data))
        self.assertFalse(any(attr.name.startswith("__lodgen_") for attr in result.data.attributes))
        self.assertFalse(result.vertex_groups)
        self.assertTrue(all(mesh.users for mesh in bpy.data.meshes))

    def test_texture_wrap_mode_invalidates_far_confirmation(self):
        source = self.boards(0.08)
        texture = self.texture(source, "MIRROR")
        _, _, levels = self.generate(source, count=2, ratio=1)
        settings = s.Settings(far_error=0.035)
        plan = r.prepare(bpy.context, source, 1, settings=settings)
        before = inventory(), source_record(levels[1])
        texture.extension = "CLIP"
        with self.assertRaisesRegex(g.GenerationError, "stale"):
            r.rebuild(bpy.context, source, 1, token=plan.token, confirmed=True, settings=settings)
        self.assertEqual(before, (inventory(), source_record(levels[1])))

    def test_invalid_far_schedule_fails_before_batch_allocation(self):
        first, second = self.boards(0.04), self.boards(0.1)
        before = inventory()
        for overrides in ({1: -0.02}, {1: 0.1}, {1: float("nan")}, {1: True}, {0: 0.03}, {4: 0.03}):
            with self.assertRaises(g.GenerationError):
                g.generate(bpy.context, [first, second], count=4, far_errors_by_source={second: overrides})
            self.assertEqual(before, inventory())

    def test_protection_and_atlas_boundaries_survive_the_bend_pass(self):
        source = self.boards(0.06, 0.06)
        mesh = source.data
        source.vertex_groups.new(name="Fixed").add([12], 1, "REPLACE")
        pin = tuple(mesh.vertices[12].co)
        for face in mesh.polygons:
            if face.center.y > 0.5 and face.center.x >= 3:
                for i in face.loop_indices:
                    mesh.uv_layers.active.data[i].uv.x += 0.4
        _, _, levels = g.generate(
            bpy.context, [source], ratio=0.98, count=2,
            settings_by_source={source: s.Settings("THIN", protected_group="Fixed", far_error=0.025)},
        )[0]
        result = levels[1]
        self.assertGreater(json.loads(result[g.REDUCTION_KEY])["straightened_parts"], 0)
        self.assertEqual([(tuple(v.co), w.weight) for v in result.data.vertices for w in v.groups], [(pin, 1)])
        self.assertEqual([group.name for group in result.vertex_groups], ["Fixed"])
        self.assertTrue(any(v.co.x == 3 and v.co.y > 0.5 for v in result.data.vertices))

    def test_error_or_mode_edit_invalidates_confirmation(self):
        source = self.boards(0.08)
        self.generate(source, count=4, ratio=1)
        entry = self.entry(source)
        entry.level_index = 4
        row = entry.levels[4]
        row.far_lod = True
        plan = r.prepare(bpy.context, source, 3, settings=ui._entry_settings(entry, 3))
        key = ui._selected_state(bpy.context)
        before = inventory()
        row.bend_error_percent = 1
        self.assertNotEqual(key, ui._selected_state(bpy.context))
        with self.assertRaisesRegex(g.GenerationError, "stale"):
            r.rebuild(bpy.context, source, 3, token=plan.token, confirmed=True, settings=ui._entry_settings(entry, 3))
        row.far_lod = False
        self.assertNotEqual(key, ui._selected_state(bpy.context))
        self.assertEqual(before, inventory())

    def test_bend_pass_exception_rolls_back_batch(self):
        source = self.boards(0.1)
        before = inventory(), source_record(source)
        with mock.patch.object(far, "_measure", side_effect=RuntimeError("Trial failed")):
            with self.assertRaisesRegex(RuntimeError, "Trial failed"):
                g.generate(bpy.context, [source], count=2, settings_by_source={source: s.Settings(far_error=0.025)})
        self.assertEqual(before, (inventory(), source_record(source)))
