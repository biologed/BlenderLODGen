from unittest import mock

import bpy
import numpy as np

from lod_gen import bake, generation as g, main as ui, materials as m, rebuild as r
from test_generation import SceneTestCase, context_record, inventory, source_record


def resources():
    return inventory(), {
        kind: {(v.as_pointer(), v.name) for v in getattr(bpy.data, kind)}
        for kind in ("materials", "images")
    }


class MaterialTests(SceneTestCase):
    def panels(self, count=3, *, uvs=1):
        vertices, faces = [], []
        for i in range(count):
            x = 1.5 * i
            vertices.extend(((x, 0, 0), (x + 1, 0, 0), (x + 1, 1, 0), (x, 1, 0)))
            faces.append(tuple(range(4 * i, 4 * i + 4)))
        mesh = bpy.data.meshes.new("Panels")
        mesh.from_pydata(vertices, [], faces)
        source = bpy.data.objects.new("Panels", mesh)
        bpy.context.scene.collection.objects.link(source)
        for i in range(uvs):
            layer = mesh.uv_layers.new(name=f"Map{i}")
            layer.data.foreach_set("uv", [0, 0, 1, 0, 1, 1, 0, 1] * count)
        for i in range(count):
            mat = bpy.data.materials.new(f"Paint {i}")
            shader = self.bsdf(mat)
            shader.inputs["Base Color"].default_value = (1, 0, 0, 1) if i < 2 else (0, 1, 0, 1)
            mesh.materials.append(mat)
            mesh.polygons[i].material_index = i
        mesh.normals_split_custom_set([(0, 0, 1)] * len(mesh.loops))
        source.vertex_groups.new(name="Pins").add([0], 1, "REPLACE")
        bpy.context.view_layer.update()
        return source

    def bsdf(self, mat):
        return next(n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED")

    def texture(self, mat, image=None, *, wrap="REPEAT"):
        tree = mat.node_tree
        tex = tree.nodes.new("ShaderNodeTexImage")
        if not image:
            image = bpy.data.images.new("Color", width=256, height=128, alpha=True)
            values = np.ones((128, 256, 4), dtype=np.float32)
            values[:, ::2, :3] = 0
            image.pixels.foreach_set(values.ravel())
            image.update()
        tex.image = image
        tex.extension = wrap
        uv = tree.nodes.new("ShaderNodeUVMap")
        uv.uv_map = "Map0"
        tree.links.new(uv.outputs[0], tex.inputs["Vector"])
        tree.links.new(tex.outputs["Color"], self.bsdf(mat).inputs["Base Color"])
        return tex

    def change(self, source, mode, size=128, level=2):
        settings = m.Settings(mode, size)
        plan = r.prepare_materials(bpy.context, source, level, settings)
        warning = r.update_materials(
            bpy.context, source, level, settings, token=plan.token, confirmed=True,
        )
        self.assertFalse(warning)
        return plan

    def test_merge_and_restore_preserve_geometry_hand_edits_and_unused_slots(self):
        source = self.panels()
        source.data.materials.append(None)
        _, root, levels = self.generate(source, ratio=1, count=4)
        target = levels[2]
        target.active_material_index = 2
        target.data.vertices[0].co.z = 0.125
        target.data.uv_layers.active.data[0].uv.x = 0.45
        before = r._mesh_digest(target.data)
        peers = [source, levels[0], levels[1], levels[3]]
        other = [source_record(o) for o in peers]
        counts = list(root[g.TRIANGLES_KEY])
        initial = context_record()
        self.assertEqual(self.change(source, "MERGE").after, 2)
        self.assertEqual(len(target.material_slots), 2)
        self.assertEqual([p.material_index for p in target.data.polygons], [0, 0, 1])
        self.assertEqual(target.data.vertices[0].co.z, 0.125)
        self.assertEqual(list(root[g.TRIANGLES_KEY]), counts)
        self.assertEqual(self.change(source, "KEEP").after, 3)
        self.assertEqual(target.active_material_index, 2)
        self.assertEqual(before, r._mesh_digest(target.data))
        self.assertEqual(initial, context_record())
        self.assertEqual(other, [source_record(o) for o in peers])

    def test_deleting_an_optimized_level_cleans_only_its_generated_assets(self):
        source = self.panels(2)
        self.texture(source.data.materials[0])
        self.generate(source, ratio=1)
        originals = set(bpy.data.materials), set(bpy.data.images)
        self.change(source, "ATLAS")
        self.assertGreater(len(bpy.data.images), len(originals[1]))
        g.preview(bpy.context, source, 2)
        plan = r.prepare_delete(bpy.context, source, 2)
        self.assertFalse(r.delete_level(bpy.context, source, 2, token=plan.token, confirmed=True))
        self.assertEqual(originals, (set(bpy.data.materials), set(bpy.data.images)))

    def test_simplify_shares_one_resized_copy_filters_in_linear_light_and_strips_bump(self):
        source = self.panels(2)
        tex = self.texture(source.data.materials[0])
        self.texture(source.data.materials[1], tex.image)
        mat = source.data.materials[0]
        bump = mat.node_tree.nodes.new("ShaderNodeBump")
        mat.node_tree.links.new(bump.outputs[0], self.bsdf(mat).inputs["Normal"])
        _, _, levels = self.generate(source, ratio=1)
        prior = m.fingerprint(source.data.materials)
        nimages, nmats = len(bpy.data.images), len(bpy.data.materials)
        self.assertEqual(self.change(source, "SIMPLIFY").after, 1)
        result = levels[2].data.materials[0]
        self.assertNotEqual(result, mat)
        self.assertFalse(self.bsdf(result).inputs["Normal"].is_linked)
        texture = next(n.image for n in result.node_tree.nodes if n.type == "TEX_IMAGE")
        self.assertEqual(tuple(texture.size), (128, 64))
        self.assertIsNotNone(texture.packed_file)
        self.assertAlmostEqual(bake.linear_pixels(texture)[0, 0, 0], 0.5, delta=0.01)
        self.assertEqual(tuple(tex.image.size), (256, 128))
        self.assertEqual(m.fingerprint(source.data.materials), prior)
        self.assertEqual(len(bpy.data.images), nimages + 1)
        self.change(source, "KEEP")
        self.assertEqual((len(bpy.data.images), len(bpy.data.materials)), (nimages, nmats))

    def test_atlas_samples_colors_and_keeps_culling_and_metallic_separate(self):
        source = self.panels(5)
        source.data.materials[3].use_backface_culling = True
        self.bsdf(source.data.materials[4]).inputs["Metallic"].default_value = 1
        _, _, levels = self.generate(source, ratio=1)
        target = levels[2]
        original = r._mesh_digest(target.data)
        plan = self.change(source, "ATLAS")
        self.assertEqual((plan.before, plan.after), (5, 3))
        self.assertEqual(len(target.data.materials), 3)
        images = {n.image for mat in target.data.materials for n in mat.node_tree.nodes if n.type == "TEX_IMAGE"}
        self.assertEqual(len(images), 1)
        pixels = bake.linear_pixels(images.pop())
        uv = target.data.uv_layers[target.data[m.KEY]["uv"]]
        for face in target.data.polygons:
            coords = np.array([uv.data[i].uv[:] for i in face.loop_indices])
            self.assertTrue(((coords > 0) & (coords < 1)).all())
            x, y = (coords.mean(axis=0) * 128).astype(int)
            expected = (1, 0, 0) if face.index < 2 else (0, 1, 0)
            np.testing.assert_allclose(pixels[y, x, :3], expected, atol=1e-5)
        self.change(source, "KEEP")
        self.assertEqual(r._mesh_digest(target.data), original)

    def test_bake_with_all_uv_slots_preserves_every_original_and_uses_a_corner_vector(self):
        source = self.panels(2, uvs=8)
        _, _, levels = self.generate(source, ratio=1)
        target = levels[2]
        prior = r._mesh_digest(target.data)
        self.assertTrue(self.change(source, "BAKE").vector)
        info = target.data[m.KEY]
        self.assertEqual(info["textures"], 2)
        self.assertEqual(len(target.data.uv_layers), 8)
        coords = target.data.attributes[info["uv"]]
        self.assertEqual((coords.domain, coords.data_type), ("CORNER", "FLOAT_VECTOR"))
        for mat in target.data.materials:
            reader = next(n for n in mat.node_tree.nodes if n.type == "ATTRIBUTE")
            self.assertEqual(reader.attribute_name, coords.name)
        self.change(source, "KEEP")
        self.assertEqual(prior, r._mesh_digest(target.data))

    def test_atlas_combines_tiled_albedo_and_vertex_paint(self):
        source = self.panels(1)
        mesh = source.data
        paint = mesh.color_attributes.new(name="Paint", type="FLOAT_COLOR", domain="CORNER")
        paint.data.foreach_set("color", [0.25, 0.5, 0, 1] * 4)
        mat = mesh.materials[0]
        image = bpy.data.images.new("Mirrored", width=2, height=1)
        image.pixels[:] = (1, 1, 1, 1, 0, 0, 0, 1)
        tex = self.texture(mat, image, wrap="MIRROR")
        tex.interpolation = "Closest"
        tree = mat.node_tree
        field = tree.nodes.new("ShaderNodeVertexColor")
        field.layer_name = "Paint"
        mix = tree.nodes.new("ShaderNodeMixRGB")
        mix.blend_type = "MULTIPLY"
        mix.inputs[0].default_value = 1
        tree.links.new(tex.outputs[0], mix.inputs[1])
        tree.links.new(field.outputs[0], mix.inputs[2])
        tree.links.new(mix.outputs[0], self.bsdf(mat).inputs["Base Color"])
        mesh.uv_layers.active.data.foreach_set("uv", [0, 0, 2, 0, 2, 1, 0, 1])
        _, _, levels = self.generate(source, ratio=1)
        self.change(source, "ATLAS")
        result = levels[2].data
        image = next(n.image for n in result.materials[0].node_tree.nodes if n.type == "TEX_IMAGE")
        pixels = bake.linear_pixels(image)
        uvs = result.uv_layers[result[m.KEY]["uv"]]
        for u, color in [(0.125, (0.25, 0.5, 0)), (0.625, (0, 0, 0)), (0.875, (0.25, 0.5, 0))]:
            weights = [(1-u)/2, u/2, u/2, (1-u)/2]
            x, y = (np.array(weights) @ np.array([v.uv[:] for v in uvs.data]) * 128).astype(int)
            np.testing.assert_allclose(pixels[y, x, :3], color, atol=0.01)

    def test_tiled_keeps_original_pixels_uv_and_unclamped_corner_tints(self):
        source = self.panels(4, uvs=2)
        mesh = source.data
        image = self.texture(mesh.materials[0], wrap="MIRROR").image
        tex = self.texture(mesh.materials[1], image, wrap="MIRROR")
        self.texture(mesh.materials[2], image, wrap="REPEAT")
        other = self.texture(mesh.materials[3], image, wrap="MIRROR")
        other.inputs["Vector"].links[0].from_node.uv_map = "Map1"
        mesh.uv_layers["Map0"].data[0].uv = (-7.25, 12.5)
        paint = mesh.color_attributes.new(name="Authored", type="FLOAT_COLOR", domain="CORNER")
        paint.data.foreach_set("color", [-3.5, 0.25, 1.5, 1] * 16)
        mat = mesh.materials[1]
        tree = mat.node_tree
        field = tree.nodes.new("ShaderNodeVertexColor")
        field.layer_name = "Authored"
        mix = tree.nodes.new("ShaderNodeMix")
        mix.data_type = "RGBA"
        mix.blend_type = "MULTIPLY"
        mix.inputs[0].default_value = 1
        a, b = [v for v in mix.inputs if v.enabled][1:]
        tree.links.new(field.outputs[0], a)
        tree.links.new(tex.outputs["Color"], b)
        tree.links.new(next(s for s in mix.outputs if s.enabled), self.bsdf(mat).inputs["Base Color"])
        mesh.attributes.new(name="LODGen_Tint", type="FLOAT_VECTOR", domain="CORNER")
        _, _, levels = self.generate(source, ratio=1)
        target = levels[2]
        before = r._mesh_digest(target.data)
        images = set(bpy.data.images)
        self.assertEqual(self.change(source, "TILED", 0).after, 3)
        variant = target.data
        self.assertEqual(set(bpy.data.images), images)
        self.assertEqual([p.material_index for p in variant.polygons], [0, 0, 1, 2])
        self.assertEqual(variant.uv_layers["Map0"].data[0].uv[:], (-7.25, 12.5))
        tint = variant.attributes[variant[m.KEY]["tint"]]
        self.assertNotEqual(tint.name, "LODGen_Tint")
        self.assertEqual(tint.data[0].vector[:], (1, 1, 1))
        self.assertEqual(tint.data[5].vector[:], (-3.5, 0.25, 1.5))
        texture = next(n for n in variant.materials[0].node_tree.nodes if n.type == "TEX_IMAGE")
        self.assertEqual((texture.image, texture.extension), (image, "MIRROR"))
        self.change(source, "KEEP")
        self.assertEqual(before, r._mesh_digest(target.data))

    def test_identity_merge_requires_matching_render_flags_and_shader_constants(self):
        source = self.panels(5)
        slots = source.data.materials
        slots[1].use_backface_culling_shadow = not slots[0].use_backface_culling_shadow
        self.bsdf(slots[3]).inputs["Specular IOR Level"].default_value = 0.75
        slots[4].pass_index = 1
        source.data.materials.append(slots[0])
        _, _, levels = self.generate(source, ratio=1)
        self.assertEqual(m.draw_calls(levels[2].data), 5)
        self.assertEqual(self.change(source, "MERGE").after, 5)

    def test_restore_refuses_edited_shader_pixels_mapping_and_malformed_restore_data(self):
        source = self.panels()
        _, _, levels = self.generate(source, ratio=1)
        self.change(source, "ATLAS")
        mesh = levels[2].data
        data = mesh[m.KEY]
        material = mesh.materials[0]
        shader = self.bsdf(material)
        image = next(n.image for n in material.node_tree.nodes if n.type == "TEX_IMAGE")
        roughness = shader.inputs["Roughness"]
        original = roughness.default_value
        roughness.default_value = 0.2
        with self.assertRaisesRegex(g.GenerationError, "materials were edited"):
            self.change(source, "KEEP")
        roughness.default_value = original
        original = image.pixels[0]
        image.pixels[0] = 1 - original
        with self.assertRaisesRegex(g.GenerationError, "materials were edited"):
            self.change(source, "KEEP")
        image.pixels[0] = original
        layer = mesh.uv_layers[data["uv"]]
        layer.data[0].uv.x = 0.25
        with self.assertRaisesRegex(g.GenerationError, "mapping was edited"):
            self.change(source, "KEEP")
        data["uv"] = "Map0"
        with self.assertRaisesRegex(g.GenerationError, "mapping was edited"):
            self.change(source, "KEEP")
        del data["mapping"]
        with self.assertRaisesRegex(g.GenerationError, "restore data"):
            self.change(source, "KEEP")
        self.assertIs(levels[2].data, mesh)
        self.assertIn("Map0", mesh.uv_layers)

    def test_restore_keeps_new_geometry_uv_edits_and_reused_materials(self):
        source = self.panels(1)
        _, _, levels = self.generate(source, ratio=1)
        target = levels[2]
        if "material_index" in target.data.attributes:
            target.data.attributes.remove(target.data.attributes["material_index"])
        self.change(source, "ATLAS")
        variant = target.data.materials[0]
        image = next(n.image for n in variant.node_tree.nodes if n.type == "TEX_IMAGE")
        other = self.panels(1)
        other.data.materials[0] = variant
        target.data.vertices[0].co.z = 0.125
        target.data.uv_layers["Map0"].data[0].uv.y = 0.875
        self.change(source, "KEEP")
        self.assertEqual(target.data.vertices[0].co.z, 0.125)
        self.assertEqual(target.data.uv_layers["Map0"].data[0].uv.y, 0.875)
        self.assertNotIn("material_index", target.data.attributes)
        self.assertIs(other.data.materials[0], variant)
        self.assertIsNotNone(image.packed_file)

    def test_small_map_and_ambiguous_alpha_fail_without_new_ids(self):
        source = self.sphere(subdivisions=4)
        mat = bpy.data.materials.new("Color")
        source.data.materials.append(mat)
        _, _, levels = self.generate(source, ratio=1)
        before = resources(), source_record(levels[2])
        with self.assertRaisesRegex(g.GenerationError, "cannot fit"):
            self.change(source, "ATLAS", 128)
        self.assertEqual(before, (resources(), source_record(levels[2])))
        tex = self.texture(mat)
        tex.inputs["Vector"].links[0].from_node.uv_map = ""
        levels[2].data.uv_layers.new(name="UVs")
        tex.image.pixels[3] = 0.5
        before = resources(), source_record(levels[2])
        with self.assertRaisesRegex(g.GenerationError, "opaque"):
            self.change(source, "SIMPLIFY", 128)
        self.assertEqual(before, (resources(), source_record(levels[2])))

    def test_native_undo_redo_and_restore_keep_original_material_references(self):
        source = self.panels()
        _, _, levels = self.generate(source, ratio=1)
        source_name, target_name = source.name, levels[2].name
        original = [mat.name for mat in levels[2].data.materials]
        bpy.ops.ed.undo_push(message="Before material change")
        self.change(source, "ATLAS")
        bpy.ops.ed.undo_push(message="After material change")
        self.assertEqual(bpy.ops.ed.undo(), {"FINISHED"})
        mesh = bpy.data.objects[target_name].data
        self.assertNotIn(m.KEY, mesh)
        self.assertEqual([mat.name for mat in mesh.materials], original)
        self.assertEqual(bpy.ops.ed.redo(), {"FINISHED"})
        mesh = bpy.data.objects[target_name].data
        self.assertEqual(m.draw_calls(mesh), 1)
        self.assertEqual([mat.name for mat in m.original_slots(mesh)], original)
        self.change(bpy.data.objects[source_name], "KEEP")
        self.assertEqual([mat.name for mat in bpy.data.objects[target_name].data.materials], original)

    def test_new_set_materials_are_independent_and_rebuild_samples_original_bindings(self):
        source = self.panels()
        _, root, levels = g.generate(
            bpy.context, [source], count=4, ratio=1,
            materials_by_source={source: {1: m.Settings("ATLAS", 128), 3: m.Settings("MERGE")}},
        )[0]
        self.assertEqual([m.draw_calls(o.data) for o in levels], [3, 1, 3, 2])
        self.assertNotIn(m.KEY, levels[0].data)
        self.assertNotIn(m.KEY, levels[2].data)
        levels[1].data.vertices[0].co.z = 0.125
        before = [source_record(obj) for obj in [source, levels[0], levels[1], levels[3]]]
        plan = r.prepare(bpy.context, source, 2, 1)
        r.rebuild(bpy.context, source, 2, 1, token=plan.token, confirmed=True)
        self.assertEqual(levels[2].data.vertices[0].co.z, 0.125)
        self.assertEqual(list(levels[2].data.materials), list(source.data.materials))
        self.assertEqual([p.material_index for p in levels[2].data.polygons], [0, 1, 2])
        self.assertEqual(before, [source_record(obj) for obj in [source, levels[0], levels[1], levels[3]]])
        with self.assertRaisesRegex(g.GenerationError, "Restore"):
            r.prepare(bpy.context, source, 1)

    def test_confirmation_tracks_graph_pixels_level_and_settings(self):
        source = self.panels()
        tex = self.texture(source.data.materials[0])
        _, _, levels = self.generate(source, ratio=1)
        params = m.Settings("ATLAS", 128)
        before = resources(), source_record(levels[2])
        for change in (
            lambda: setattr(tex, "extension", "MIRROR"),
            lambda: tex.image.pixels.__setitem__(0, 0.33),
            lambda: setattr(self.bsdf(source.data.materials[1]).inputs["Roughness"], "default_value", 0.77),
        ):
            plan = r.prepare_materials(bpy.context, source, 2, params)
            change()
            with self.assertRaisesRegex(g.GenerationError, "stale"):
                r.update_materials(bpy.context, source, 2, params, token=plan.token, confirmed=True)
        plan = r.prepare_materials(bpy.context, source, 2, params)
        for level, look, confirmed in ((2, params, False), (1, params, True), (2, m.Settings("BAKE", 128), True)):
            with self.assertRaises(g.GenerationError):
                r.update_materials(bpy.context, source, level, look, token=plan.token, confirmed=confirmed)
        self.assertEqual(before, (resources(), source_record(levels[2])))

    def test_unsupported_shader_and_object_overrides_refused(self):
        source = self.panels()
        _, _, levels = self.generate(source, ratio=1)
        target = levels[2]
        mat = target.data.materials[0]
        tree = mat.node_tree
        shader = self.bsdf(mat)
        noise = tree.nodes.new("ShaderNodeTexNoise")
        tree.links.new(noise.outputs["Color"], shader.inputs["Base Color"])
        initial = resources(), source_record(target)
        with self.assertRaisesRegex(g.GenerationError, "Unsupported Base Color"):
            self.change(source, "ATLAS")
        self.assertEqual(initial, (resources(), source_record(target)))
        tree.nodes.remove(noise)
        shader.inputs["Alpha"].default_value = 0.5
        with self.assertRaisesRegex(g.GenerationError, "Transparent"):
            self.change(source, "SIMPLIFY")
        target.material_slots[0].link = "OBJECT"
        with self.assertRaisesRegex(g.GenerationError, "overrides"):
            self.change(source, "MERGE")

    def test_failed_install_and_failed_batch_release_new_images_materials_and_meshes(self):
        source, second = self.panels(), self.panels()
        _, _, levels = self.generate(source, ratio=1)
        before = resources(), source_record(levels[2])
        install = r._install_mesh

        def fail(target, mesh):
            install(target, mesh)
            raise RuntimeError("Injected install failure")

        with mock.patch.object(r, "_install_mesh", fail):
            with self.assertRaisesRegex(RuntimeError, "Injected"):
                self.change(source, "ATLAS")
        self.assertEqual(before, (resources(), source_record(levels[2])))
        with mock.patch.object(m, "_baked", side_effect=RuntimeError("Injected bake failure")):
            with self.assertRaisesRegex(RuntimeError, "Injected"):
                g.generate(bpy.context, [second], ratio=1, materials_by_source={
                    second: {1: m.Settings("SIMPLIFY", 128), 2: m.Settings("BAKE", 128)},
                })
        self.assertEqual(before, (resources(), source_record(levels[2])))

    def test_existing_shared_mesh_and_changed_optimized_assignments_are_protected(self):
        source = self.panels()
        _, _, levels = self.generate(source, ratio=1)
        old = levels[2].data
        user = bpy.data.objects.new("Instance", old)
        bpy.context.scene.collection.objects.link(user)
        before = r._mesh_digest(old)
        self.change(source, "MERGE")
        self.assertEqual(before, r._mesh_digest(user.data))
        target = levels[2]
        target.data.polygons[0].material_index = 1
        prior = resources(), source_record(target)
        with self.assertRaisesRegex(g.GenerationError, "assignments changed"):
            self.change(source, "KEEP")
        self.assertEqual(prior, (resources(), source_record(target)))

    def test_ui_protects_source_lod0_and_requires_selected_visible_target_and_cancel(self):
        source = self.panels()
        _, _, levels = self.generate(source, ratio=1)
        scene = bpy.context.scene
        entry = scene.lodgen_props.objects.add()
        entry.object_ref = source
        scene.lodgen_list_index = 0
        self.assertTrue(all(row.material_mode == "KEEP" for row in entry.levels))
        for i in (0, 1):
            entry.level_index = i
            with self.assertRaises(g.GenerationError):
                ui._material_request(bpy.context)
        entry.level_index = 3
        entry.levels[3].material_mode = "ATLAS"
        entry.levels[3].texture_size = "128"
        plan = r.prepare_materials(bpy.context, *ui._material_request(bpy.context))
        before = resources(), source_record(levels[2])
        self.assertEqual(bpy.ops.lodgen.materials(request_token=plan.token), {"CANCELLED"})
        self.assertEqual(before, (resources(), source_record(levels[2])))
        levels[2].select_set(False)
        self.assertEqual(bpy.ops.lodgen.materials(request_token=plan.token, confirm_change=True), {"CANCELLED"})
        levels[2].select_set(True)
        self.assertEqual(bpy.ops.lodgen.materials(request_token=plan.token, confirm_change=True), {"FINISHED"})
        self.assertEqual(m.draw_calls(levels[2].data), 1)
        self.assertEqual(ui._material_request(bpy.context)[-1].mode, "KEEP")
