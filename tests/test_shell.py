import json
from unittest import mock

import bpy
import numpy as np
from mathutils import Vector

from lod_gen import budgets, generation as g, main as ui, rebuild, shell, simplify as s
from test_generation import SceneTestCase, inventory, source_record


class ShellTests(SceneTestCase):
    def housing(self, *, wires=False):
        """A housing with raised keys. Only the undersides of the keys are buried."""
        vertices, faces = [], []
        boxes = [(0, 0, 0, 1, 1, 0.5)]
        boxes.extend((x, y, 0.5, 0.25, 0.2, 0.15) for x in (-0.5, 0.5) for y in (-0.5, 0.5))
        for x, y, z, w, h, d in boxes:
            offset = len(vertices)
            for dz in (-d, d):
                for dx, dy in ((-w, -h), (w, -h), (w, h), (-w, h)):
                    vertices.append((x + dx, y + dy, z + dz))
            for quad in ((0, 3, 2, 1), (4, 5, 6, 7), (0, 1, 5, 4),
                         (1, 2, 6, 5), (2, 3, 7, 6), (3, 0, 4, 7)):
                faces.append(tuple(offset + i for i in quad))
        mesh = bpy.data.meshes.new("Panels")
        edges = []
        if wires:
            # A wire joins two buried face centres. Another is independent.
            for index in (6, 12):
                quad = faces[index]
                center = len(vertices)
                vertices.append(tuple(np.mean([vertices[i] for i in quad], axis=0)))
                faces[index] = (quad[0], quad[1], center)
                faces.extend((quad[i], quad[(i + 1) % 4], center) for i in (1, 2, 3))
            edges = [(40, 41), (42, 43)]
            vertices.extend(((3, 0, 0), (3, 0, 1)))
        mesh.from_pydata(vertices, edges, faces)
        obj = bpy.data.objects.new("Housing", mesh)
        bpy.context.scene.collection.objects.link(obj)
        obj.scale = (-0.02, 0.03, 0.015)
        obj.rotation_euler = (0.32, 0.15, 0.46)
        mesh.materials.append(bpy.data.materials.new("A"))
        mesh.materials.append(bpy.data.materials.new("B"))
        mesh.uv_layers.new(name="Layout")
        mesh.attributes.new(name="ID", domain="FACE", type="INT")
        for face in mesh.polygons:
            face.material_index = int(face.index >= 6)
            mesh.attributes["ID"].data[face.index].value = face.index
            for i in face.loop_indices:
                mesh.uv_layers.active.data[i].uv = (i / 64, (i % 3) / 8)
        for edge in mesh.edges:
            edge.use_edge_sharp = True
        mesh.update()
        bpy.context.view_layer.update()
        return obj

    def test_ui_creates_an_opt_in_exterior_and_rebases_later_levels(self):
        source = self.housing()
        before = source_record(source)
        scene = bpy.context.scene
        scene.lodgen_props.iterations = 5
        entry = scene.lodgen_props.objects.add()
        entry.object_ref = source
        self.assertFalse(any(row.outer_shell for row in entry.levels))
        for row in entry.levels:
            if row.level > 0:
                row.remaining_percent = 87 if row.level == 3 else 100
        entry.levels[4].outer_shell = True
        self.assertEqual(bpy.ops.lodgen.generate_lods(), {"FINISHED"})
        self.assertEqual(source_record(source), before)
        root, = g.source_sets(scene, source)
        self.assertEqual(list(root[g.TRIANGLES_KEY]), [60, 60, 60, 52, 52])
        for level in range(5):
            obj = g.level_object(root, level)
            self.assertEqual(json.loads(obj[g.RECIPE_KEY]).get("outer_shell", False), level == 3)
            self.assertFalse(any(a.name.startswith("__lodgen_") for a in obj.data.attributes))
        target = g.level_object(root, 3)
        report = json.loads(target[g.REDUCTION_KEY])
        self.assertEqual(report["shell_triangles_saved"], 8)
        self.assertEqual(report["shell_coverage_loss"], 0)
        self.assertEqual(report["appearance_channels"], ["Layout"])
        self.assertFalse(report["appearance_transferred"])
        mesh = target.data
        self.assertEqual(len(s._parts(mesh)[0]), 5)
        self.assertEqual(list(mesh.materials), list(source.data.materials))
        self.assertTrue(all(e.use_edge_sharp for e in mesh.edges))
        ids = [item.value for item in mesh.attributes["ID"].data]
        self.assertEqual(set(ids), set(range(30)) - {6, 12, 18, 24})
        for face, parent in zip(mesh.polygons, ids):
            original = source.data.polygons[parent]
            self.assertEqual(face.material_index, original.material_index)
            self.assertEqual(
                [tuple(mesh.uv_layers.active.data[i].uv) for i in face.loop_indices],
                [tuple(source.data.uv_layers.active.data[i].uv) for i in original.loop_indices],
            )
        ui._sync_levels(entry, reset=True)
        self.assertEqual([row.level for row in entry.levels if row.outer_shell], [3])
        self.assertTrue(all(mesh.users for mesh in bpy.data.meshes))

    def test_rebuild_keeps_fixed_positions_and_other_snapshots(self):
        source = self.housing()
        source.vertex_groups.new(name="Anchors").add([8, 15, 23], 1, "REPLACE")
        _, _, levels = self.generate(source, count=4, ratio=1)
        others = [source, levels[0], levels[1], levels[3]]
        before = [source_record(o) for o in others]
        settings = s.Settings("THIN", "Anchors", surface_transfer=False, outer_shell=True)
        plan = rebuild.prepare(bpy.context, source, 2, 0.87, settings=settings)
        rebuild.rebuild(bpy.context, source, 2, 0.87, settings=settings, token=plan.token, confirmed=True)
        self.assertEqual([source_record(o) for o in others], before)
        self.assertEqual(json.loads(levels[2][g.REDUCTION_KEY])["shell_triangles_saved"], 8)
        result = levels[2].data
        self.assertEqual({tuple(v.co) for v in result.vertices if v.groups},
                         {tuple(v.co) for v in source.data.vertices if v.groups})
        self.assertEqual(len(s._parts(result)[1]), len(result.vertices))
        self.assertFalse(any(a.name.startswith("__lodgen_") for a in result.attributes))
        self.assertTrue(all(m.users for m in bpy.data.meshes))

    def test_only_newly_orphaned_wire_endpoints_are_cleaned(self):
        source = self.housing(wires=True)
        before = source_record(source)
        _, _, levels = g.generate(
            bpy.context, [source], count=2, ratio=0.82, shells_by_source={source: {1: True}},
        )[0]
        result = levels[1].data
        self.assertEqual(json.loads(levels[1][g.REDUCTION_KEY])["shell_triangles_saved"], 12)
        free = set(range(len(result.vertices))) - s._parts(result)[1]
        self.assertEqual({tuple(result.vertices[i].co) for i in free}, {(3, 0, 0), (3, 0, 1)})
        self.assertEqual([set(e.vertices) for e in result.edges if e.is_loose], [free])
        self.assertEqual(before, source_record(source))

    def test_subpixel_weld_keeps_the_fixed_endpoint_and_mirrored_uvs(self):
        # An octahedron with one edge split just below the top. The two
        # slivers can collapse without changing either side of the UV seam.
        mesh = bpy.data.meshes.new("Facets")
        ring = [(1, 0, 0), (0, 1, 0), (-1, 0, 0), (0, -1, 0)]
        vertices = ring + [(0, 0, 1), (0, 0, -1), (0.0005, 0, 0.9995)]
        faces = [(4, 6, 1), (6, 0, 1), (4, 1, 2), (4, 2, 3), (4, 3, 6), (6, 3, 0)]
        faces.extend((5, (i + 1) % 4, i) for i in range(4))
        mesh.from_pydata(vertices, [], faces)
        obj = bpy.data.objects.new("Gem", mesh)
        bpy.context.scene.collection.objects.link(obj)
        obj.vertex_groups.new(name="Tip").add([4], 1, "REPLACE")
        uv = mesh.uv_layers.new()
        for loop in mesh.loops:
            uv.data[loop.index].uv = mesh.vertices[loop.vertex_index].co.xy
        bpy.context.view_layer.update()
        settings = s.Settings(protected_group="Tip", outer_shell=True)
        _, _, levels = g.generate(bpy.context, [obj], count=2, ratio=0.8, settings_by_source={obj: settings})[0]
        result = levels[1].data
        report = json.loads(levels[1][g.REDUCTION_KEY])
        self.assertEqual(report["shell_triangles_saved"], 2)
        self.assertTrue(report["appearance_transferred"])
        self.assertEqual({tuple(v.co) for v in result.vertices}, set(vertices[:-1]))
        self.assertEqual([tuple(v.co) for v in result.vertices if v.groups], [(0, 0, 1)])
        for loop in result.loops:
            uv = result.uv_layers.active.data[loop.index].uv
            self.assertLess((uv - result.vertices[loop.vertex_index].co.xy).length, 1e-5)
        self.assertFalse(any(a.name.startswith("__lodgen_") for a in result.attributes))
        self.assertTrue(all(m.users for m in bpy.data.meshes))

    def test_open_v_and_thin_sheet_remain_visible_from_both_sides(self):
        mesh = bpy.data.meshes.new("Fold")
        mesh.from_pydata(
            [(-1, -1, 1), (-1, 1, 1), (0, -1, 0), (0, 1, 0), (1, -1, 1), (1, 1, 1),
             (1.1, -1, 1), (1.1, 1, 1), (1.11, 1, 1), (1.11, -1, 1)],
            [], [(0, 2, 3), (0, 3, 1), (2, 4, 5), (2, 5, 3), (6, 9, 8), (6, 8, 7)],
        )
        obj = bpy.data.objects.new("Fold", mesh)
        bpy.context.scene.collection.objects.link(obj)
        bpy.context.view_layer.update()
        _, _, levels = g.generate(bpy.context, [obj], count=2, ratio=0.5, shells_by_source={obj: {1: True}})[0]
        report = json.loads(levels[1][g.REDUCTION_KEY])
        self.assertTrue(report["shell_skipped"])
        self.assertEqual(len(s._parts(levels[1].data)[0]), 2)

    def test_visibility_eligibility_and_mode_are_bound_to_confirmation(self):
        source = self.housing()
        _, _, levels = self.generate(source, count=2, ratio=1)
        settings = s.Settings(outer_shell=True, surface_transfer=False)
        plan = rebuild.prepare(bpy.context, source, 1, settings=settings)
        before = inventory(), source_record(levels[1])
        with self.assertRaisesRegex(g.GenerationError, "stale"):
            rebuild.rebuild(bpy.context, source, 1, settings=s.Settings(surface_transfer=False),
                            token=plan.token, confirmed=True)
        mat = source.data.materials[0]
        shader = next(n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
        shader.inputs["Alpha"].default_value = 0.4
        with self.assertRaisesRegex(g.GenerationError, "stale"):
            rebuild.rebuild(bpy.context, source, 1, settings=settings, token=plan.token, confirmed=True)
        self.assertEqual(before, (inventory(), source_record(levels[1])))
        plan = rebuild.prepare(bpy.context, source, 1, settings=settings)
        rebuild.rebuild(bpy.context, source, 1, settings=settings, token=plan.token, confirmed=True)
        self.assertTrue(json.loads(levels[1][g.REDUCTION_KEY])["shell_skipped"])

    def test_independent_views_reject_a_missing_exterior_wall(self):
        bpy.ops.mesh.primitive_cube_add()
        source = bpy.context.object
        # Simulate a bad visibility estimate. A missing side must fail the
        # independent depth test even though all vertices and bounds survive.
        with mock.patch.object(shell, "_visibility", return_value=(np.zeros(12),) * 3):
            _, _, levels = g.generate(
                bpy.context, [source], count=2, ratio=0.84, shells_by_source={source: {1: True}},
            )[0]
        report = json.loads(levels[1][g.REDUCTION_KEY])
        self.assertTrue(report["shell_skipped"])
        self.assertGreater(report["attempts"], 0)
        self.assertTrue(all(m.users for m in bpy.data.meshes))

    def test_scattered_loss_restores_only_the_exposed_patch(self):
        source = self.housing()
        source.scale = (1, 1, 1)
        source.rotation_euler = (0, 0, 0)
        # Leave one free corner per box. Collapse cannot undercut the shell
        # by moving the corners, but the buried faces can still be removed.
        fixed = [v.index for v in source.data.vertices if v.index % 8]
        source.vertex_groups.new(name="Corners").add(fixed, 1, "REPLACE")
        bpy.context.view_layer.update()
        origins = {}

        def underestimate(surface):
            # Misclassify one exposed key top along with all four buried bases.
            for face in (7, 13):
                origins[face] = surface.centers[surface.faces == face].mean(axis=0) + (0, 0, 1)
            cost = np.where(np.isin(surface.faces, [6, 7, 12, 18, 24]), 0.0, 1.0)
            return cost, cost, cost

        def scattered_views(directions, size):
            # One percent of the rays land on the missing top. Each view is
            # admissible on its own but their aggregate must trigger a repair.
            grid = np.tile(origins[13], (size, size, 1))
            grid[::10, ::10] = origins[7]
            yield grid.reshape((-1, 3)).tolist(), Vector((0, 0, -1))

        with mock.patch.object(shell, "_visibility", underestimate), mock.patch.object(shell, "_views", scattered_views):
            _, _, levels = g.generate(
                bpy.context, [source], count=2, ratio=0.84,
                settings_by_source={source: s.Settings(protected_group="Corners", outer_shell=True)},
            )[0]
        report = json.loads(levels[1][g.REDUCTION_KEY])
        self.assertEqual(report["shell_triangles_saved"], 8)
        self.assertEqual(report["shell_coverage_loss"], 0)
        self.assertTrue(report["limited"])
        ids = {item.value for item in levels[1].data.attributes["ID"].data}
        self.assertEqual(ids, set(range(30)) - {6, 12, 18, 24})
        self.assertTrue(all(m.users for m in bpy.data.meshes))

    def test_transparent_object_override_and_custom_normals_use_regular_reduction(self):
        glass, custom = self.housing(), self.housing()
        slot = glass.material_slots[0]
        slot.link = "OBJECT"
        slot.material = bpy.data.materials.new("Override")
        shader = next(n for n in slot.material.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
        shader.inputs["Transmission Weight"].default_value = 1
        mesh = custom.data
        mesh.normals_split_custom_set([tuple(n.vector) for n in mesh.corner_normals])
        bpy.context.view_layer.update()
        sources = [glass, custom]
        before = [source_record(o) for o in sources]
        for obj, _, levels in g.generate(
            bpy.context, sources, count=2, ratio=0.87, shells_by_source={o: {1: True} for o in sources},
        ):
            report = json.loads(levels[1][g.REDUCTION_KEY])
            self.assertTrue(report["shell_skipped"])
            self.assertGreater(report["attempts"], 0)
            if obj == glass:
                self.assertEqual(levels[1].material_slots[0].material, slot.material)
            else:
                self.assertTrue(levels[1].data.has_custom_normals)
        self.assertEqual([source_record(o) for o in sources], before)

    def test_invalid_schedule_or_failure_rolls_back_whole_batch(self):
        first, second = self.sphere(), self.housing()
        before = inventory(), source_record(first), source_record(second)
        for schedule in ({1: 1}, {0: True}, {2: True}, {True: False}):
            with self.assertRaises(g.GenerationError):
                g.generate(bpy.context, [first, second], count=2, shells_by_source={second: schedule})
        with mock.patch.object(shell, "_coverage", side_effect=RuntimeError("BVH failed")):
            with self.assertRaisesRegex(RuntimeError, "BVH failed"):
                g.generate(bpy.context, [first, second], count=2, shells_by_source={second: {1: True}},
                           budgets_by_source={second: [budgets.Budget(0.87)]})
        self.assertEqual(before, (inventory(), source_record(first), source_record(second)))
