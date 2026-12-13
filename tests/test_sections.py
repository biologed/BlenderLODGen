import json
import math
from unittest import mock

import bmesh
import bpy
from mathutils import Matrix
import numpy as np

from lod_gen import generation as g, main as ui, rebuild, sections, simplify
from test_generation import SceneTestCase, context_record, inventory, source_record


def report(obj):
    return json.loads(obj[g.REDUCTION_KEY])


def triangulate(mesh):
    bm = bmesh.new()
    try:
        bm.from_mesh(mesh)
        bmesh.ops.triangulate(bm, faces=list(bm.faces))
        bm.to_mesh(mesh)
        mesh.update()
    finally:
        bm.free()


class SectionTests(SceneTestCase):
    def chain(self, source, *modes, ratio=0.5):
        return g.generate(
            bpy.context, [source], ratio, len(modes) + 1,
            sections_by_source={source: dict(enumerate(modes, 1))},
        )[0][2]

    def assert_clean(self, mesh, closed=True):
        self.assertFalse(any(a.name.startswith("__lodgen_") for a in mesh.attributes))
        self.assertFalse(mesh.validate(clean_customdata=False))
        bm = bmesh.new()
        try:
            bm.from_mesh(mesh)
            self.assertTrue(all(v.is_manifold for v in bm.verts))
            if closed:
                self.assertTrue(all(e.is_contiguous for e in bm.edges))
        finally:
            bm.free()
        self.assertTrue(all(t.area > 1e-10 for t in mesh.loop_triangles))
        if mesh.uv_layers.active:
            uv = np.array([v.uv for v in mesh.uv_layers.active.data])
            t = uv[[tuple(t.loops) for t in mesh.loop_triangles]]
            self.assertTrue(np.all(abs(np.linalg.det(t[:, 1:] - t[:, :1])) > 1e-9))

    def test_planned_defaults_simplify_rotated_triangulated_cylinder_and_stop_at_box(self):
        bpy.ops.mesh.primitive_cylinder_add(vertices=16, depth=5)
        obj = bpy.context.object
        rot = Matrix.Rotation(0.7, 3, "Y") @ Matrix.Rotation(1.3, 3, "Z")
        for v in obj.data.vertices:
            v.co = rot @ v.co
        obj.data.update()
        for e in obj.data.edges:
            a, b = [obj.data.vertices[i].co for i in e.vertices]
            e.use_edge_sharp = e.use_seam = (a - b).length < 1
        triangulate(obj.data)
        scene = bpy.context.scene
        scene.lodgen_props.property_unset("decimation_scale")
        scene.lodgen_props.iterations = 4
        entry = scene.lodgen_props.objects.add()
        entry.object_ref = obj
        self.assertEqual([r.sections for r in entry.levels], ["OFF", "OFF", "RINGS", "COARSE", "COARSE"])
        entry.levels[4].far_lod = False
        before = source_record(obj), context_record()
        self.assertEqual(bpy.ops.lodgen.generate_lods(), {"FINISHED"})
        self.assertEqual(before, (source_record(obj), context_record()))
        root, = g.source_sets(scene, obj)
        self.assertEqual(list(root[g.TRIANGLES_KEY]), [60, 28, 12, 12])
        self.assertEqual(len(g.level_object(root, 0).data.polygons), 60)
        for i, n in enumerate((8, 4, 4), 1):
            m = g.level_object(root, i).data
            self.assert_clean(m)
            self.assertEqual(len(m.vertices), 2*n)
            self.assertEqual(len(m.polygons), n + 2)
            self.assertEqual(sum(e.use_edge_sharp for e in m.edges), 2*n)
            self.assertEqual(sum(e.use_seam for e in m.edges), 2*n)
            points = np.asarray([rot.transposed() @ v.co for v in m.vertices])
            np.testing.assert_allclose(abs(points[:, 2]), 2.5, atol=1e-5)
            first = points[points[:, 2] < 0, :2]
            second = points[points[:, 2] > 0, :2]
            np.testing.assert_allclose(first, second, atol=1e-5)
            lengths = np.linalg.norm(np.roll(first, 1, axis=0) - first, axis=1)
            self.assertLess(np.ptp(lengths), 1e-5)
        self.assertTrue(report(g.level_object(root, 3))["limited"])
        ui._sync_levels(entry, reset=True)
        self.assertEqual([r.sections for r in entry.levels][2:], ["RINGS", "COARSE", "COARSE"])

    def test_fan_and_open_ends(self):
        for fill, sides in (("NOTHING", 16), ("TRIFAN", 16), ("TRIFAN", 6), ("NGON", 5)):
            closed = fill != "NOTHING"
            bpy.ops.mesh.primitive_cylinder_add(vertices=sides, end_fill_type=fill)
            obj = bpy.context.object
            triangulate(obj.data)
            final = self.chain(obj, "RINGS", "COARSE")[-1]
            self.assert_clean(final.data, closed=closed)
            self.assertEqual(len(final.data.vertices), 8)
            self.assertEqual(len(final.data.polygons), 6 if closed else 4)
            self.assertTrue(all(len(p.vertices) == 4 for p in final.data.polygons))

    def test_distinct_cap_materials_mirrored_uv_and_custom_normals(self):
        bpy.ops.mesh.primitive_cylinder_add(vertices=16)
        obj = bpy.context.object
        mesh = obj.data
        for name in ("Side", "Top", "Bottom"):
            mesh.materials.append(bpy.data.materials.new(name))
        mesh.shade_smooth()
        normals = []
        for f in mesh.polygons:
            f.material_index = 0 if len(f.vertices) == 4 else 1 if f.normal.z > 0 else 2
            for v in f.vertices:
                x, y, _ = mesh.vertices[v].co
                normals.append(tuple(f.normal) if f.material_index else (x, y, 0))
        mesh.normals_split_custom_set(normals)
        for uv in mesh.uv_layers.active.data:
            uv.uv.x = 1 - uv.uv.x
        mesh.update()
        triangulate(mesh)
        before = source_record(obj)
        for level in self.chain(obj, "RINGS", "COARSE")[1:]:
            m = level.data
            self.assert_clean(m)
            self.assertEqual(list(m.materials), list(mesh.materials))
            self.assertTrue(m.has_custom_normals)
            self.assertEqual(report(level)["section_parts"], 1)
            self.assertEqual([f.material_index for f in m.polygons if f.normal.z > .99], [1])
            self.assertEqual([f.material_index for f in m.polygons if f.normal.z < -.99], [2])
            for f in m.polygons:
                for i in f.loop_indices:
                    self.assertGreater(m.corner_normals[i].vector.dot(f.normal), .6)
            uv = np.array([v.uv for v in m.uv_layers.active.data])
            for t in m.loop_triangles:
                q = uv[list(t.loops)]
                self.assertEqual(np.linalg.det(q[1:] - q[0]) > 0, t.material_index == 2)
        self.assertEqual(source_record(obj), before)

    def test_ambiguous_grid_and_internal_material_border_use_regular_profile(self):
        for variant in ("elliptical", "two materials", "another UV cut"):
            bpy.ops.mesh.primitive_cylinder_add(vertices=16)
            obj = bpy.context.object
            m = obj.data
            if variant == "elliptical":
                for v in m.vertices:
                    v.co.x *= .5
            elif variant == "two materials":
                m.materials.append(bpy.data.materials.new("A"))
                m.materials.append(bpy.data.materials.new("B"))
                for f in m.polygons:
                    f.material_index = int(f.center.x > .5)
            else:
                side = next(f for f in m.polygons if len(f.vertices) == 4)
                for i in side.loop_indices:
                    m.uv_layers.active.data[i].uv.y += 1
            m.update()
            triangulate(m)
            result = self.chain(obj, "COARSE")[-1]
            self.assertFalse(report(result)["sections_applied"], variant)
            self.assertGreater(report(result)["attempts"], 0)
            self.assertTrue(all(len(f.vertices) == 3 for f in result.data.polygons))

    def test_torus_keeps_whole_cross_sections_and_unmarked_uv_cut(self):
        bpy.ops.mesh.primitive_torus_add(major_segments=32, minor_segments=8)
        obj = bpy.context.object
        m = obj.data
        positions = m.attributes.new(name="Offset", type="FLOAT_VECTOR", domain="CORNER")
        for loop in m.loops:
            positions.data[loop.index].vector = m.vertices[loop.vertex_index].co + Matrix.Identity(3)[0]
        triangulate(m)
        before = source_record(obj)
        _, near, far = self.chain(obj, "RINGS", "COARSE")
        self.assertEqual(before, source_record(obj))
        for level, sides in ((near, 6), (far, 4)):
            m = level.data
            self.assert_clean(m)
            self.assertTrue(all(len(f.vertices) == 4 for f in m.polygons))
            self.assertEqual(report(level)["section_parts"], 1)
            p = np.array([v.co for v in m.vertices])
            angles = np.arctan2(p[:, 1], p[:, 0])
            for a in angles:
                self.assertEqual(np.count_nonzero(np.cos(angles - a) > .99999), sides)
            offsets = np.asarray([v.vector for v in m.attributes["Offset"].data])
            np.testing.assert_allclose(offsets, p[[l.vertex_index for l in m.loops]] + [1, 0, 0], atol=2e-6)
            uv = np.asarray([u.uv for u in m.uv_layers.active.data])
            self.assertTrue(all(np.ptp(uv[list(f.loop_indices)], axis=0).max() < .4 for f in m.polygons))

    def test_curved_sweep_preserves_end_centers_and_has_four_continuous_rails(self):
        points, faces = [], []
        sides, segments = 8, 24
        for i in range(segments + 1):
            t = math.pi * i / segments
            for j in range(sides):
                angle = math.tau * j / sides
                r = 2 + .12 * math.cos(angle)
                points.append((r * math.cos(t), r * math.sin(t), .12 * math.sin(angle)))
                if i:
                    a = (i - 1) * sides + j
                    b = (i - 1) * sides + (j + 1) % sides
                    faces.append((a, a+sides, b+sides, b))
        faces.extend([tuple(range(sides)), tuple(reversed(range(segments*sides, len(points))))])
        m = bpy.data.meshes.new("Bend")
        m.from_pydata(points, [], faces)
        m.shade_smooth()
        m.set_sharp_from_angle(angle=math.radians(65))
        m.update()
        obj = bpy.data.objects.new("Rail", m)
        bpy.context.scene.collection.objects.link(obj)
        bpy.context.view_layer.update()
        _, near, far = self.chain(obj, "RINGS", "COARSE")
        for level, count in ((near, 6), (far, 4)):
            m = level.data
            self.assert_clean(m)
            self.assertEqual(report(level)["section_parts"], 1)
            self.assertEqual(sum(e.use_edge_sharp for e in m.edges), 2 * count)
            p = np.asarray([v.co for v in m.vertices]).reshape(-1, count, 3)
            centers = p.mean(axis=1)
            np.testing.assert_allclose(centers[[0, -1]], [(2, 0, 0), (-2, 0, 0)], atol=1e-5)
            np.testing.assert_allclose(np.linalg.norm(centers, axis=1), 2, atol=.002)
            # Every rail maintains its phase around the bend, including both ends.
            self.assertLess(np.ptp(p[:, :, 2], axis=0).max(), 1e-5)

    def _panels(self, count=11):
        points, faces = [], []
        width = 3 * count
        for z, radius in ((0, 1), (2, 1.3)):
            for j in range(count):
                for shift in (-0.01, 0, 0.01):
                    a = math.tau * (j + shift) / count
                    r = radius if shift else radius - .002
                    points.append((r*math.cos(a), r*math.sin(a), z))
        for i in range(width):
            j = (i + 1) % width
            faces.append((i, j, j+width, i+width))
        faces.extend([tuple(reversed(range(width))), tuple(range(width, 2*width))])
        mesh = bpy.data.meshes.new("Grooved shell")
        mesh.from_pydata(points, [], faces)
        obj = bpy.data.objects.new("Anonymous", mesh)
        bpy.context.scene.collection.objects.link(obj)
        paint = mesh.color_attributes.new(name="Tint", type="FLOAT_COLOR", domain="CORNER")
        for f in mesh.polygons:
            intensity = 1 if f.index >= width or f.index % 3 == 2 else .1
            for i in f.loop_indices:
                paint.data[i].color = (intensity, intensity, intensity, 1)
        for edge in mesh.edges:
            edge.use_edge_sharp = edge.use_seam = True
        mat = bpy.data.materials.new("Paint")
        if not mat.node_tree:
            mat.use_nodes = True
        tree = mat.node_tree
        shader = next(n for n in tree.nodes if n.type == "BSDF_PRINCIPLED")
        tint = tree.nodes.new("ShaderNodeVertexColor")
        tint.layer_name = "Tint"
        tree.links.new(tint.outputs["Color"], shader.inputs["Base Color"])
        mesh.materials.append(mat)
        mesh.update()
        bpy.context.view_layer.update()
        return obj

    def test_coarse_removes_narrow_strips_without_pulling_tint_over_the_panel(self):
        obj = self._panels()
        triangulate(obj.data)
        before = source_record(obj)
        _, near, far = self.chain(obj, "RINGS", "COARSE")
        self.assertEqual(source_record(obj), before)
        self.assertEqual(g.triangle_count(near.data), g.triangle_count(obj.data))
        self.assertTrue(any(c.color[0] < .2 for c in near.data.attributes["Tint"].data))
        self.assertEqual(report(far)["panel_joints"], 11)
        self.assertEqual(len(far.data.vertices), 22)
        self.assertTrue(all(c.color[0] > .99 for c in far.data.attributes["Tint"].data))
        self.assertTrue(all(e.use_seam and e.use_edge_sharp for e in far.data.edges))
        self.assert_clean(far.data)

    def test_user_group_takes_priority_over_panel_removal(self):
        obj = self._panels()
        group = obj.vertex_groups.new(name="Pins")
        group.add([1], 1, "REPLACE")
        pin = tuple(obj.data.vertices[1].co)
        _, _, levels = g.generate(
            bpy.context, [obj], count=2,
            settings_by_source={obj: simplify.Settings(protected_group="Pins", sections="COARSE")},
        )[0]
        self.assertFalse(report(levels[1])["sections_applied"])
        self.assertIn(pin, [tuple(v.co) for v in levels[1].data.vertices if any(i.weight == 1 for i in v.groups)])
        self.assertEqual(levels[1].vertex_groups.keys(), ["Pins"])

    def test_sphere_poles_and_ico_terminal_boxes(self):
        bpy.ops.mesh.primitive_uv_sphere_add(segments=16, ring_count=8)
        sphere = bpy.context.object
        triangulate(sphere.data)
        levels = self.chain(sphere, "RINGS", "COARSE", "COARSE", "COARSE")
        for level in levels[1:-1]:
            self.assert_clean(level.data)
            self.assertTrue(any(len(f.vertices) == 4 for f in level.data.polygons))
            np.testing.assert_allclose([v.co.length for v in level.data.vertices], 1, atol=1e-4)
        ico = self.sphere(subdivisions=2)
        low = self.sphere(subdivisions=1)
        for box in (levels[-1], self.chain(ico, "RINGS", "COARSE")[-1], self.chain(low, "RINGS", "COARSE")[-1]):
            self.assert_clean(box.data)
            self.assertEqual(report(box)["sphere_boxes"], 1)
            self.assertEqual((len(box.data.vertices), len(box.data.polygons)), (8, 6))

    def test_small_sphere_with_material_retains_its_poles_and_chart(self):
        bpy.ops.mesh.primitive_uv_sphere_add(segments=8, ring_count=4)
        obj = bpy.context.object
        obj.data.materials.append(bpy.data.materials.new("Surface"))
        for v in obj.data.uv_layers.active.data:
            v.uv.x += 2
        obj.data.update()
        _, near, far = self.chain(obj, "RINGS", "COARSE")
        self.assert_clean(far.data)
        self.assertEqual(report(far)["sphere_boxes"], 0)
        self.assertTrue(all(v.uv.x > 1.99 for v in far.data.uv_layers.active.data))
        self.assertEqual(len(far.data.polygons), len(near.data.polygons))
        self.assertTrue(report(far)["limited"])

    def test_mixed_mesh_keeps_protected_group_and_quads_separate_from_collapse(self):
        bpy.ops.mesh.primitive_cylinder_add(vertices=16, location=(0, 0, 0))
        obj = bpy.context.object
        bpy.ops.mesh.primitive_grid_add(x_subdivisions=10, y_subdivisions=8, location=(6, 0, 0))
        obj.select_set(True)
        bpy.context.view_layer.objects.active = obj
        bpy.ops.object.join()
        group = obj.vertex_groups.new(name="Mount")
        pin = max(obj.data.vertices, key=lambda v: v.co.x)
        location = tuple(pin.co)
        group.add([pin.index], 1, "REPLACE")
        before = source_record(obj)
        _, _, levels = g.generate(
            bpy.context, [obj], settings_by_source={obj: simplify.Settings(protected_group="Mount")},
            sections_by_source={obj: {1: "RINGS", 2: "COARSE"}},
        )[0]
        self.assertEqual(before, source_record(obj))
        for level in levels[1:]:
            mesh = level.data
            self.assertTrue(all(len(f.vertices) >= 4 for f in mesh.polygons if f.center.x < 2))
            self.assertTrue(any(len(f.vertices) == 3 for f in mesh.polygons if f.center.x > 3))
            self.assertEqual(len(simplify._parts(mesh)[0]), 2)
            self.assertIn(location, [tuple(v.co) for v in mesh.vertices if any(i.weight == 1 for i in v.groups)])
            self.assertEqual(level.vertex_groups.keys(), ["Mount"])
            self.assert_clean(mesh, closed=False)

    def test_rebuild_uses_previous_level_and_rejects_changed_mode_or_failed_pass(self):
        bpy.ops.mesh.primitive_cylinder_add(vertices=16)
        source = bpy.context.object
        _, _, levels = self.generate(source, ratio=1)
        entry = bpy.context.scene.lodgen_props.objects.add()
        entry.object_ref = source
        self.assertTrue(all(row.sections == "OFF" for row in entry.levels))
        for v in levels[1].data.vertices:
            v.co.x += 3
        levels[1].data.update()
        settings = simplify.Settings(sections="COARSE")
        plan = rebuild.prepare(bpy.context, source, 2, .25, settings=settings)
        before = inventory(), [source_record(o) for o in [source] + levels]
        with self.assertRaisesRegex(g.GenerationError, "stale"):
            rebuild.rebuild(bpy.context, source, 2, .25, settings=simplify.Settings(sections="RINGS"),
                            confirmed=True, token=plan.token)
        with mock.patch.object(sections._Writer, "sweep", side_effect=RuntimeError("trial failed")):
            with self.assertRaisesRegex(RuntimeError, "trial failed"):
                rebuild.rebuild(bpy.context, source, 2, .25, settings=settings, confirmed=True, token=plan.token)
        self.assertEqual(before, (inventory(), [source_record(o) for o in [source] + levels]))
        rebuild.rebuild(bpy.context, source, 2, .25, settings=settings, confirmed=True, token=plan.token)
        self.assertEqual(before[1][:-1], [source_record(o) for o in [source] + levels[:-1]])
        self.assertAlmostEqual(np.mean([v.co.x for v in levels[2].data.vertices]), 3, places=5)
        self.assertEqual(len(levels[2].data.vertices), 8)

    def test_invalid_modes_rejected_before_allocation(self):
        source = self.sphere()
        before = inventory()
        for config in ({0: "COARSE"}, {1: "INVALID"}, {True: "OFF"}, {2: []}):
            with self.assertRaises(g.GenerationError):
                g.generate(bpy.context, [source], sections_by_source={source: config})
        self.assertEqual(before, inventory())
