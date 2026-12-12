import json
from unittest import mock

import bpy
import numpy as np

from lod_gen import appearance as a
from lod_gen import budgets as b
from lod_gen import generation as g
from lod_gen import rebuild as r
from lod_gen import simplify as s
from test_generation import SceneTestCase, inventory, mesh_record, source_record


class AppearanceTests(SceneTestCase):
    def material(self, source, uv="SurfaceUV", color=""):
        material = bpy.data.materials.new("Test surface material")
        if material.node_tree is None:
            material.use_nodes = True
        nodes = material.node_tree.nodes
        shader = next(node for node in nodes if node.type == "BSDF_PRINCIPLED")
        mapping = nodes.new("ShaderNodeUVMap")
        mapping.uv_map = uv
        material.node_tree.links.new(mapping.outputs["UV"], shader.inputs["Base Color"])
        if color:
            paint = nodes.new("ShaderNodeVertexColor")
            paint.layer_name = color
            mix = nodes.new("ShaderNodeMixRGB")
            mix.blend_type = "MULTIPLY"
            mix.inputs[0].default_value = 1
            material.node_tree.links.new(mapping.outputs["UV"], mix.inputs[1])
            material.node_tree.links.new(paint.outputs["Color"], mix.inputs[2])
            material.node_tree.links.new(mix.outputs[0], shader.inputs["Base Color"])
        source.data.materials.append(material)
        return material

    def grid(self, color=False):
        bpy.ops.mesh.primitive_grid_add(x_subdivisions=9, y_subdivisions=9, size=2)
        source = bpy.context.object
        source.name = "TestSurface"
        mesh = source.data
        mesh.uv_layers.active.name = "SurfaceUV"
        if color:
            mesh.color_attributes.new(name="Paint", type="FLOAT_COLOR", domain="CORNER")
            colors = []
            for face in mesh.polygons:
                value = 0.2 if face.center.x < 0 else 0.8
                colors.extend([value, value, value, 1] * len(face.loop_indices))
            mesh.attributes["Paint"].data.foreach_set("color", colors)
        uv = []
        for loop in mesh.loops:
            position = mesh.vertices[loop.vertex_index].co
            uv.extend((position.x * 0.7 + 0.2, position.y * 0.4 - 0.1))
        mesh.attributes["SurfaceUV"].data.foreach_set("vector", uv)
        self.material(source, color="Paint" if color else "")
        return source

    def assert_affine_uv(self, obj, offset=0):
        mesh = obj.data
        uv = np.empty(len(mesh.loops) * 2, dtype=np.float64)
        mesh.attributes["SurfaceUV"].data.foreach_get("vector", uv)
        expected = [
            (mesh.vertices[loop.vertex_index].co.x * 0.7 + 0.2 + offset,
             mesh.vertices[loop.vertex_index].co.y * 0.4 - 0.1 + offset)
            for loop in mesh.loops
        ]
        np.testing.assert_allclose(uv.reshape((-1, 2)), expected, atol=2e-6, rtol=0)

    def assert_clean(self, obj):
        self.assertFalse(any(attr.name.startswith("__lodgen_") for attr in obj.data.attributes))
        self.assertFalse(any(group.name.startswith("__LODGen_") for group in obj.vertex_groups))

    def test_shader_channels_ignore_disconnected_old_uv_nodes(self):
        source = self.grid(color=True)
        material = source.data.materials[0]
        source.data.uv_layers.new(name="UnusedArchive")
        node = material.node_tree.nodes.new("ShaderNodeUVMap")
        node.uv_map = "UnusedArchive"
        self.assertEqual({channel.name for channel in a.channels_for(source.data, source)},
                         {"SurfaceUV", "Paint"})

    def test_affine_texture_phase_survives_three_derived_levels(self):
        source = self.grid()
        before = source_record(source)
        _, _, levels = g.generate(bpy.context, [source], ratio=0.5, count=4)[0]
        self.assertEqual(before, source_record(source))
        self.assertEqual(mesh_record(source.data), mesh_record(levels[0].data))
        for obj in levels[1:]:
            self.assert_affine_uv(obj)
            self.assert_clean(obj)
            self.assertTrue(json.loads(obj[g.REDUCTION_KEY])["appearance_transferred"])
        self.assertLess(g.triangle_count(levels[-1].data), g.triangle_count(source.data))
        self.assertTrue(all(mesh.users for mesh in bpy.data.meshes))

    def test_absolute_input_shortfall_carries_chart_provenance_to_later_levels(self):
        source = self.grid()
        _, _, levels = g.generate(
            bpy.context, [source], count=4,
            budgets_by_source={source: [b.Budget(0.25, True), b.Budget(0.75, True), b.Budget(0.125, True)]},
        )[0]
        self.assertIn("without upsampling", json.loads(levels[2][g.REDUCTION_KEY])["reason"])
        self.assertEqual(mesh_record(levels[1].data), mesh_record(levels[2].data))
        for obj in levels[1:]:
            self.assert_affine_uv(obj)
            self.assert_clean(obj)

    def test_coplanar_paint_border_is_fixed_without_groups_leaking(self):
        source = self.grid(color=True)
        before = source_record(source)
        reference = a.Reference(source.data, source)
        self.assertTrue(reference.locked_positions)
        _, _, levels = g.generate(bpy.context, [source], ratio=0.5, count=3)[0]
        self.assertEqual(before, source_record(source))
        for obj in levels[1:]:
            positions = {tuple(vertex.co) for vertex in obj.data.vertices}
            self.assertTrue(reference.locked_positions <= positions)
            self.assertEqual(len(obj.vertex_groups), 0)
            self.assertTrue(all(not vertex.groups for vertex in obj.data.vertices))
            self.assert_clean(obj)
            report = json.loads(obj[g.REDUCTION_KEY])
            self.assertGreater(report["appearance_vertices"], 0)
            self.assertEqual(report["protected_vertices"], 0)

    def test_auto_lock_preserves_existing_deform_groups(self):
        source = self.grid(color=True)
        source.vertex_groups.new(name="Unrelated").add(list(range(len(source.data.vertices))), 0.7, "REPLACE")
        _, _, levels = g.generate(bpy.context, [source], count=2)[0]
        target = levels[1]
        self.assertEqual([group.name for group in target.vertex_groups], ["Unrelated"])
        self.assertTrue(all(item.group == 0 for vertex in target.data.vertices for item in vertex.groups))
        self.assertTrue(all(abs(item.weight - 0.7) < 1e-6 for vertex in target.data.vertices for item in vertex.groups))
        self.assert_clean(target)

    def test_auto_locks_combine_with_the_users_fixed_group(self):
        source = self.grid(color=True)
        source.vertex_groups.new(name="Fixed").add([0], 1, "REPLACE")
        position = tuple(source.data.vertices[0].co)
        _, _, levels = g.generate(
            bpy.context, [source], count=2,
            settings_by_source={source: s.Settings(protected_group="Fixed")},
        )[0]
        self.assertIn(position, {tuple(vertex.co) for vertex in levels[1].data.vertices})
        self.assertEqual([group.name for group in levels[1].vertex_groups], ["Fixed"])
        self.assertTrue(all(item.group == 0 for vertex in levels[1].data.vertices for item in vertex.groups))
        report = json.loads(levels[1][g.REDUCTION_KEY])
        self.assertEqual(report["protected_vertices"], 1)
        self.assertGreater(report["appearance_vertices"], 0)
        self.assert_clean(levels[1])

    def test_scalar_and_vector_corner_shader_attributes_are_transferred(self):
        source = self.grid()
        mesh = source.data
        mesh.attributes.new(name="Signal", type="FLOAT", domain="CORNER")
        mesh.attributes.new(name="Origin", type="FLOAT_VECTOR", domain="CORNER")
        mesh.attributes["Signal"].data.foreach_set("value", [
            0.25 + 0.1 * mesh.vertices[loop.vertex_index].co.x for loop in mesh.loops
        ])
        mesh.attributes["Origin"].data.foreach_set("vector", [
            value for loop in mesh.loops for value in mesh.vertices[loop.vertex_index].co
        ])
        material = mesh.materials[0]
        shader = next(node for node in material.node_tree.nodes if node.type == "BSDF_PRINCIPLED")
        for name, output, target in (("Signal", "Fac", "Roughness"), ("Origin", "Vector", "Base Color")):
            node = material.node_tree.nodes.new("ShaderNodeAttribute")
            node.attribute_name = name
            material.node_tree.links.new(node.outputs[output], shader.inputs[target])
        reference = a.Reference(mesh, source)
        candidate = mesh.copy()
        reference.stamp(candidate)
        candidate.vertices[len(candidate.vertices) // 2].co.x += 0.07
        try:
            reference.transfer(candidate)
            for loop in candidate.loops:
                point = candidate.vertices[loop.vertex_index].co
                self.assertAlmostEqual(candidate.attributes["Signal"].data[loop.index].value,
                                       0.25 + 0.1 * point.x, places=5)
                np.testing.assert_allclose(candidate.attributes["Origin"].data[loop.index].vector,
                                           point, atol=1e-6, rtol=0)
        finally:
            bpy.data.meshes.remove(candidate)

    def test_unhandled_point_shader_attribute_is_reported_not_claimed_transferred(self):
        source = self.grid()
        source.data.attributes.new(name="PointSignal", type="FLOAT", domain="POINT")
        material = source.data.materials[0]
        shader = next(node for node in material.node_tree.nodes if node.type == "BSDF_PRINCIPLED")
        node = material.node_tree.nodes.new("ShaderNodeAttribute")
        node.attribute_name = "PointSignal"
        material.node_tree.links.new(node.outputs["Fac"], shader.inputs["Roughness"])
        _, _, levels = g.generate(bpy.context, [source], count=2)[0]
        report = json.loads(levels[1][g.REDUCTION_KEY])
        self.assertEqual(report["appearance_unhandled"], ["PointSignal (POINT/FLOAT)"])
        self.assertNotIn("PointSignal", report["appearance_channels"])
        self.assertIn("PointSignal", levels[1].data.attributes)

    def test_transfer_stays_in_carried_uv_chart_not_nearest_neighbor(self):
        mesh = bpy.data.meshes.new("AdjacentUVCharts")
        mesh.from_pydata(
            [(0, 0, 0), (1, 0, 0), (2, 0, 0), (0, 1, 0), (1, 1, 0), (2, 1, 0)],
            [], [(0, 1, 4, 3), (1, 2, 5, 4)],
        )
        source = bpy.data.objects.new("AdjacentUVCharts", mesh)
        bpy.context.scene.collection.objects.link(source)
        mesh.uv_layers.new(name="SurfaceUV")
        uv = []
        for face in mesh.polygons:
            for loop in face.loop_indices:
                point = mesh.vertices[mesh.loops[loop].vertex_index].co
                uv.extend((point.x + face.index * 10, point.y))
        mesh.attributes["SurfaceUV"].data.foreach_set("vector", uv)
        self.material(source)
        reference = a.Reference(mesh, source)
        candidate = mesh.copy()
        reference.stamp(candidate)
        candidate.vertices[1].co.x = 1.1
        candidate.vertices[4].co.x = 1.1
        candidate.attributes["SurfaceUV"].data.foreach_set("vector", [-9000] * (len(candidate.loops) * 2))
        try:
            reference.transfer(candidate)
            for face in candidate.polygons:
                for loop in face.loop_indices:
                    point = candidate.vertices[candidate.loops[loop].vertex_index].co
                    actual = candidate.attributes["SurfaceUV"].data[loop].vector
                    self.assertAlmostEqual(actual.x, point.x + face.index * 10, places=5)
                    self.assertAlmostEqual(actual.y, point.y, places=5)
        finally:
            bpy.data.meshes.remove(candidate)

    def ribbon(self, section, *, closed=False):
        vertices = [(x, y, z) for x, z in section for y in (0, 1)]
        faces = []
        for i in range(len(section) if closed else len(section) - 1):
            a, b = 2 * i, 2 * ((i + 1) % len(section))
            faces.append((a, b, b + 1, a + 1))
        mesh = bpy.data.meshes.new("Ribbon")
        mesh.from_pydata(vertices, [], faces)
        obj = bpy.data.objects.new("Ribbon", mesh)
        bpy.context.scene.collection.objects.link(obj)
        layer = mesh.uv_layers.new(name="SurfaceUV")
        for face in mesh.polygons:
            for corner, (u, v) in zip(face.loop_indices, ((0, 0), (1, 0), (1, 1), (0, 1))):
                layer.data[corner].uv = (0.1 + (face.index + u) * 0.07, v)
        self.material(obj)
        return obj

    def test_one_connected_uv_island_keeps_both_sides_of_its_unmarked_cut(self):
        # A sleeve unrolled into a single, non-tileable strip. The last quad
        # is closer to the moved corner, but is on the other side of the cut.
        obj = self.ribbon([(0, 0), (1, 0), (1, 1), (0, 1)], closed=True)
        ref = a.Reference(obj.data, obj)
        candidate = obj.data.copy()
        try:
            ref.stamp(candidate)
            candidate.vertices[0].co = (0.03, 0, 0.22)
            candidate.update()
            ref.transfer(candidate)
            uv = candidate.uv_layers.active.data
            self.assertAlmostEqual(uv[0].uv.x, 0.1 + 0.03 * 0.07, places=5)
            self.assertAlmostEqual(uv[13].uv.x, 0.1 + 3.78 * 0.07, places=5)
            self.assertEqual(tuple(uv[3].uv), tuple(obj.data.uv_layers.active.data[3].uv))
            self.assertEqual(tuple(uv[14].uv), tuple(obj.data.uv_layers.active.data[14].uv))
        finally:
            bpy.data.meshes.remove(candidate)

    def test_transfer_follows_the_original_side_of_a_folded_continuous_strip(self):
        # The two layers are part of the very same UV chart, even at the fold.
        obj = self.ribbon([(0, 0), (1, 0), (2, 0), (2, 0.05), (1, 0.05), (0, 0.05)])
        ref = a.Reference(obj.data, obj)
        candidate = obj.data.copy()
        try:
            ref.stamp(candidate)
            candidate.vertices[2].co = (1.1, 0, 0.04)
            candidate.update()
            ref.transfer(candidate)
            for corner in (1, 4):
                self.assertAlmostEqual(candidate.uv_layers.active.data[corner].uv.x, 0.1 + 1.1 * 0.07, places=5)
        finally:
            bpy.data.meshes.remove(candidate)

    def test_long_collapse_follows_a_changing_uv_gradient_beyond_the_carried_face(self):
        obj = self.ribbon([(i, 0) for i in range(6)])
        mesh = obj.data
        for loop in mesh.loops:
            x = mesh.vertices[loop.vertex_index].co.x
            mesh.uv_layers.active.data[loop.index].uv.x = x * x
        ref = a.Reference(mesh, obj)
        candidate = bpy.data.meshes.new("Reduced strip")
        try:
            # One remaining quad, carrying the first face's provenance.
            candidate.from_pydata([(0, 0, 0), (4.5, 0, 0), (4.5, 1, 0), (0, 1, 0)], [], [(0, 1, 2, 3)])
            candidate.uv_layers.new(name="SurfaceUV")
            ref.stamp(candidate)
            ref.transfer(candidate)
            for corner in (1, 2):
                self.assertAlmostEqual(candidate.uv_layers.active.data[corner].uv.x, (16 + 25) / 2)
        finally:
            bpy.data.meshes.remove(candidate)

    def test_missing_provenance_never_becomes_an_accepted_lod(self):
        source = self.grid()
        before = source_record(source)
        with mock.patch.object(a.Reference, "transfer", side_effect=a.TransferError("Injected missing provenance")):
            _, _, levels = g.generate(bpy.context, [source], count=2)[0]
        self.assertEqual(before, source_record(source))
        self.assertEqual(mesh_record(levels[1].data), mesh_record(source.data))
        self.assertFalse(json.loads(levels[1][g.REDUCTION_KEY])["appearance_transferred"])
        self.assertIn("kept full input", json.loads(levels[1][g.REDUCTION_KEY])["reason"])
        self.assert_clean(levels[1])
        self.assertTrue(all(mesh.users for mesh in bpy.data.meshes))

    def test_transfer_exception_rolls_back_whole_batch(self):
        source = self.grid(color=True)
        before = inventory(), source_record(source)
        with mock.patch.object(a.Reference, "transfer", side_effect=RuntimeError("Injected transfer failure")):
            with self.assertRaises(RuntimeError):
                g.generate(bpy.context, [source], count=3)
        self.assertEqual(before, (inventory(), source_record(source)))

    def test_nonfinite_shader_field_refused_without_leaks(self):
        source = self.grid()
        source.data.attributes["SurfaceUV"].data[0].vector.x = float("nan")
        before = inventory()
        with self.assertRaisesRegex(g.GenerationError, "non-finite"):
            g.generate(bpy.context, [source], count=3)
        self.assertEqual(before, inventory())

    def test_transfer_toggle_invalidates_rebuild_confirmation(self):
        source = self.grid()
        g.generate(bpy.context, [source], count=3)
        plan = r.prepare(bpy.context, source, 2)
        before = inventory()
        with self.assertRaisesRegex(g.GenerationError, "stale"):
            r.rebuild(
                bpy.context, source, 2, confirmed=True, token=plan.token,
                settings=s.Settings(surface_transfer=False),
            )
        self.assertEqual(before, inventory())

    def test_shader_uv_channel_change_invalidates_confirmation(self):
        source = self.grid()
        source.data.uv_layers.new(name="ArchiveUV")
        _, _, levels = g.generate(bpy.context, [source], count=3)[0]
        plan = r.prepare(bpy.context, source, 2)
        before = inventory(), source_record(levels[2])
        node = next(node for node in source.data.materials[0].node_tree.nodes if node.type == "UVMAP")
        node.uv_map = "ArchiveUV"
        with self.assertRaisesRegex(g.GenerationError, "stale"):
            r.rebuild(bpy.context, source, 2, confirmed=True, token=plan.token)
        self.assertEqual(before, (inventory(), source_record(levels[2])))

    def test_rebuild_uses_the_hand_edited_previous_level_not_old_lod0(self):
        source = self.grid()
        _, _, levels = g.generate(bpy.context, [source], count=3)[0]
        uv = levels[1].data.attributes["SurfaceUV"]
        values = np.empty(len(uv.data) * 2, dtype=np.float64)
        uv.data.foreach_get("vector", values)
        uv.data.foreach_set("vector", values + 3)
        peers = source_record(source), source_record(levels[0]), source_record(levels[1])
        plan = r.prepare(bpy.context, source, 2)
        r.rebuild(bpy.context, source, 2, confirmed=True, token=plan.token)
        self.assert_affine_uv(levels[2], offset=3)
        self.assertEqual(peers, (source_record(source), source_record(levels[0]), source_record(levels[1])))
        self.assert_clean(levels[2])

    def test_disabled_transfer_records_opt_out(self):
        source = self.grid(color=True)
        _, _, levels = g.generate(
            bpy.context, [source], count=2,
            settings_by_source={source: s.Settings(surface_transfer=False)},
        )[0]
        self.assertFalse(json.loads(levels[1][g.RECIPE_KEY])["surface_transfer"])
        self.assertEqual(json.loads(levels[1][g.REDUCTION_KEY])["appearance_channels"], [])
        self.assertEqual(json.loads(levels[1][g.REDUCTION_KEY])["appearance_vertices"], 0)
