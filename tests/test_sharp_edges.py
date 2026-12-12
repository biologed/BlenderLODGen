import math

import bpy

from lod_gen import generation as g, rebuild, simplify
from test_generation import SceneTestCase, source_record


def marks(mesh):
    return tuple(edge.use_edge_sharp for edge in mesh.edges)


def boundaries(mesh):
    """Find boundaries from the fixture's panel IDs, independently of shading."""
    panels = mesh.attributes["Panel"].data
    sides = [set() for _ in mesh.edges]
    for face in mesh.polygons:
        for i in face.loop_indices:
            sides[mesh.loops[i].edge_index].add(panels[face.index].value)
    return {i for i, labels in enumerate(sides) if len(labels) == 2}


class SharpEdgeTests(SceneTestCase):
    def cylinder(self, *, mark=True):
        bpy.ops.mesh.primitive_cylinder_add(vertices=48, end_fill_type="TRIFAN")
        obj = bpy.context.object
        mesh = obj.data
        mesh.shade_smooth()
        panel = mesh.attributes.new(name="Panel", type="INT", domain="FACE")
        for face in mesh.polygons:
            panel.data[face.index].value = round(face.normal.z)
        if mark:
            for index in boundaries(mesh):
                mesh.edges[index].use_edge_sharp = True
        mesh.update()
        return obj

    def assert_rims(self, mesh):
        rims = boundaries(mesh)
        self.assertTrue(rims)
        self.assertTrue(all(mesh.edges[i].use_edge_sharp for i in rims))
        self.assertTrue(all(p.use_smooth for p in mesh.polygons))
        self.assertFalse(any(a.name.startswith("__lodgen_") for a in mesh.attributes))
        # A smooth cap sharing normals with the side wall darkens at its rim.
        for face in mesh.polygons:
            if abs(face.normal.z) > 0.99999:
                for i in face.loop_indices:
                    self.assertGreater(mesh.corner_normals[i].vector.dot(face.normal), 0.999)

    def test_collapse_restores_cap_boundaries_across_levels(self):
        obj = self.cylinder()
        before = source_record(obj), marks(obj.data)
        _, _, levels = self.generate(obj, ratio=0.6)
        self.assertEqual((source_record(obj), marks(obj.data)), before)
        self.assertEqual(marks(levels[0].data), before[1])
        for previous, result in zip(levels, levels[1:]):
            self.assertLess(g.triangle_count(result.data), g.triangle_count(previous.data))
            self.assert_rims(result.data)
            self.assertEqual({e.index for e in result.data.edges if e.use_edge_sharp}, boundaries(result.data))

    def test_rebuild_uses_the_previous_levels_hand_marked_rims(self):
        obj = self.cylinder(mark=False)
        _, _, levels = self.generate(obj, count=4, ratio=1)
        previous = levels[1].data
        for index in boundaries(previous):
            previous.edges[index].use_edge_sharp = True
        previous.update()
        peers = [obj, levels[0], levels[1], levels[3]]
        before = [(source_record(o), marks(o.data)) for o in peers]
        settings = simplify.Settings("THIN", surface_transfer=False)
        plan = rebuild.prepare(bpy.context, obj, 2, settings=settings)
        rebuild.rebuild(bpy.context, obj, 2, settings=settings, token=plan.token, confirmed=True)
        self.assertLess(g.triangle_count(levels[2].data), g.triangle_count(previous))
        self.assert_rims(levels[2].data)
        self.assertEqual(before, [(source_record(o), marks(o.data)) for o in peers])

    def test_isolated_mark_inside_one_smooth_region_stays_local(self):
        obj = self.cylinder(mark=False)

        def segment(mesh, edge):
            return frozenset(tuple(mesh.vertices[i].co) for i in edge.vertices)

        edge = next(e for e in obj.data.edges if len({co[2] for co in segment(obj.data, e)}) == 2)
        expected = segment(obj.data, edge)
        edge.use_edge_sharp = True
        obj.data.update()
        self.assertEqual(obj.data.calc_smooth_groups()[1], 1)
        _, _, levels = self.generate(obj)
        for level in levels[1:]:
            mesh = level.data
            self.assertLess(g.triangle_count(mesh), g.triangle_count(obj.data))
            self.assertEqual([segment(mesh, e) for e in mesh.edges if e.use_edge_sharp], [expected])
            self.assertFalse(level.vertex_groups)
            self.assertFalse(any(v.groups for v in mesh.vertices))

    def test_flat_cap_does_not_turn_its_inner_edges_sharp(self):
        obj = self.cylinder()
        for face in obj.data.polygons:
            face.use_smooth = face.normal.z < 0.5
        obj.data.update()
        _, _, levels = self.generate(obj)
        for level in levels[1:]:
            mesh = level.data
            panels = mesh.attributes["Panel"].data
            self.assertEqual({e.index for e in mesh.edges if e.use_edge_sharp}, boundaries(mesh))
            for face in mesh.polygons:
                self.assertEqual(face.use_smooth, panels[face.index].value != 1)

    def test_split_custom_normals_keep_their_sharp_fans(self):
        obj = self.cylinder()
        obj.data.normals_split_custom_set([(0, 0, 1)] * len(obj.data.loops))
        _, _, levels = self.generate(obj, ratio=0.6)
        for level in levels[1:]:
            self.assertTrue(level.data.has_custom_normals)
            self.assertGreater(min(n.vector.z for n in level.data.corner_normals), 0.99)

    def test_shallow_marked_fold_survives_without_hardening_unmarked_folds(self):
        vertices, faces, panels = [], [], []
        for y in range(17):
            for x in range(-4, 5):
                vertices.append((x, y, abs(x) * 0.05 + max(0, x - 2) * 1.5))
                if y and x > -4:
                    i = len(vertices) - 1
                    faces.append((i - 10, i - 9, i, i - 1))
                    panels.append(int(x > 0))
        mesh = bpy.data.meshes.new("Folded sheet")
        mesh.from_pydata(vertices, [], faces)
        mesh.shade_smooth()
        attr = mesh.attributes.new(name="Panel", type="INT", domain="FACE")
        attr.data.foreach_set("value", panels)
        for index in boundaries(mesh):
            mesh.edges[index].use_edge_sharp = True
        mesh.update()
        obj = bpy.data.objects.new("Fold", mesh)
        bpy.context.scene.collection.objects.link(obj)
        bpy.context.view_layer.update()
        settings = simplify.Settings("HARD_SURFACE", planar_angle=math.radians(10), surface_transfer=False)
        _, _, levels = g.generate(bpy.context, [obj], count=2, settings_by_source={obj: settings})[0]
        result = levels[1].data
        self.assertLess(len(result.vertices), len(mesh.vertices))
        self.assertTrue(boundaries(result))
        self.assertEqual({e.index for e in result.edges if e.use_edge_sharp}, boundaries(result))

    def test_deliberately_unmarked_smooth_input_stays_smooth(self):
        obj = self.cylinder(mark=False)
        _, _, levels = self.generate(obj)
        for level in levels:
            self.assertFalse(any(marks(level.data)))
            self.assertTrue(all(p.use_smooth for p in level.data.polygons))
