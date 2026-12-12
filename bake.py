"""Static Base Color sampling and padded, per-face texture packing. No render context."""

import math

import bpy
import numpy as np

from .appearance import _array


class MaterialError(ValueError):
    pass


def _read_image(image):
    if not image or image.source not in {"FILE", "GENERATED"} or image.type not in {"IMAGE", "UV_TEST"}:
        raise MaterialError("Base Color needs a static, single-tile image")
    width, height = image.size
    if not width or not height or len(image.pixels) != width * height * 4:
        raise MaterialError(f"{image.name}: missing or unsupported image pixels")
    values = np.empty(width * height * 4, dtype=np.float32)
    image.pixels.foreach_get(values)
    if not np.isfinite(values).all():
        raise MaterialError(f"{image.name}: non-finite pixels")
    return values.reshape(height, width, 4)


def linear_pixels(image):
    values = _read_image(image)
    space = image.colorspace_settings.name
    if space == "sRGB" and not image.is_float:
        # Bound conversion temporaries even for large source maps.
        for start in range(0, len(values), 128):
            rgb = values[start:start + 128, :, :3]
            rgb[:] = np.where(rgb <= 0.04045, rgb / 12.92, ((rgb + 0.055) / 1.055) ** 2.4)
    elif space not in {"Non-Color", "Linear Rec.709"}:
        raise MaterialError(f"{image.name}: unsupported texture color space {space}")
    if image.alpha_mode in {"PREMUL", "CHANNEL_PACKED"}:
        raise MaterialError(f"{image.name}: premultiplied or channel-packed Base Color is unsupported")
    if image.alpha_mode == "NONE":
        values[:, :, 3] = 1
    elif np.any(values[:, :, 3] != 1):
        raise MaterialError(f"{image.name}: Base Color baking and resizing require opaque pixels")
    return values


def packed_image(staging, name, pixels):
    """Blender's byte image API takes encoded sRGB, not linear shader values."""
    if not np.isfinite(pixels).all():
        raise MaterialError("Base Color produced non-finite values")
    height, width = pixels.shape[:2]
    image = bpy.data.images.new(name, width=width, height=height, alpha=True)
    staging.images.append(image)
    encoded = np.ones((height, width, 4), dtype=np.float32)
    rgb = np.clip(pixels[:, :, :3], 0, 1)
    encoded[:, :, :3] = np.where(rgb <= 0.0031308, rgb * 12.92, 1.055 * rgb ** (1 / 2.4) - 0.055)
    if pixels.shape[2] == 4:
        encoded[:, :, 3] = np.clip(pixels[:, :, 3], 0, 1)
    image.pixels.foreach_set(encoded.ravel())
    image.update()
    image.pack()
    if not image.packed_file:
        raise MaterialError("Blender could not pack the generated texture")
    return image


def _resize_axis(values, length, axis):
    """Area filter along one axis, also for odd and non-power-of-two sizes."""
    values = np.moveaxis(values, axis, 0)
    if length == len(values):
        return np.moveaxis(values, 0, axis)
    if len(values) % length == 0:
        blocks = values.reshape((length, len(values) // length, *values.shape[1:]))
        return np.moveaxis(blocks.mean(axis=1), 0, axis)
    boundaries = np.linspace(0, len(values), length + 1)
    indices = np.floor(boundaries).astype(int)
    sums = np.empty((length + 1, *values.shape[1:]), dtype=np.float32)
    sums[0] = 0
    sums[1:] = np.cumsum(values, axis=0, dtype=np.float32)[indices[1:] - 1]
    sums[:-1] += values[indices[:-1]] * (boundaries[:-1] - indices[:-1])[:, None, None]
    return np.moveaxis(np.diff(sums, axis=0) * (length / len(values)), 0, axis)


def resize(image, size):
    pixels = linear_pixels(image)
    scale = min(1.0, size / max(pixels.shape[:2]))
    h, w = (max(1, round(n * scale)) for n in pixels.shape[:2])
    return _resize_axis(_resize_axis(pixels, h, 0), w, 1)


def _wrap(index, length, mode):
    if mode == "REPEAT":
        return index % length
    if mode == "MIRROR":
        i = index % (2 * length)
        return np.minimum(i, 2 * length - 1 - i)
    return np.clip(index, 0, length - 1)


def _sample(pixels, uv, mode, interpolation):
    h, w = pixels.shape[:2]
    point = uv[:, :2] * (w, h)

    def fetch(ij):
        x, y = ij.T
        rgb = pixels[_wrap(y, h, mode), _wrap(x, w, mode), :3]
        if mode == "CLIP":
            rgb[(x < 0) | (x >= w) | (y < 0) | (y >= h)] = 0
        return rgb

    if interpolation == "Closest":
        return fetch(np.floor(point).astype(int))
    point -= 0.5
    base = np.floor(point).astype(int)
    dx, dy = np.split(point - base, 2, axis=1)
    low = fetch(base) * (1 - dx) + fetch(base + (1, 0)) * dx
    high = fetch(base + (0, 1)) * (1 - dx) + fetch(base + (1, 1)) * dx
    return low * (1 - dy) + high * dy


def _constant(value):
    return ("CONST", tuple(value) if hasattr(value, "__len__") else (float(value),))


def expression(mesh, socket):
    """Compile the supported input graph to a comparable, read-only expression."""
    cache = {}
    active = set()
    default_uv = next((layer.name for layer in mesh.uv_layers if layer.active_render), "")

    def uv(name):
        name = name or default_uv
        if name not in mesh.uv_layers:
            raise MaterialError(f"Missing UV map: {name or 'active render UV'}")
        return ("FIELD", name, "vector", 2, "UV")

    def read(input_socket):
        if not input_socket.is_linked:
            return _constant(input_socket.default_value)
        link = input_socket.links[0]
        node = link.from_node
        key = (node, link.from_socket.identifier)
        if key in active or node.mute or link.is_muted or not link.is_valid:
            raise MaterialError(f"Muted or cyclic Base Color node: {node.name}")
        if key not in cache:
            active.add(key)
            cache[key] = compile_node(node, key[1])
            active.remove(key)
        return cache[key]

    def compile_node(node, output):
        kind = node.type
        inputs = node.inputs
        if kind == "REROUTE":
            return read(inputs[0])
        if kind in {"RGB", "VALUE"}:
            return _constant(node.outputs[0].default_value)
        if kind == "UVMAP" or (kind == "TEX_COORD" and output == "UV"):
            if node.from_instancer:
                raise MaterialError("Instancer coordinates cannot be baked")
            return uv(node.uv_map if kind == "UVMAP" else "")
        if kind in {"ATTRIBUTE", "VERTEX_COLOR"} and output in {"Color", "Vector"}:
            if kind == "ATTRIBUTE" and node.attribute_type != "GEOMETRY":
                raise MaterialError(f"{node.name}: only geometry attributes are supported")
            name = node.attribute_name if kind == "ATTRIBUTE" else node.layer_name or mesh.color_attributes.default_color_name
            attr = mesh.attributes.get(name)
            fields = {"FLOAT_VECTOR": ("vector", 3), "FLOAT2": ("vector", 2),
                      "FLOAT_COLOR": ("color", 4), "BYTE_COLOR": ("color", 4), "FLOAT": ("value", 1)}
            if not attr or attr.domain not in {"POINT", "CORNER", "FACE"} or attr.data_type not in fields:
                raise MaterialError(f"Missing or unsupported shader attribute: {name}")
            if kind == "VERTEX_COLOR" and attr.data_type not in {"FLOAT_COLOR", "BYTE_COLOR"}:
                raise MaterialError(f"Expected a color field: {name}")
            return ("FIELD", name, *fields[attr.data_type], kind + output)
        if kind == "TEX_IMAGE" and output == "Color" and node.projection == "FLAT":
            if (not node.image or node.image.source not in {"FILE", "GENERATED"}
                    or node.interpolation not in {"Linear", "Closest"}):
                raise MaterialError(f"{node.name}: use a loaded Linear or Closest image")
            coord = inputs["Vector"]
            return ("IMAGE", node.image, node.extension, node.interpolation, read(coord) if coord.is_linked else uv(""))
        if kind == "SEPXYZ":
            return ("XYZ", "XYZ".index(output), read(inputs[0]))
        if kind in {"MIX_RGB", "MIX"} and node.blend_type in {"MULTIPLY", "MIX", "ADD", "SUBTRACT"}:
            if kind == "MIX_RGB" and node.use_alpha:
                raise MaterialError(f"{node.name}: alpha mixing is unsupported")
            if kind == "MIX" and node.data_type != "RGBA":
                raise MaterialError(f"{node.name}: only color mixes are supported")
            args = [read(i) for i in inputs if i.enabled]
            if len(args) == 3:
                return ("MIX", node.blend_type, kind == "MIX_RGB" or node.clamp_factor,
                        node.use_clamp if kind == "MIX_RGB" else node.clamp_result, *args)
        if kind in {"MATH", "VECT_MATH"} and node.operation in {
            "ADD", "SUBTRACT", "MULTIPLY", "DIVIDE", "POWER", "MULTIPLY_ADD", "SCALE",
        }:
            args = [read(i) for i in inputs if i.enabled]
            return (kind, node.operation, getattr(node, "use_clamp", False), *args)
        raise MaterialError(f"Unsupported Base Color node: {node.name} ({kind}.{output})")

    return read(socket)


def tiled(expr):
    """Factor a single direct, repeating image out of a product of mesh-backed tints."""
    if (expr[0] == "IMAGE" and expr[2] in {"REPEAT", "MIRROR"}
            and expr[-1][0] == "FIELD" and expr[-1][-1] == "UV"):
        return expr, ("CONST", (1.0,))
    if (expr[:2] == ("MIX", "MULTIPLY") and not expr[3] and expr[4] == ("CONST", (1.0,))):
        for i, other in ((5, 6), (6, 5)):
            if not any(_image_coords(expr[other])):
                result = tiled(expr[i])
                if result:
                    image, tint = result
                    return image, (*expr[:i], tint, *expr[i + 1:])
    return None


class Sampler:
    def __init__(self, mesh):
        self.mesh = mesh
        self.fields = {}
        self.images = {}
        self.loops = _array(mesh.loop_triangles, "loops", 3, np.int32)
        self.vertices = _array(mesh.loop_triangles, "vertices", 3, np.int32)
        self.faces = _array(mesh.loop_triangles, "polygon_index", 1, np.int32).ravel()

    def evaluate(self, expr, triangles, weights, gradients):
        cache = {}

        def ev(item):
            if item not in cache:
                cache[item] = compute(item)
            return cache[item]

        def compute(item):
            op = item[0]
            if op == "CONST":
                return np.asarray(item[1][:3], dtype=np.float64)[None, :]
            if op == "FIELD":
                _, name, field, width, _ = item
                attr = self.mesh.attributes[name]
                if name not in self.fields:
                    values = _array(attr.data, field, width)[:, :3]
                    self.fields[name] = np.pad(values, ((0, 0), (0, 1))) if width == 2 else values
                values = self.fields[name]
                if attr.domain == "FACE":
                    return values[self.faces[triangles]]
                indices = self.loops if attr.domain == "CORNER" else self.vertices
                return np.einsum("ni,nij->nj", weights, values[indices[triangles]])
            if op == "IMAGE":
                _, image, mode, interpolation, coords = item
                if image not in self.images:
                    self.images[image] = [linear_pixels(image)]
                pyramid = self.images[image]
                uv = ev(coords)
                if uv.shape[1] != 3 or not np.isfinite(uv).all():
                    raise MaterialError("Texture coordinates must be finite vectors")
                uv = np.broadcast_to(uv, (len(triangles), 3))
                # Estimate the source footprint of a destination texel. Keep a
                # filtered pyramid in memory only for this bake.
                duv = gradients.get(coords)
                if duv is None:
                    return _sample(pyramid[0], uv, mode, interpolation)
                size = np.array(pyramid[0].shape[1::-1])
                rho = np.linalg.norm(duv[triangles] * size, axis=2).max(axis=1)
                lod = np.floor(np.log2(np.maximum(1, rho))).astype(int).clip(0, int(math.log2(max(size))))
                while len(pyramid) <= lod.max():
                    p = pyramid[-1]
                    h, w = p.shape[:2]
                    pyramid.append(_resize_axis(_resize_axis(p, max(1, h // 2), 0), max(1, w // 2), 1))
                result = np.empty((len(triangles), 3))
                for level in np.unique(lod):
                    mask = lod == level
                    result[mask] = _sample(pyramid[level], uv[mask], mode, interpolation)
                return result
            if op == "XYZ":
                value = ev(item[2])
                return value if value.shape[1] == 1 else value[:, item[1]:item[1] + 1]
            if op == "MIX":
                _, mode, clamp_factor, clamp_result, fac, first, second = item
                factor, a, b = ev(fac), ev(first), ev(second)
                if factor.shape[1] != 1:
                    raise MaterialError("Color-to-scalar mix factors are unsupported")
                if clamp_factor:
                    factor = factor.clip(0, 1)
                blend = {"MULTIPLY": np.multiply, "ADD": np.add, "SUBTRACT": np.subtract}
                mixed = b if mode == "MIX" else blend[mode](a, b)
                result = a + (mixed - a) * factor
                return result.clip(0, 1) if clamp_result else result
            _, operation, clamp, *args = item
            a, b, *rest = map(ev, args)
            if op == "MATH" and any(v.shape[1] != 1 for v in (a, b, *rest)):
                raise MaterialError("Implicit color-to-scalar math is unsupported")
            if operation == "DIVIDE":
                result = np.divide(a, b, out=np.zeros(np.broadcast_shapes(a.shape, b.shape)), where=b != 0)
            elif operation == "MULTIPLY_ADD":
                result = a * b + rest[0]
            else:
                result = {"MULTIPLY": np.multiply, "SCALE": np.multiply, "ADD": np.add,
                          "SUBTRACT": np.subtract, "POWER": np.power}[operation](a, b)
            return result.clip(0, 1) if clamp else result

        with np.errstate(over="ignore", invalid="ignore"):
            result = ev(expr)
        if not np.isfinite(result).all():
            raise MaterialError("Invalid Base Color calculation")
        return result

    def tints(self, labels, factors):
        """Store linear multipliers, not sampled albedo. UV phase and texel density stay intact."""
        values = np.ones((len(self.mesh.loops), 3), np.float32)
        for slot, expr in factors.items():
            tris = np.flatnonzero(labels[self.faces] == slot)
            for start in range(0, len(tris), 16384):
                group = tris[start:start + 16384]
                values[self.loops[group].ravel()] = self.evaluate(
                    expr, np.repeat(group, 3), np.tile(np.eye(3), (len(group), 1)), {},
                )
        if not np.isfinite(values).all():
            raise MaterialError("Tiled tint exceeds the range of a corner vector")
        return values


def _layout(mesh, transform, faces, size):
    """Project each polygon to its own rectangle. No edits to existing UV charts or topology."""
    coords = _array(mesh.vertices, "co", 3) @ transform.T
    loops = _array(mesh.loops, "vertex_index", 1, np.int32).ravel()
    points = coords[loops]
    starts = _array(mesh.polygons, "loop_start", 1, np.int32).ravel()
    counts = _array(mesh.polygons, "loop_total", 1, np.int32).ravel()
    parent = np.repeat(np.arange(len(counts)), counts)
    following = np.arange(len(points)) + 1
    following[starts + counts - 1] = starts
    relative = points - points[starts[parent]]
    edges = points[following] - points
    lengths = np.linalg.norm(edges, axis=1)
    longest = np.maximum.reduceat(lengths, starts)
    indices = np.minimum.reduceat(np.where(lengths == longest[parent], np.arange(len(points)), len(points)), starts)
    x = edges[indices] / np.maximum(longest[:, None], 1e-30)
    normal = np.add.reduceat(np.cross(relative, edges), starts, axis=0)
    y = np.cross(normal, x)
    y /= np.maximum(np.linalg.norm(y, axis=1)[:, None], 1e-30)
    local = np.einsum("ij,ikj->ik", relative, np.stack((x, y), axis=1)[parent])
    local -= np.minimum.reduceat(local, starts, axis=0)[parent]
    extents = np.maximum.reduceat(local, starts, axis=0)
    if not np.isfinite(extents).all() or np.any(extents[faces] <= 1e-12):
        raise MaterialError("Cannot unwrap a zero-area polygon")
    local /= np.maximum(extents[parent], 1e-30)
    # Two texels of dilation on every side, with at least two interior
    # samples even for narrow strips. Refuse an undersized map, never overlap.
    order = faces[np.argsort(-extents[faces, 1], kind="stable")]
    offset = np.zeros_like(extents)

    def pack(scale):
        dims = np.maximum(2, np.ceil(extents * scale).astype(int)) + 4
        left = top = row = 0
        for i in order:
            w, h = dims[i]
            if left + w > size:
                left, top, row = 0, top + row, 0
            if top + h > size or w > size:
                return None
            offset[i] = left, top
            left += w
            row = max(row, h)
        return dims

    lo, hi = 0, size / max(extents[faces].max(), np.sqrt(np.prod(extents[faces], axis=1).sum()))
    for _ in range(12):
        mid = (lo + hi) / 2
        if pack(mid) is None:
            hi = mid
        else:
            lo = mid
    dims = pack(lo)
    if dims is None:
        raise MaterialError(f"{size}² cannot fit {len(faces):,} padded faces; increase Texture Resolution")
    return offset[parent] + 2.5 + local * (dims[parent] - 5)


def _image_coords(expr):
    if expr[0] == "IMAGE":
        yield expr[-1]
    else:
        for arg in expr[1:]:
            if isinstance(arg, tuple) and isinstance(arg[0], str):
                yield from _image_coords(arg)


def _raster(sampler, canvas, layout, triangles, expr):
    """Batch barycentric samples; flatten only the current chunk of triangle bounding boxes."""
    xy = layout[sampler.loops[triangles]]
    edges = xy[:, 1:] - xy[:, :1]
    if np.any(np.linalg.det(edges) <= 1e-12):
        raise MaterialError("A folded or degenerate face cannot be baked; triangulate it first")
    inv = np.linalg.inv(edges)
    gradients = {}
    for coords in set(_image_coords(expr)):
        if any(_image_coords(coords)):
            raise MaterialError("Image-driven texture coordinates are unsupported")
        samples = sampler.evaluate(coords, np.repeat(triangles, 3), np.tile(np.eye(3), (len(triangles), 1)), {})
        values = np.broadcast_to(samples, (len(triangles) * 3, 3)).reshape(-1, 3, 3)
        grad = np.zeros((len(sampler.loops), 2, 2))
        grad[triangles] = inv @ (values[:, 1:, :2] - values[:, :1, :2])
        gradients[coords] = grad
    lo = np.floor(xy.min(axis=1)).astype(int)
    extent = np.floor(xy.max(axis=1)).astype(int) - lo + 1
    counts = np.prod(extent, axis=1)
    end = np.cumsum(counts)
    for start in range(0, int(end[-1]), 65536):
        steps = np.arange(start, min(start + 65536, end[-1]))
        ids = np.searchsorted(end, steps, side="right")
        sub = steps - end[ids] + counts[ids]
        pixels = lo[ids] + np.stack((sub % extent[ids, 0], sub // extent[ids, 0]), axis=1)
        rel = pixels + 0.5 - xy[ids, 0]
        bary = np.einsum("ni,nij->nj", rel, inv[ids])
        weights = np.column_stack((1 - bary.sum(axis=1), bary))
        keep = weights.min(axis=1) >= -1e-7
        if np.any(keep):
            x, y = pixels[keep].T
            canvas[y, x] = sampler.evaluate(expr, triangles[ids[keep]], weights[keep], gradients)


def atlas(mesh, transform, sampler, expressions, size):
    labels = _array(mesh.polygons, "material_index", 1, np.int32).ravel()
    faces = np.flatnonzero(np.isin(labels, list(expressions)))
    layout = _layout(mesh, transform, faces, size)
    canvas = np.full((size, size, 3), np.nan, np.float32)
    for slot, expr in expressions.items():
        tris = np.flatnonzero(labels[sampler.faces] == slot)
        _raster(sampler, canvas, layout, tris, expr)
    # Propagate valid edge colors into the padding without wrapping across
    # opposite image borders. The two-pixel private margin prevents bleed.
    for _ in range(2):
        for axis in (0, 1):
            valid = np.isfinite(canvas[:, :, 0])
            for step in (1, -1):
                use = np.roll(valid, step, axis) & ~np.isfinite(canvas[:, :, 0])
                use.swapaxes(0, axis)[0 if step == 1 else -1] = False
                y, x = np.where(use)
                canvas[y, x] = canvas[y - (step if axis == 0 else 0), x - (step if axis == 1 else 0)]
    canvas[np.isnan(canvas)] = 0
    loops = np.repeat(np.isin(labels, list(expressions)), _array(mesh.polygons, "loop_total", 1, np.int32).ravel())
    return canvas, loops, layout[loops] / size
