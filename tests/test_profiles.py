import json
import math
import unittest
from unittest import mock

import bpy
import bmesh
from mathutils import Matrix
import numpy as np

from lod_gen import generation as g
from lod_gen import rebuild as r
from lod_gen import simplify as s
from test_generation import SceneTestCase, context_record, inventory, source_record


class ProfileTests(SceneTestCase):
    def generate_profile(self, source, settings, ratio=0.5, count=3):
        return g.generate(
            bpy.context, [source], ratio, count, settings_by_source={source: settings}
        )[0]

    def boxes(self):
        vertices, faces = [], []
        cube_faces = (
            (0, 3, 2, 1), (4, 5, 6, 7), (0, 1, 5, 4),
            (1, 2, 6, 5), (2, 3, 7, 6), (3, 0, 4, 7),
        )
        for center, scale in (((0, 0, 0), (1, 1, 1)), ((4, 0, 0), (1.5, 0.01, 0.02))):
            offset = len(vertices)
            for x, y, z in ((-1,-1,-1), (1,-1,-1), (1,1,-1), (-1,1,-1),
                            (-1,-1,1), (1,-1,1), (1,1,1), (-1,1,1)):
                vertices.append((center[0]+x*scale[0], center[1]+y*scale[1], center[2]+z*scale[2]))
            faces.extend(tuple(offset + index for index in face) for face in cube_faces)
        mesh = bpy.data.meshes.new("Parts")
        mesh.from_pydata(vertices, [], faces)
        source = bpy.data.objects.new("Parts", mesh)
        bpy.context.scene.collection.objects.link(source)
        bpy.context.view_layer.update()
        return source

    def assert_no_private_attributes(self, obj, source_names):
        self.assertFalse(any(
            attribute.name.startswith("__lodgen_") and attribute.name not in source_names
            for attribute in obj.data.attributes
        ))

    def test_general_remains_the_default(self):
        source = self.sphere(subdivisions=4)
        _, root, levels = self.generate(source)
        self.assertEqual(list(root[g.TRIANGLES_KEY]), [1280, 640, 320])
        self.assertEqual(json.loads(levels[1][g.RECIPE_KEY])["profile"], "GENERAL")

    def test_thin_keeps_parts_and_reports_larger_budget(self):
        source = self.boxes()
        before = source_record(source), context_record()
        source_names = {attribute.name for attribute in source.data.attributes}
        _, root, levels = self.generate_profile(source, s.Settings("THIN"), ratio=0.01, count=2)
        report = json.loads(levels[1][g.REDUCTION_KEY])
        self.assertEqual(len(s._parts(levels[1].data)[0]), 2)
        self.assertTrue(report["limited"])
        self.assertGreater(report["actual_triangles"], report["requested_triangles"])
        self.assertEqual(report["guarded_components"], 2)
        self.assertLessEqual(report["attempts"], 4)
        self.assertEqual(before, (source_record(source), context_record()))
        self.assert_no_private_attributes(levels[1], source_names)
        self.assertTrue(all(mesh.users for mesh in bpy.data.meshes))

    def test_hard_surface_planar_pass_on_grid(self):
        bpy.ops.mesh.primitive_grid_add(x_subdivisions=12, y_subdivisions=12, size=2)
        source = bpy.context.object
        before = source_record(source)
        _, root, levels = self.generate_profile(source, s.Settings("HARD_SURFACE"), count=2)
        report = json.loads(levels[1][g.REDUCTION_KEY])
        self.assertTrue(report["planar_applied"])
        self.assertLess(g.triangle_count(levels[1].data), g.triangle_count(source.data))
        self.assertEqual(before, source_record(source))
        self.assert_no_private_attributes(levels[1], {a.name for a in source.data.attributes})

    def test_fully_protected_vertices_are_fixed_not_merely_biased(self):
        source = self.sphere()
        source.vertex_groups.new(name="Fixed").add(list(range(len(source.data.vertices))), 1, "REPLACE")
        positions = {tuple(vertex.co) for vertex in source.data.vertices}
        _, root, levels = self.generate_profile(
            source, s.Settings(protected_group="Fixed"), ratio=0.05, count=2
        )
        self.assertEqual({tuple(vertex.co) for vertex in levels[1].data.vertices}, positions)
        report = json.loads(levels[1][g.REDUCTION_KEY])
        self.assertEqual(report["protected_vertices"], len(positions))
        self.assertTrue(report["limited"])
        self.assertIn("vertices are fixed", report["reason"])
        plan = r.prepare(bpy.context, source, 1, settings=s.Settings(protected_group="Fixed"))
        self.assertEqual(plan.all_fixed, len(positions))
        self.assertEqual(r._mesh_digest(levels[0].data), r._mesh_digest(levels[1].data))
        self.assertEqual([group.name for group in levels[1].vertex_groups], ["Fixed"])
        self.assert_no_private_attributes(levels[1], {a.name for a in source.data.attributes})

    def sphere_with_beam(self):
        source = self.sphere(subdivisions=4)
        bm = bmesh.new()
        try:
            bm.from_mesh(source.data)
            bmesh.ops.create_cube(
                bm, size=2, matrix=Matrix.Translation((3, 0, 0)) @ Matrix.Diagonal((0.3, 0.001, 0.005, 1)),
            )
            bm.to_mesh(source.data)
        finally:
            bm.free()
        source.vertex_groups.new(name="Fixed").add([0], 1, "REPLACE")
        return source

    def test_one_thin_beam_does_not_block_reducing_the_rest_of_a_mesh(self):
        source = self.sphere_with_beam()
        beam = {tuple(v.co) for v in source.data.vertices if v.co.x > 2}
        self.assertEqual(len(beam), 8)
        fixed = tuple(source.data.vertices[0].co)
        _, _, levels = self.generate(source, ratio=1, count=2)
        before = source_record(source), source_record(levels[0])
        for profile in ("THIN", "HARD_SURFACE"):
            with self.subTest(profile=profile):
                settings = s.Settings(profile, protected_group="Fixed", surface_transfer=False)
                plan = r.prepare(bpy.context, source, 1, settings=settings)
                result = r.rebuild(bpy.context, source, 1, settings=settings, token=plan.token, confirmed=True)
                mesh = levels[1].data
                self.assertLessEqual(result.triangles, plan.requested_triangles)
                self.assertEqual(len(s._parts(mesh)[0]), 2)
                self.assertEqual({tuple(v.co) for v in mesh.vertices if v.co.x > 2}, beam)
                self.assertEqual([group.name for group in levels[1].vertex_groups], ["Fixed"])
                self.assertEqual([(tuple(v.co), w.weight) for v in mesh.vertices for w in v.groups], [(fixed, 1)])
                self.assert_no_private_attributes(levels[1], set())
                self.assertEqual(before, (source_record(source), source_record(levels[0])))

    def test_relative_lod2_can_reach_75_percent_with_the_beam_pinned(self):
        source = self.sphere_with_beam()
        _, root, levels = self.generate(source, ratio=1, count=4)
        peers = (source, levels[0], levels[1], levels[3])
        before = [source_record(obj) for obj in peers]
        settings = s.Settings("HARD_SURFACE", protected_group="Fixed")
        plan = r.prepare(bpy.context, source, 2, 0.75, settings=settings)
        result = r.rebuild(bpy.context, source, 2, 0.75, settings=settings, token=plan.token, confirmed=True)
        report = json.loads(levels[2][g.REDUCTION_KEY])
        self.assertEqual(plan.requested_triangles, 969)
        # A closed triangulated surface can lose two triangles per collapse.
        self.assertIn(result.triangles, (968, 969))
        self.assertEqual(root[g.TRIANGLES_KEY][2], result.triangles)
        self.assertFalse(result.limited)
        self.assertEqual(result.reason, "")
        self.assertTrue(report["appearance_transferred"])
        self.assertEqual(
            {tuple(v.co) for v in levels[2].data.vertices if v.co.x > 2},
            {tuple(v.co) for v in levels[1].data.vertices if v.co.x > 2},
        )
        self.assertEqual(before, [source_record(obj) for obj in peers])
        self.assert_no_private_attributes(levels[2], set())
        self.assertTrue(all(mesh.users for mesh in bpy.data.meshes))

    def test_failed_tighter_transfer_keeps_the_valid_reduced_mesh(self):
        source = self.sphere_with_beam()
        target = int(g.triangle_count(source.data) * 0.75)
        transfer = s.appearance.Reference.transfer

        def reject_tighter(reference, mesh):
            if g.triangle_count(mesh) <= target:
                raise s.appearance.TransferError("Invalid trial UVs")
            return transfer(reference, mesh)

        with mock.patch.object(s.appearance.Reference, "transfer", reject_tighter):
            _, _, levels = self.generate_profile(source, s.Settings("THIN"), ratio=0.75, count=2)
        report = json.loads(levels[1][g.REDUCTION_KEY])
        self.assertTrue(report["limited"])
        self.assertEqual(report["reason"], "Invalid trial UVs")
        self.assertTrue(report["appearance_transferred"])
        self.assertLess(target, g.triangle_count(levels[1].data))
        self.assertLess(g.triangle_count(levels[1].data), g.triangle_count(levels[0].data))
        self.assertEqual([group.name for group in levels[1].vertex_groups], ["Fixed"])
        self.assert_no_private_attributes(levels[1], set())
        self.assertTrue(all(mesh.users for mesh in bpy.data.meshes))

    def test_partial_protection_still_reduces_the_unprotected_region(self):
        source = self.sphere()
        source.vertex_groups.new(name="Fixed").add([0], 1, "REPLACE")
        position = tuple(source.data.vertices[0].co)
        before = source_record(source)
        _, root, levels = self.generate_profile(
            source, s.Settings(protected_group="Fixed"), count=2
        )
        self.assertIn(position, {tuple(vertex.co) for vertex in levels[1].data.vertices})
        self.assertLess(g.triangle_count(levels[1].data), g.triangle_count(source.data))
        self.assertEqual(before, source_record(source))

    def test_exhausted_guards_keep_full_input_and_clean_all_trials(self):
        bpy.ops.mesh.primitive_grid_add(x_subdivisions=8, y_subdivisions=8, size=2)
        source = bpy.context.object
        before = source_record(source)
        with mock.patch.object(s._Guard, "check", side_effect=[""] + ["Injected guard failure"] * 4):
            _, root, levels = self.generate_profile(source, s.Settings("HARD_SURFACE"), count=2)
        report = json.loads(levels[1][g.REDUCTION_KEY])
        self.assertEqual(report["attempts"], 4)
        self.assertFalse(report["planar_applied"])
        self.assertEqual(report["actual_triangles"], g.triangle_count(source.data))
        self.assertTrue(report["limited"])
        self.assertIn("kept full input", report["reason"])
        self.assertEqual(before, source_record(source))
        self.assertEqual(len(bpy.data.meshes), 3)
        self.assertTrue(all(mesh.users for mesh in bpy.data.meshes))
        self.assert_no_private_attributes(levels[1], {a.name for a in source.data.attributes})

    def test_missing_empty_and_fractional_groups_refused_before_allocation(self):
        source = self.sphere()
        for name, weight in (("Empty", None), ("Fractional", 0.7)):
            group = source.vertex_groups.new(name=name)
            if weight is not None:
                group.add([0], weight, "REPLACE")
        for group in ("Missing", "Empty", "Fractional"):
            before = inventory(), source_record(source)
            with self.assertRaises(g.GenerationError):
                self.generate_profile(source, s.Settings(protected_group=group))
            self.assertEqual(before, (inventory(), source_record(source)))

    def test_each_source_has_its_own_recipe(self):
        first = self.sphere("General")
        second = self.boxes()
        results = g.generate(
            bpy.context, [first, second], ratio=0.1, count=2,
            settings_by_source={first: s.Settings(), second: s.Settings("THIN")},
        )
        self.assertEqual(json.loads(results[0][2][1][g.RECIPE_KEY])["profile"], "GENERAL")
        self.assertEqual(json.loads(results[1][2][1][g.RECIPE_KEY])["profile"], "THIN")
        self.assertEqual(len(s._parts(results[1][2][1].data)[0]), 2)

    def test_profile_and_protection_change_invalidates_confirmation(self):
        source = self.sphere()
        source.vertex_groups.new(name="Fixed").add(list(range(len(source.data.vertices))), 1, "REPLACE")
        _, root, levels = self.generate(source)
        plan = r.prepare(bpy.context, source, 2, settings=s.Settings())
        before = inventory(), source_record(levels[2])
        for settings in (s.Settings("THIN"), s.Settings(protected_group="Fixed")):
            with self.assertRaisesRegex(g.GenerationError, "stale"):
                r.rebuild(bpy.context, source, 2, confirmed=True, token=plan.token, settings=settings)
            self.assertEqual(before, (inventory(), source_record(levels[2])))

    def test_rebuild_records_recipe_and_guard_report(self):
        source = self.boxes()
        _, root, levels = self.generate(source, ratio=1)
        settings = s.Settings("THIN")
        plan = r.prepare(bpy.context, source, 2, 0.01, settings=settings)
        peers = source_record(levels[0]), source_record(levels[1])
        result = r.rebuild(bpy.context, source, 2, 0.01, confirmed=True, token=plan.token, settings=settings)
        self.assertTrue(result.limited)
        self.assertEqual(json.loads(levels[2][g.RECIPE_KEY])["profile"], "THIN")
        self.assertEqual(json.loads(levels[2][g.REDUCTION_KEY])["actual_triangles"], result.triangles)
        self.assertEqual(peers, (source_record(levels[0]), source_record(levels[1])))
        self.assertTrue(all(mesh.users for mesh in bpy.data.meshes))

    def test_rotated_thin_component_uses_input_oriented_axes(self):
        source = self.boxes()
        matrix = Matrix.Rotation(0.7, 4, "Z")
        for vertex in source.data.vertices:
            vertex.co = matrix @ vertex.co
        settings = s.Settings("THIN", bounds_error=0.05)
        guard = s._Guard(source.data, source, settings)
        _, root, levels = self.generate_profile(source, settings, ratio=0.1, count=2)
        # Reconstruct identities by component position only for this separated fixture.
        parts, _ = s._parts(levels[1].data)
        positions = s._positions(levels[1].data)
        self.assertEqual(len(parts), 2)
        for input_indices, output_indices in zip(guard.parts, parts):
            input_points = guard.positions[input_indices]
            output_points = positions[output_indices]
            center = input_points.mean(axis=0)
            _, axes = np.linalg.eigh((input_points-center).T @ (input_points-center))
            before = (input_points-center) @ axes
            after = (output_points-center) @ axes
            tolerance = np.maximum(np.ptp(before, axis=0)*0.05, 2e-6)
            self.assertTrue(np.all(np.abs(before.min(axis=0)-after.min(axis=0)) <= tolerance))
            self.assertTrue(np.all(np.abs(before.max(axis=0)-after.max(axis=0)) <= tolerance))

    def test_invalid_settings_rejected(self):
        source = self.sphere()
        settings = (
            s.Settings("GUESS_WOOD"), s.Settings(bounds_error=-0.1),
            s.Settings(bounds_error=0.5), s.Settings(planar_angle=math.pi),
            s.Settings(planar_angle=float("nan")),
        )
        before = inventory()
        for recipe in settings:
            with self.assertRaises(g.GenerationError):
                self.generate_profile(source, recipe)
            self.assertEqual(before, inventory())

    def test_user_attributes_with_similar_names_are_not_removed(self):
        source = self.boxes()
        source.data.attributes.new(name="__lodgen_parts_artist", type="INT", domain="POINT")
        _, root, levels = self.generate_profile(source, s.Settings("THIN"), count=2)
        self.assertIn("__lodgen_parts_artist", levels[1].data.attributes)
        self.assert_no_private_attributes(levels[1], {a.name for a in source.data.attributes})

    def test_profile_metadata_rolled_back_after_commit_error(self):
        source = self.sphere()
        _, root, levels = self.generate(source)
        metadata = {key: levels[2].get(key) for key in (g.RECIPE_KEY, g.REDUCTION_KEY)}
        settings = s.Settings("THIN")
        token = r.prepare(bpy.context, source, 2, settings=settings).token
        before = inventory(), source_record(levels[2])
        original = r._record_rebuild

        def fail(*args):
            original(*args)
            raise RuntimeError("Injected profile commit failure")

        with mock.patch.object(r, "_record_rebuild", side_effect=fail):
            with self.assertRaises(RuntimeError):
                r.rebuild(bpy.context, source, 2, confirmed=True, token=token, settings=settings)
        self.assertEqual(before, (inventory(), source_record(levels[2])))
        self.assertEqual(metadata, {key: levels[2].get(key) for key in metadata})

    def test_rna_entry_defaults_and_operator_profile_flow(self):
        source = self.boxes()
        entry = bpy.context.scene.lodgen_props.objects.add()
        entry.object_ref = source
        entry.profile = "THIN"
        bpy.context.scene.lodgen_list_index = 0
        bpy.context.scene.lodgen_props.decimation_scale = 0.05
        self.assertEqual(bpy.ops.lodgen.generate_lods(), {"FINISHED"})
        root = g.source_sets(bpy.context.scene, source)[0]
        levels = sorted(root.all_objects, key=lambda obj: obj[g.LEVEL_KEY])
        self.assertEqual(json.loads(levels[1][g.RECIPE_KEY])["profile"], "THIN")
        self.assertEqual(entry.protected_group, "")
