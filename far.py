"""Distance LOD: replace shallow bends with chords on a private mesh."""

import math
import uuid
from collections import defaultdict

import bmesh
import numpy as np
from mathutils.bvhtree import BVHTree

from . import appearance


_ANGLE = math.radians(14)
_MAX_UV_SCALE_CHANGE = 1.5


def _spans(guard, transform, error):
    """Measure each piece in world units, including non-uniform object scale."""
    points = guard.positions @ transform.T
    spans = {}
    for label, indices in enumerate(guard.parts, 1):
        if len(indices) <= 8:
            continue
        local = points[indices]
        local = local - local.mean(axis=0)
        _, axes = np.linalg.eigh(local.T @ local)
        projection = local @ axes
        width, depth, length = np.ptp(projection, axis=0)
        if length <= 3 * max(width, depth):
            continue
        along = projection[:, 2]
        left = along <= along.min() + length * 0.0125
        right = along >= along.max() - length * 0.0125
        if min(left.sum(), right.sum()) < 2:
            continue
        starts = set(np.array(indices)[left].tolist())
        ends = set(np.array(indices)[right].tolist())
        spans[label] = starts, ends, length * error
    return spans


def _edges(bm, mesh, template, surface, labels, spans):
    """Preserve joints, material borders, hard creases and paint transitions."""
    openings = defaultdict(set)
    for edge in bm.edges:
        if edge.is_boundary:
            openings[labels[edge.verts[0].index]].update(v.index for v in edge.verts)
        elif not edge.is_contiguous:
            for v in edge.verts:
                spans.pop(labels[v.index], None)
    for label in list(spans):
        starts, ends, _ = spans[label]
        rim = openings.get(label)
        # A part open on just one end is often fitted into another object.
        if rim and not (rim & starts and rim & ends):
            del spans[label]

    fields = []
    periods = appearance.tile_periods(template) if surface else {}
    if surface:
        materials = appearance._array(mesh.polygons, "material_index", 1, np.int32).ravel()
        sizes = appearance._array(mesh.polygons, "loop_total", 1, np.int32).ravel()
        loop_material = np.repeat(materials, sizes)
        for channel in surface.channels:
            data = mesh.attributes[channel.name].data
            values = appearance._array(data, channel.field, channel.width)
            fields.append((channel, values))
            if channel.uv:
                # REPEAT is Blender's default even on atlases. Require
                # actual evidence of multiple tiles on this material.
                for mat, name in list(periods):
                    if name == channel.name:
                        used = values[loop_material == mat]
                        if not len(used) or np.ptp(used, axis=0).max() <= 1 + 2e-5:
                            del periods[mat, name]
    # BMLoop indices aren't guaranteed to be initialized on import.
    for face in bm.faces:
        for loop, index in zip(face.loops, mesh.polygons[face.index].loop_indices):
            loop.index = index
    tiled_materials = {index for index, name in periods if any(ch.uv and ch.name == name for ch, _ in fields)}

    def compatible(edge):
        if not edge.is_contiguous or not edge.smooth:
            return False
        a, b = edge.link_loops
        mat = a.face.material_index
        if mat != b.face.material_index or a.face.smooth != b.face.smooth:
            return False
        if edge.seam and mat not in tiled_materials:
            return False
        for channel, values in fields:
            first = values[[a.index, a.link_loop_next.index]]
            second = values[[b.link_loop_next.index, b.index]]
            delta = first - second
            if channel.uv:
                period = periods.get((mat, channel.name))
                if period:
                    # Permit reprojecting small phase differences on tiling
                    # textures only. An atlas seam must remain a boundary.
                    delta -= period * np.rint(delta / period)
                if np.abs(delta).max() > (0.075 if period else 2e-5):
                    return False
            elif channel.color and np.abs(delta).max() > 0.03:
                return False
            elif not channel.color and np.abs(delta).max() > 2e-5 and (
                np.max(np.abs(first[0] - first[1])) <= 2e-5 and np.max(np.abs(second[0] - second[1])) <= 2e-5
            ):
                # Guard discontinuous constant fields, but let varying
                # coordinates follow the retained corners of a bent strip.
                return False
        return True

    return [edge for edge in bm.edges if labels[edge.verts[0].index] in spans and compatible(edge)]


def _triangles(mesh, tag, transform):
    points = appearance._array(mesh.vertices, "co", 3) @ transform.T
    labels = appearance._array(mesh.attributes[tag].data, "value", 1, np.int32).ravel()
    mesh.calc_loop_triangles()
    triangles = appearance._array(mesh.loop_triangles, "vertices", 3, np.int32)
    by_part = defaultdict(list)
    for label, tri in zip(labels[triangles[:, 0]], triangles):
        by_part[label].append(tri)
    return points, by_part


def _within(points, other, limit):
    """Sample both vertices and triangle interiors, not just bounding boxes."""
    vertices = other.reshape((-1, 3))
    tree = BVHTree.FromPolygons(
        vertices.tolist(), np.arange(len(vertices)).reshape((-1, 3)).tolist(), all_triangles=True,
    )
    samples = np.concatenate((
        points.reshape((-1, 3)), points.mean(axis=1),
        ((points + np.roll(points, 1, axis=1)) * 0.5).reshape((-1, 3)),
    ))
    return all(tree.find_nearest(point, limit)[2] is not None for point in samples.tolist())


def _uv_scales(mesh, names):
    """Signed orientation and the two principal UV scales of each triangle."""
    positions = appearance._array(mesh.vertices, "co", 3)
    points = positions[appearance._array(mesh.loop_triangles, "vertices", 3, np.int32)]
    inverse = np.linalg.pinv(points[:, 1:] - points[:, :1])
    loops = appearance._array(mesh.loop_triangles, "loops", 3, np.int32)
    for name in names:
        uv = appearance._array(mesh.attributes[name].data, "vector", 2)[loops]
        delta = uv[:, 1:] - uv[:, :1]
        if not np.isfinite(delta).all():
            yield None
            return
        scales = np.linalg.svd(inverse @ delta, compute_uv=False)
        yield np.sign(np.linalg.det(delta)), scales


def _bad_triangles(mesh, candidate, origins, names, *, check_scale=True):
    """Check against the actual parent side, not a nearby opposite side of a thin part."""
    faces = appearance._array(candidate.loop_triangles, "polygon_index", 1, np.int32).ravel()
    parents = origins[faces]
    original = appearance._array(mesh.polygons, "normal", 3)[parents]
    normals = appearance._array(candidate.loop_triangles, "normal", 3)
    bad = ~(np.einsum("ij,ij->i", original, normals) >= 0.7)
    if names:
        if any(name not in candidate.attributes for name in names):
            return np.ones_like(bad)
        source = appearance._array(mesh.loop_triangles, "polygon_index", 1, np.int32).ravel()
        # A polygon can have more than one triangle. Compare the output
        # against the range on its parent, including deliberately mirrored UVs.
        for before, after in zip(_uv_scales(mesh, names), _uv_scales(candidate, names)):
            if before is None or after is None:
                return np.ones_like(bad)
            sign, scale = before
            new_sign, new_scale = after
            lower = np.full((len(mesh.polygons), 2), np.inf)
            np.minimum.at(lower, source, scale)
            winding = np.zeros(len(mesh.polygons))
            np.add.at(winding, source, sign)
            bad |= (winding[parents] * new_sign <= 0) & (lower[parents, 1] > 1e-10)
            if not check_scale:
                continue
            upper = np.zeros_like(lower)
            np.maximum.at(upper, source, scale)
            bad |= np.any(
                (new_scale * _MAX_UV_SCALE_CHANGE + 1e-10 < lower[parents])
                | (new_scale > upper[parents] * _MAX_UV_SCALE_CHANGE + 1e-10), axis=1,
            )
    return bad


def _bad_sides(mesh, candidate, origins, guard, surface):
    if guard.settings.outer_shell and surface is None:
        # A chord can span faces with different native texel densities.
        # Even with reprojection off, never feed a folded UV side to the shell.
        return _bad_triangles(mesh, candidate, origins, mesh.uv_layers.keys(), check_scale=False)
    names = [ch.name for ch in surface.channels if ch.uv] if surface else []
    return _bad_triangles(mesh, candidate, origins, names)


def check_collapse(mesh, candidate, guard, surface):
    """Keep the checked bend result if Collapse would damage a side or its UVs."""
    layer = candidate.attributes.get(guard.side_tag or surface.tag)
    if not layer:
        return "Far LOD face provenance was lost"
    origins = appearance._array(layer.data, "value", 1, np.int32).ravel()
    if np.any(origins < 0) or np.any(origins >= len(mesh.polygons)):
        return "Far LOD face provenance became invalid"
    bad = _bad_sides(mesh, candidate, origins, guard, surface)
    if np.any(bad):
        labels = appearance._array(candidate.attributes[guard.component_tag].data, "value", 1, np.int32).ravel()
        triangles = appearance._array(candidate.loop_triangles, "vertices", 3, np.int32)
        guard.out_of_bounds.update(labels[triangles[bad, 0]])
        return f"Far LOD face orientation or UV scale changed too much on {len(guard.out_of_bounds)} of {len(guard.parts)} parts"
    return ""


def _measure(before, after, spans):
    original, source = before
    reduced, target = after
    changed = set()
    failed = set()
    for label, (_, _, limit) in spans.items():
        if not target[label] or len(target[label]) >= len(source[label]):
            continue
        a = original[source[label]]
        b = reduced[target[label]]
        if not _within(a, b, limit) or not _within(b, a, limit):
            failed.add(label)
        else:
            changed.add(label)
    return changed, failed


def _dissolve(mesh, template, guard, surface, staging, spans, labels):
    bm = bmesh.new()
    try:
        bm.from_mesh(mesh)
        parent = bm.faces.layers.int.new("__lodgen_side_" + uuid.uuid4().hex)
        for face in bm.faces:
            face[parent] = face.index
        edges = _edges(bm, mesh, template, surface, labels, spans)
        tips = {v for start, end, _ in spans.values() for v in start | end}
        fixed = [(v, labels[v.index]) for v in bm.verts if v.index in tips or v.index + 1 in guard.anchors]
        verts = [
            v for v in bm.verts if labels[v.index] in spans
            and v.index not in tips and v.index + 1 not in guard.anchors
        ]
        if not verts or not edges:
            return None, None, set()
        delimit = {"MATERIAL", "SHARP"}
        if not surface or not surface.channels:
            delimit.update({"UV", "SEAM"})
        # On regular quad strips the cross edges dissolve but redundant
        # two-edge vertices can remain along the sides of each n-gon.
        strips = [v for v in verts if all(len(f.verts) == 4 for f in v.link_faces)]
        bmesh.ops.dissolve_limit(bm, angle_limit=_ANGLE, verts=verts, edges=edges, delimit=delimit)
        redundant = [
            v for v in strips if v.is_valid and v.is_manifold and len(v.link_edges) == 2
            and v.calc_edge_angle() <= _ANGLE
        ]
        if redundant:
            bmesh.ops.dissolve_verts(bm, verts=redundant)
        lost = {label for v, label in fixed if not v.is_valid}
        bm.normal_update()
        part = bm.verts.layers.int[guard.component_tag]
        ngons = [f for f in bm.faces if len(f.verts) > 3 and f.verts[0][part] in spans]
        if ngons:
            bmesh.ops.triangulate(bm, faces=ngons)
        candidate = mesh.copy()
        staging.meshes.append(candidate)
        candidate.use_fake_user = False
        bm.to_mesh(candidate)
        candidate.update()
        attribute = candidate.attributes[parent.name]
        origins = appearance._array(attribute.data, "value", 1, np.int32).ravel()
        candidate.attributes.remove(attribute)
        return candidate, origins, lost
    finally:
        bm.free()


def straighten(mesh, template, guard, surface, staging):
    """Return a checked mesh, its fixed end vertices and the number of simplified parts."""
    transform = np.array(template.matrix_world.to_3x3())
    spans = _spans(guard, transform, guard.settings.far_error)
    if not spans:
        return None, [], 0
    tag = guard.component_tag
    labels = appearance._array(mesh.attributes[tag].data, "value", 1, np.int32).ravel()
    before = _triangles(mesh, tag, transform)
    # Re-run without outliers so a pronounced bend on one piece cannot
    # prevent simplifying the gentle bends on other pieces.
    for _ in range(2):
        candidate, origins, lost = _dissolve(mesh, template, guard, surface, staging, spans, labels)
        if candidate is None:
            break
        layout = {(a.name, a.domain, a.data_type) for a in candidate.attributes}
        if any(
            (a.name, a.domain, a.data_type) not in layout
            for a in mesh.attributes if not a.name.startswith(".select_")
        ):
            staging.discard_mesh(candidate)
            break
        if surface:
            try:
                # The dissolve retains the original corner colors and scalar
                # fields. Only tiling UVs may need their phase reconstructed.
                surface.transfer(candidate, uv_only=True)
            except appearance.TransferError:
                staging.discard_mesh(candidate)
                break
        changed, failed = _measure(before, _triangles(candidate, tag, transform), spans)
        bad = _bad_sides(mesh, candidate, origins, guard, surface)
        if np.any(bad):
            ids = appearance._array(candidate.attributes[tag].data, "value", 1, np.int32).ravel()
            triangles = appearance._array(candidate.loop_triangles, "vertices", 3, np.int32)
            failed.update(ids[triangles[bad, 0]])
        changed.difference_update(lost, failed)
        if changed != spans.keys():
            staging.discard_mesh(candidate)
            if not changed:
                break
            spans = {label: span for label, span in spans.items() if label in changed}
            continue
        if guard.check(candidate, check_bounds=False):
            staging.discard_mesh(candidate)
            break
        ends = {
            (label, tuple(guard.positions[i])) for label in changed
            for i in spans[label][0] | spans[label][1]
        }
        pins = set()
        for v, item in zip(candidate.vertices, candidate.attributes[tag].data):
            point = (item.value, tuple(v.co))
            if point in ends:
                pins.add(v.index)
                ends.remove(point)
        if ends:
            staging.discard_mesh(candidate)
            break
        if guard.anchor_tag:
            pins.update(
                i for i, item in enumerate(candidate.attributes[guard.anchor_tag].data)
                if item.value in guard.anchors
            )
        guard.finish(candidate)
        return candidate, sorted(pins), len(changed)
    return None, [], 0
