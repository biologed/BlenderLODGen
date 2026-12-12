"""Reversible, level-local material variants. Only operate on private meshes."""

from dataclasses import dataclass
import hashlib
import json
import uuid

import bpy
import numpy as np

from . import bake
from .appearance import _array
from .bake import MaterialError


KEY = "_lodgen_materials"
OWNER = "_lodgen_material_owner"
MODES = (
    ("KEEP", "Original", "Keep or restore the original material slots and face assignments"),
    ("MERGE", "Merge Identical", "Consolidate repeated slots and equivalent static shaders without baking"),
    ("SIMPLIFY", "Simplify", "Keep Base Color, use constant metallic/roughness and merge equivalents"),
    ("TILED", "Tiled + Tint", "Simplify and merge matching repeating images by sampling their tint at face corners"),
    ("BAKE", "Bake Base Color", "Bake one packed Base Color texture per used slot on this mesh"),
    ("ATLAS", "Texture Atlas", "Bake one packed Base Color texture; combine compatible surface responses"),
)
SIZES = (128, 256, 512, 1024, 2048)
SIMPLE = {"SIMPLIFY", "TILED"}
SURFACE_FLAGS = (
    "use_backface_culling", "use_backface_culling_shadow", "use_backface_culling_lightprobe_volume",
    "surface_render_method", "use_transparency_overlap", "use_transparent_shadow", "pass_index",
)


@dataclass(frozen=True)
class Settings:
    mode: str = "KEEP"
    size: int = 1024

    def validate(self):
        if (not isinstance(self.mode, str) or self.mode not in {item[0] for item in MODES}
                or type(self.size) is not int
                or not (self.size in SIZES or self.mode in SIMPLE and self.size == 0)):
            raise MaterialError("Choose a supported material mode and texture resolution")
        return self

    def encoded(self):
        return json.dumps([self.mode, self.size])


def _indices(mesh):
    return _array(mesh.polygons, "material_index", 1, np.int32).ravel()


def draw_calls(mesh):
    """Approximate sections in one pass, not actual GPU submissions."""
    return len(np.unique(_indices(mesh)))


def used_materials(mesh):
    indices = np.unique(_indices(mesh))
    result = [mesh.materials[int(i)] for i in indices]
    if KEY in mesh:
        slots = original_slots(mesh)
        attr = mesh.attributes[mesh[KEY]["faces"]]
        result.extend(slots[int(i)] for i in np.unique(_array(attr.data, "value", 1, np.int32)))
    return result


def _value(value):
    if isinstance(value, bpy.types.ID):
        return value.name_full
    if isinstance(value, (str, bool, int, float)) or value is None:
        return value
    if hasattr(value, "to_dict"):
        return value.to_dict()
    if isinstance(value, bytes):
        return value.hex()
    return tuple(value)


def fingerprint(materials, *, owner=None):
    """Bind confirmations to shader links, parameters and actual in-memory image pixels."""
    digest = hashlib.blake2b(digest_size=32)
    seen = set()

    def add(data):
        digest.update(json.dumps(data, sort_keys=True, default=_value).encode())

    for mat in materials:
        if not mat:
            add(None)
            continue
        add((mat.name_full, mat.diffuse_color, mat.specular_color, mat.roughness, mat.metallic,
             mat.specular_intensity, bool(mat.animation_data), dict(mat.items()),
             [getattr(mat, key) for key in SURFACE_FLAGS]))
        tree = mat.node_tree
        if not tree:
            continue
        for node in tree.nodes:
            add([node.name, node.type, node.mute, node.label, dict(node.items()), [
                (key, getattr(node, key)) for key in (
                    "operation", "uv_map", "attribute_name", "attribute_type", "layer_name", "projection",
                    "extension", "interpolation", "blend_type", "use_clamp", "clamp_factor", "clamp_result",
                    "data_type", "is_active_output", "target", "distribution", "space", "subsurface_method",
                    "use_alpha", "from_instancer", "vector_type", "node_tree",
                ) if hasattr(node, key)
            ]])
            add([(socket.identifier, socket.default_value) for socket in node.inputs if hasattr(socket, "default_value")])
            if node.type in {"VALUE", "RGB"}:
                add(node.outputs[0].default_value)
            if node.type == "TEX_IMAGE" and node.image and any(o.is_linked for o in node.outputs):
                image = node.image
                if owner and image.get(OWNER) != owner:
                    # The original shared texture is not discarded on restore.
                    add(("shared", image.name_full))
                    continue
                add((image.name_full, image.source, image.alpha_mode, image.colorspace_settings.name, image.size[:]))
                if image.get(OWNER):
                    add((dict(image.items()), image.filepath, bool(image.packed_file)))
                if image not in seen and image.source in {"FILE", "GENERATED"} and all(image.size):
                    digest.update(bake._read_image(image))
                    seen.add(image)
        add(bool(tree.animation_data))
        add(sorted((link.from_node.name, link.from_socket.identifier, link.to_node.name, link.to_socket.identifier,
                    link.is_muted) for link in tree.links))
    return digest.hexdigest()


def _shader(material):
    tree = material.node_tree
    if not tree or tree.animation_data or material.animation_data:
        raise MaterialError("A static Principled BSDF material is required")
    outputs = [n for n in tree.nodes if n.type == "OUTPUT_MATERIAL" and n.is_active_output]
    if len(outputs) != 1 or outputs[0].mute or outputs[0].target != "ALL":
        raise MaterialError("Use a single active material output for all engines")
    output = outputs[0]
    link = next(iter(output.inputs["Surface"].links), None)
    if not link or link.is_muted or link.from_node.type != "BSDF_PRINCIPLED" or link.from_node.mute:
        raise MaterialError("Use a direct Principled BSDF surface")
    if any(s.is_linked for s in output.inputs if s.name != "Surface"):
        raise MaterialError("Volume and displacement outputs cannot be simplified")
    bsdf = link.from_node
    for name, value in (("Alpha", 1), ("Transmission Weight", 0), ("Emission Strength", 0)):
        socket = bsdf.inputs[name]
        if socket.is_linked or socket.default_value != value:
            raise MaterialError("Transparent, transmissive or emissive shaders cannot be simplified")
    return bsdf, output


def _response(mat, bsdf):
    return (tuple(getattr(mat, key) for key in SURFACE_FLAGS),
            bsdf.inputs["Metallic"].default_value, bsdf.inputs["Roughness"].default_value)


def _group_key(mesh, mat, mode, index, expressions, tiles):
    try:
        bsdf, output = _shader(mat)
        response = _response(mat, bsdf)
        color = bake.expression(mesh, bsdf.inputs["Base Color"])
        if mode in {"BAKE", "ATLAS"}:
            expressions[index] = color
            return index if mode == "BAKE" else response
        if mode == "TILED":
            factors = bake.tiled(color)
            if factors:
                tiles[index] = factors
                return response, factors[0]
        if mode in SIMPLE:
            return response, color
        # Merge-only must preserve *all* shading. Only compare simple static
        # graphs with exactly the same constants and the same image IDs.
        if any(s.is_linked for s in bsdf.inputs if s.name != "Base Color"):
            return mat
        return (response, color, bsdf.distribution, bsdf.subsurface_method,
                tuple(mat.diffuse_color), tuple(mat.specular_color), mat.metallic, mat.roughness, mat.specular_intensity,
                tuple((s.identifier, _value(s.default_value)) for s in output.inputs if hasattr(s, "default_value")),
                tuple((s.identifier, _value(s.default_value)) for s in bsdf.inputs
                      if s.name != "Base Color" and hasattr(s, "default_value")))
    except MaterialError as error:
        if mode == "MERGE":
            return mat  # only repeated references to the very same material
        raise MaterialError(f"{mat.name}: {error}") from error


def _mapping_digest(mesh, data):
    """Only fields owned by the variant may be removed; refuse a hand-edited mapping."""
    digest = hashlib.blake2b(digest_size=32)
    digest.update(json.dumps([
        data["mode"], data["id"], data["active"], data["has_indices"], list(data["mapping"]),
        data["faces"], data["uv"], data["tint"], sorted(data["original"].keys()),
    ]).encode())
    digest.update(_array(mesh.attributes[data["faces"]].data, "value", 1, np.int32))
    for name in (data["uv"], data["tint"]):
        if name:
            attr = mesh.attributes[name]
            if attr.domain != "CORNER" or attr.data_type not in {"FLOAT2", "FLOAT_VECTOR"}:
                raise MaterialError("The generated coordinate or color field is invalid")
            digest.update(_array(attr.data, "vector", 2 if attr.data_type == "FLOAT2" else 3, np.float32))
    return digest.hexdigest()


def _state(mesh):
    if KEY not in mesh:
        return None
    try:
        data = mesh[KEY]
        if data["version"] != 1 or data["mode"] not in {item[0] for item in MODES[1:]}:
            raise ValueError
        assigned = data["assigned"]
        if len(assigned) != len(mesh.materials) or any(
            assigned[str(i)] != mat for i, mat in enumerate(mesh.materials)
        ):
            raise MaterialError("Material slots changed since optimization; keep the edited mesh")
        mapping = np.array(data["mapping"], dtype=np.int32)
        attr = mesh.attributes[data["faces"]]
        if (attr.domain != "FACE" or attr.data_type != "INT" or not attr.name.startswith("LODGen_OriginalSlot")
                or not data["id"] or mapping.ndim != 1 or type(data["active"]) is not int
                or not 0 <= data["active"] < len(mapping)):
            raise ValueError
        original = _array(attr.data, "value", 1, np.int32).ravel()
        if (
            np.any(original < 0) or np.any(original >= len(mapping))
            or not np.array_equal(mapping[original], _indices(mesh))
        ):
            raise MaterialError("Face assignments changed since optimization; keep the edited mesh")
        if _mapping_digest(mesh, data) != data["mapping_digest"]:
            raise MaterialError("Generated mapping was edited; keep the edited mesh")
        if any(not isinstance(m, bpy.types.Material) for m in data["original"].values()):
            raise ValueError
        if data["mode"] != "MERGE" and (
            not data["signature"] or any(m.get(OWNER) != data["id"] for m in mesh.materials)
        ):
            raise ValueError
        return data
    except MaterialError:
        raise
    except (KeyError, AttributeError, IndexError, ValueError, TypeError, OverflowError) as error:
        raise MaterialError("The material restore data is missing or invalid") from error


def _saved_slots(data):
    return [data["original"].get(str(i)) for i in range(len(data["mapping"]))]


def original_slots(mesh):
    data = _state(mesh)
    return _saved_slots(data) if data is not None else list(mesh.materials)


def _assign(mesh, slots, labels, *, has_indices=True):
    mesh.materials.clear()
    for mat in slots:
        mesh.materials.append(mat)
    if has_indices:
        mesh.polygons.foreach_set("material_index", np.asarray(labels, dtype=np.int32))
    elif "material_index" in mesh.attributes:
        mesh.attributes.remove(mesh.attributes["material_index"])
    mesh.update()


def restore(mesh):
    """Reconstruct only the assignments; keep hand edits to positions, fields and original UVs."""
    data = _state(mesh)
    if data is None:
        raise MaterialError("This mesh has no applied material variant")
    active = data["active"]
    slots = _saved_slots(data)
    has_indices = data["has_indices"]
    indices = _array(mesh.attributes[data["faces"]].data, "value", 1, np.int32).ravel()
    mesh.attributes.remove(mesh.attributes[data["faces"]])
    if data["tint"]:
        mesh.attributes.remove(mesh.attributes[data["tint"]])
    if data["uv"]:
        name = data["uv"]
        if name in mesh.uv_layers:
            mesh.uv_layers.remove(mesh.uv_layers[name])
        else:
            mesh.attributes.remove(mesh.attributes[name])
    del mesh[KEY]
    _assign(mesh, slots, indices, has_indices=has_indices)
    return active


def _plan(mesh, settings, slots, labels):
    groups = {}
    expressions = {}
    tiles = {}
    for i in np.unique(labels).tolist():
        if not 0 <= i < len(slots) or slots[i] is None:
            raise MaterialError("Every used material slot needs a material")
        mat = slots[i]
        key = _group_key(mesh, mat, settings.mode, i, expressions, tiles)
        groups.setdefault(key, []).append(i)
    if not groups:
        raise MaterialError("No faces to optimize")
    return list(groups.values()), expressions, tiles


def inspect(obj, settings):
    settings.validate()
    if any(slot.link != "DATA" for slot in obj.material_slots):
        raise MaterialError("Material operations require data-linked slots; object overrides are protected")
    mesh = obj.data
    data = _state(mesh)
    if data is not None:
        if settings.mode != "KEEP":
            raise MaterialError("Restore Original Materials before applying another variant")
        if data["signature"] and fingerprint(mesh.materials, owner=data["id"]) != data["signature"]:
            raise MaterialError("Optimized materials were edited; preserve those edits before restoring")
        attr = mesh.attributes[data["faces"]]
        return len(np.unique(_array(attr.data, "value", 1, np.int32)))
    if settings.mode == "KEEP":
        raise MaterialError("Choose a material optimization first")
    return len(_plan(mesh, settings, list(mesh.materials), _indices(mesh))[0])


def _new_material(staging, original, owner, *, copy):
    mat = original.copy() if copy else bpy.data.materials.new("LODGen · " + original.name)
    staging.materials.append(mat)
    mat.use_fake_user = False
    mat[OWNER] = owner
    if copy:
        mat.name = "LODGen · " + original.name
    else:
        mat.diffuse_color = original.diffuse_color
        mat.metallic = original.metallic
        mat.roughness = original.roughness
    for key in SURFACE_FLAGS:
        setattr(mat, key, getattr(original, key))
    return mat


def _simplify(staging, original, owner, size, resized):
    mat = _new_material(staging, original, owner, copy=True)
    tree = mat.node_tree
    bsdf, output = _shader(mat)
    simple = tree.nodes.new("ShaderNodeBsdfPrincipled")
    simple.location = bsdf.location
    base = bsdf.inputs["Base Color"]
    if base.is_linked:
        tree.links.new(base.links[0].from_socket, simple.inputs["Base Color"])
    else:
        simple.inputs["Base Color"].default_value = base.default_value
    for name in ("Roughness", "Metallic"):
        simple.inputs[name].default_value = bsdf.inputs[name].default_value
    tree.links.new(simple.outputs[0], output.inputs["Surface"])
    keep = set()
    pending = [output]
    while pending:
        node = pending.pop()
        if node in keep:
            continue
        keep.add(node)
        pending.extend(link.from_node for socket in node.inputs for link in socket.links)
    for node in list(tree.nodes):
        if node not in keep:
            tree.nodes.remove(node)
    _resize_images(staging, mat, owner, size, resized)
    return mat


def _resize_images(staging, mat, owner, size, resized):
    for node in mat.node_tree.nodes:
        if node.type != "TEX_IMAGE":
            continue
        image = node.image
        if not image or not all(image.size) or image.source not in {"FILE", "GENERATED"}:
            raise MaterialError(f"{mat.name}: missing or non-static Base Color texture")
        if size and max(image.size) > size:
            if image not in resized:
                resized[image] = bake.packed_image(staging, f"LODGen · {size} · {image.name}", bake.resize(image, size))
                resized[image][OWNER] = owner
            node.image = resized[image]


def _baked(staging, original, owner, image, uv, vector, *, tint="", extension="EXTEND", interpolation="Linear"):
    mat = _new_material(staging, original, owner, copy=False)
    tree = mat.node_tree
    bsdf = next(node for node in tree.nodes if node.type == "BSDF_PRINCIPLED")
    prior, _ = _shader(original)
    for name in ("Metallic", "Roughness"):
        bsdf.inputs[name].default_value = prior.inputs[name].default_value
    coords = tree.nodes.new("ShaderNodeAttribute" if vector else "ShaderNodeUVMap")
    if vector:
        coords.attribute_name = uv
    else:
        coords.uv_map = uv
    tex = tree.nodes.new("ShaderNodeTexImage")
    tex.image = image
    tex.extension = extension
    tex.interpolation = interpolation
    tex.location = bsdf.location.x - 330, bsdf.location.y
    coords.location = tex.location.x - 250, tex.location.y
    tree.links.new(coords.outputs["Vector" if vector else "UV"], tex.inputs["Vector"])
    color = tex.outputs["Color"]
    if tint:
        reader = tree.nodes.new("ShaderNodeAttribute")
        reader.attribute_name = tint
        multiply = tree.nodes.new("ShaderNodeVectorMath")
        multiply.operation = "MULTIPLY"
        multiply.location = tex.location
        tex.location.x -= 330
        coords.location.x -= 330
        reader.location = tex.location.x, tex.location.y - 360
        tree.links.new(color, multiply.inputs[0])
        tree.links.new(reader.outputs["Vector"], multiply.inputs[1])
        color = multiply.outputs["Vector"]
    tree.links.new(color, bsdf.inputs["Base Color"])
    return mat


def apply(mesh, matrix, settings, staging, *, active=0):
    settings.validate()
    if settings.mode == "KEEP":
        return restore(mesh)
    if KEY in mesh:
        raise MaterialError("Restore the original material assignments first")
    slots = list(mesh.materials)
    labels = _indices(mesh)
    has_indices = "material_index" in mesh.attributes
    groups, expr, tiles = _plan(mesh, settings, slots, labels)
    if not 0 <= active < len(slots):
        raise MaterialError("Active material slot is outside this mesh's material layout")
    owner = uuid.uuid4().hex
    mapping = np.full(len(slots), -1, np.int32)
    output = []
    uv = ""
    tint = ""
    vector = False
    resized = {}
    baked = {}
    if tiles and any(factor[0] != "CONST" for _, factor in tiles.values()):
        mesh.calc_loop_triangles()
        values = bake.Sampler(mesh).tints(labels, {i: factor for i, (_, factor) in tiles.items()})
        tint = mesh.attributes.new(name="LODGen_Tint", type="FLOAT_VECTOR", domain="CORNER").name
        mesh.attributes[tint].data.foreach_set("vector", values.ravel())
    if expr:
        mesh.calc_loop_triangles()
        sampler = bake.Sampler(mesh)
        coords = np.zeros((len(mesh.loops), 2), dtype=np.float32)
        batches = [list(expr)] if settings.mode == "ATLAS" else [[i] for i in expr]
        for batch in batches:
            canvas, mask, points = bake.atlas(
                mesh, np.asarray(matrix.to_3x3()), sampler, {i: expr[i] for i in batch}, settings.size,
            )
            coords[mask] = points
            image = bake.packed_image(staging, f"LODGen · {settings.mode} · {settings.size}", canvas)
            image[OWNER] = owner
            baked.update(dict.fromkeys(batch, image))
        vector = len(mesh.uv_layers) >= 8
        if vector:
            uv = mesh.attributes.new(name="LODGen_BakeUV", type="FLOAT_VECTOR", domain="CORNER").name
            coords = np.pad(coords, ((0, 0), (0, 1)))
        else:
            uv = mesh.uv_layers.new(name="LODGen_BakeUV", do_init=False).name
        mesh.attributes[uv].data.foreach_set("vector", coords.ravel())
    for index, group in enumerate(groups):
        first = group[0]
        original = slots[first]
        if expr:
            mat = _baked(staging, original, owner, baked[first], uv, vector)
        elif first in tiles:
            _, image, extension, interpolation, coords = tiles[first][0]
            use_tint = any(tiles[i][1][0] != "CONST" for i in group)
            mat = _baked(staging, original, owner, image, coords[1], False, tint=tint if use_tint else "",
                         extension=extension, interpolation=interpolation)
            _resize_images(staging, mat, owner, settings.size, resized)
        elif settings.mode in SIMPLE:
            mat = _simplify(staging, original, owner, settings.size, resized)
        else:
            mat = original
        output.append(mat)
        mapping[group] = index
    faces = mesh.attributes.new(name="LODGen_OriginalSlot", type="INT", domain="FACE")
    faces.data.foreach_set("value", labels)
    name = faces.name
    _assign(mesh, output, mapping[labels])
    mesh[KEY] = {
        "version": 1, "id": owner, "mode": settings.mode, "size": settings.size,
        "original": {str(i): m for i, m in enumerate(slots) if m},
        "assigned": {str(i): m for i, m in enumerate(output)},
        "mapping": mapping.tolist(), "faces": name, "uv": uv, "tint": tint, "has_indices": has_indices,
        "before": len(np.unique(labels)),
        "after": len(output), "textures": len(set(baked.values())) + len(resized),
        "vector": vector, "active": active,
        "signature": fingerprint(output, owner=owner) if settings.mode != "MERGE" else "",
    }
    mesh[KEY]["mapping_digest"] = _mapping_digest(mesh, mesh[KEY])
    return max(0, int(mapping[active]))


def owned_assets(mesh):
    owner = mesh[KEY]["id"]
    mats = [m for m in mesh.materials if m and m.get(OWNER) == owner]
    images = {n.image for m in mats if m.node_tree for n in m.node_tree.nodes
              if n.type == "TEX_IMAGE" and n.image and n.image.get(OWNER) == owner}
    return mats, images
