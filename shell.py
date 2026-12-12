"""Experimental distant exterior: trim low-visibility patches on private meshes."""

import itertools
import math
import uuid
from collections import Counter

import bmesh
import numpy as np
from mathutils import Vector
from mathutils.bvhtree import BVHTree

from . import appearance, far, materials


# Measure in fractions of the enclosing sphere's diameter. This is a distant
# prop, approximately 64 pixels across, not a close-up or a walkable interior.
_PIXELS = 64
_PATCH_COS = math.cos(math.radians(28))
_MAX_TRIANGLES = 50_000
_CUT_LIMITS = (0.75, 0.35)


def opaque(mesh, template):
    """Only treat surfaces we understand as solid occluders, including object overrides."""
    for index in {face.material_index for face in mesh.polygons}:
        slot = template.material_slots[index] if index < len(template.material_slots) else None
        if slot and slot.link == "OBJECT":
            material = slot.material
        else:
            material = mesh.materials[index] if index < len(mesh.materials) else None
        if material:
            try:
                materials._shader(material)
            except materials.MaterialError:
                return False
    return True


def _frame(template, guard):
    # Strip world rotation/reflection, retaining scale and shear. All trials
    # share the same projection, even when removing vertices changes the mean.
    _, scales, axes = np.linalg.svd(np.array(template.matrix_world.to_3x3()))
    if scales[-1] <= 0:
        return None
    stretch = (axes.T * scales) @ axes
    points = guard.positions[sorted(guard.rendered)]
    center = points.mean(axis=0)
    span = 2 * np.linalg.norm((points - center) @ stretch, axis=1).max()
    if not math.isfinite(span) or span <= 0:
        return None
    return center, stretch / span


class _Surface:
    def __init__(self, mesh, frame):
        center, transform = frame
        self.points = (appearance._array(mesh.vertices, "co", 3) - center) @ transform
        mesh.calc_loop_triangles()
        self.faces = appearance._array(mesh.loop_triangles, "polygon_index", 1, np.int32).ravel()
        triangles = appearance._array(mesh.loop_triangles, "vertices", 3, np.int32)
        corners = self.points[triangles]
        self.centers = corners.mean(axis=1)
        cross = np.cross(corners[:, 1] - corners[:, 0], corners[:, 2] - corners[:, 0])
        lengths = np.linalg.norm(cross, axis=1)
        self.tree = None
        if len(triangles) and np.all(lengths > 1e-14):
            self.normals = cross / lengths[:, None]
            self.tree = BVHTree.FromPolygons(self.points.tolist(), triangles.tolist(), all_triangles=True)


def _views(directions, size):
    grid = (np.arange(size) + 0.5) / size - 0.5
    for direction in directions:
        x = np.cross(direction, np.eye(3)[np.argmin(np.abs(direction))])
        x /= np.linalg.norm(x)
        y = np.cross(direction, x)
        origins = direction + grid[:, None, None] * x + grid[None, :, None] * y
        yield origins.reshape((-1, 3)).tolist(), Vector(-direction)


def _visibility(surface):
    """Combine exposure at triangle centres with projected cost, including narrow seams."""
    # Equal-area bands and a golden-angle step avoid privileging one model axis.
    samples = np.arange(32) + 0.5
    z = 2 * samples / len(samples) - 1
    r = np.sqrt(1 - z * z)
    angle = math.pi * (3 - math.sqrt(5)) * samples
    directions = np.column_stack((r * np.cos(angle), r * np.sin(angle), z))
    tree = surface.tree
    centers = (surface.centers + 1e-6 * surface.normals).tolist()
    exposed = np.zeros(len(centers))
    total = np.zeros(len(centers))
    hits = np.zeros(len(centers))
    gaps = np.zeros(len(centers))
    size = 80
    for axis, (origins, ray) in zip(directions, _views(directions, size)):
        weight = np.maximum(0, surface.normals @ axis)
        total += weight
        outward = -ray
        for i in np.flatnonzero(weight > 1e-4):
            if tree.ray_cast(centers[i], outward)[2] is None:
                exposed[i] += weight[i]
        step = 1e-5 * ray
        for origin in origins:
            point, normal, i, _ = tree.ray_cast(origin, ray)
            if i is None or normal.dot(ray) >= 0:
                continue
            hits[i] += 1
            # A lip backed by another front face is cheaper than an equally
            # narrow strip that is all that closes a gap between two pieces.
            _, behind, _, _ = tree.ray_cast(point + step, ray)
            if behind is None or behind.dot(ray) >= 0:
                gaps[i] += 1
    # Mean positive projected cosine over a sphere is 1/4.
    factor = 4 * (_PIXELS / size) ** 2 / len(directions)
    return exposed / total, hits * factor, gaps * factor


def _coverage(before, after):
    """Return accepted loss or a patch-repair hint for diffuse coverage loss."""
    axes = np.array([v for v in itertools.product((-1, 0, 1), repeat=3) if any(v)], dtype=float)
    axes /= np.linalg.norm(axes, axis=1)[:, None]
    covered = 0
    missed = Counter()
    # Supersample so the score is less sensitive to subpixel cracks lining
    # up with the grid. A contiguous 3x3 loss spans more than one far pixel.
    size = 2 * _PIXELS
    for origins, ray in _views(axes, size):
        misses = np.zeros(len(origins), dtype=bool)
        hits = 0
        for i, origin in enumerate(origins):
            _, normal, triangle, distance = before.tree.ray_cast(origin, ray)
            if normal is None:
                continue
            hits += 1
            _, other, _, depth = after.tree.ray_cast(origin, ray)
            # Keep two-sided coverage too. A grazing ray may move along
            # the surface a little, but not fall through to a distant layer.
            misses[i] = (
                other is None or (normal.dot(ray) < 0 <= other.dot(ray))
                or depth - distance > 2 / _PIXELS
            )
            if misses[i]:
                missed[before.faces[triangle]] += 1
        grid = misses.reshape((size, size))
        rows = grid[:, :-2] & grid[:, 1:-1] & grid[:, 2:]
        if misses.sum() > hits / _PIXELS or np.any(rows[:-2] & rows[1:-1] & rows[2:]):
            return None, None
        covered += hits
    if not covered:
        return None, None
    lost = missed.total()
    excess = lost - covered // (2 * _PIXELS)
    if excess > 0:
        return None, (missed, excess)
    return lost / covered, None


def _weld(bm, points, guard, savings):
    """Snap isolated subpixel bevels to existing endpoints, never across components."""
    pins = bm.verts.layers.int.get(guard.anchor_tag) if guard.anchor_tag else None
    pairs = {}
    used = set()
    for edge in bm.edges:
        if 2 * len(pairs) + 2 > savings:
            break
        if not edge.is_contiguous or edge.seam or not edge.smooth:
            continue
        a, b = edge.verts
        if a in used or b in used or a.is_boundary or b.is_boundary or not (a.is_manifold and b.is_manifold):
            continue
        if np.linalg.norm(points[a.index] - points[b.index]) > 1 / (8 * _PIXELS):
            continue
        if pins and a[pins] and b[pins]:
            continue
        if pins and b[pins]:
            a, b = b, a
        if any(len(f.verts) != 3 or f.material_index != edge.link_faces[0].material_index
               for v in (a, b) for f in v.link_faces):
            continue
        # Link condition: merging must not join unrelated fans of faces.
        common = {e.other_vert(a) for e in a.link_edges} & {e.other_vert(b) for e in b.link_edges}
        if len(common) == 2:
            pairs[b] = a
            used.update((a, b))
    if pairs:
        bmesh.ops.weld_verts(bm, targetmap=pairs)
        bm.normal_update()
        bm.verts.index_update()
        bm.faces.index_update()
    return len(pairs)


def _islands(faces, *, excluded=(), normals=None):
    """Edge-connected face sets; optionally stop at a material or surface break."""
    seen = set(excluded)
    for face in faces:
        if face in seen:
            continue
        seen.add(face)
        patch = [face]
        for current in patch:
            for edge in current.edges:
                for other in edge.link_faces:
                    if other in seen:
                        continue
                    if normals is not None and (
                        other.material_index != face.material_index
                        or normals[current.index] @ normals[other.index] < _PATCH_COS
                    ):
                        continue
                    seen.add(other)
                    patch.append(other)
        yield patch


def _patches(bm, surface, guard):
    """Rank whole patches rather than punching out individual triangles."""
    normals = np.zeros((len(bm.faces), 3))
    np.add.at(normals, surface.faces, surface.normals)
    normals /= np.maximum(np.linalg.norm(normals, axis=1)[:, None], 1e-20)
    labels = bm.verts.layers.int[guard.component_tag]
    patches = list(_islands(bm.faces, normals=normals))
    if len(patches) == len(guard.parts):
        return []
    exposure, hits, gaps = _visibility(surface)
    indices = np.empty(len(bm.faces), dtype=int)
    for i, patch in enumerate(patches):
        for face in patch:
            indices[face.index] = i
    ids = indices[surface.faces]
    cost = np.bincount(ids, weights=hits)
    size = np.bincount(ids)
    risk = np.bincount(ids, weights=gaps)
    peak = np.zeros(len(patches))
    np.maximum.at(peak, ids, exposure)
    # Charge more than twice for unbacked pixels. Exposed centres still
    # protect thin details missed entirely by the pixel grid.
    rank = np.maximum.reduce((peak * 0.8, cost / size, 2.25 * risk / size))
    # Even a tiny or fully obscured component must keep its main surface.
    strongest = {}
    for i, patch in enumerate(patches):
        face = patch[0]
        key = face.verts[0][labels], face.material_index
        if key not in strongest or cost[i] > cost[strongest[key]]:
            strongest[key] = i
    rank[list(strongest.values())] = np.inf
    return [(rank[i], patches[i], size[i]) for i in np.argsort(rank, kind="stable") if rank[i] <= _CUT_LIMITS[0]]


def _removals(bm, guard, patches, savings, limit, skip=()):
    pins = bm.verts.layers.int.get(guard.anchor_tag) if guard.anchor_tag else None
    labels = bm.verts.layers.int[guard.component_tag]
    removed = set()
    for rank, patch, cost in patches:
        if rank > limit or savings <= 0:
            break
        if cost > savings + 1 or patch[0].verts[0][labels] in skip:
            continue
        removed.update(patch)
        if pins and any(v[pins] and all(f in removed for f in v.link_faces) for f in patch for v in f.verts):
            removed.difference_update(patch)
        else:
            savings -= cost
    return _connected_cuts(bm, labels, removed)


def _connected_cuts(bm, labels, removed):
    # Restore a part locally if the cut left separate islands or a pinched boundary.
    failed = set()
    for v in bm.verts:
        if sum(sum(f not in removed for f in e.link_faces) == 1 for e in v.link_edges) > 2:
            failed.add(v[labels])
    parts = set()
    for island in _islands(bm.faces, excluded=removed):
        label = island[0].verts[0][labels]
        if label in parts:
            failed.add(label)
        parts.add(label)
    return sorted(f.index for f in removed if f.verts[0][labels] not in failed), failed


def _repair(bm, guard, patches, cut, parents, feedback):
    """Buy back the most missed samples per triangle, then recheck connectivity."""
    missed, excess = feedback
    bm.faces.ensure_lookup_table()
    removed = {bm.faces[i] for i in cut}
    ranked = []
    for _, patch, cost in patches:
        if patch[0] in removed:
            hits = sum(missed[parents[f.index]] for f in patch)
            if hits:
                ranked.append((hits / cost, hits, patch))
    for _, hits, patch in sorted(ranked, key=lambda item: -item[0]):
        removed.difference_update(patch)
        excess -= hits
        if excess <= 0:
            return _connected_cuts(bm, bm.verts.layers.int[guard.component_tag], removed)[0]
    return []


def _cuts(bm, guard, patches, surface, savings):
    """Reallocate rejected cuts to other parts, keeping the less aggressive fallback."""
    if not patches:
        return
    counts = np.bincount(surface.faces)
    previous = None
    for limit in _CUT_LIMITS:
        cut, failed = _removals(bm, guard, patches, savings, limit)
        if failed:
            retry, _ = _removals(bm, guard, patches, savings, limit, failed)
            if counts[retry].sum() > counts[cut].sum():
                yield retry
        if cut and cut != previous:
            yield cut
            previous = cut


def _candidate(bm, mesh, staging):
    candidate = mesh.copy()
    staging.meshes.append(candidate)
    candidate.use_fake_user = False
    bm.to_mesh(candidate)
    candidate.update()
    return candidate


def _cut_mesh(bm, mesh, staging, removed):
    trial = bm.copy()
    try:
        trial.faces.ensure_lookup_table()
        faces = [trial.faces[i] for i in removed]
        affected = {v for f in faces for v in f.verts}
        bmesh.ops.delete(trial, geom=faces, context="FACES")
        # Loose edges left by earlier decimation can keep culled vertices
        # alive. Do not sweep unrelated authoring wires.
        orphaned = [v for v in affected if v.is_valid and not v.link_faces]
        if orphaned:
            bmesh.ops.delete(trial, geom=orphaned, context="VERTS")
        trial.normal_update()
        return _candidate(trial, mesh, staging)
    finally:
        trial.free()


def _valid(mesh, candidate, guard, *, bounds):
    layout = {(a.name, a.domain, a.data_type) for a in candidate.attributes}
    return (
        all((a.name, a.domain, a.data_type) in layout for a in mesh.attributes if not a.name.startswith(".select_"))
        and not guard.check(candidate, check_bounds=bounds)
    )


def trim(mesh, template, guard, surface, staging, requested):
    """Return a checked alternative to Collapse, its sampled loss and transfer status."""
    mesh.calc_loop_triangles()
    if len(mesh.loop_triangles) > _MAX_TRIANGLES or mesh.has_custom_normals or not opaque(mesh, template):
        return None
    frame = _frame(template, guard)
    if frame is None:
        return None
    before = _Surface(mesh, frame)
    if not before.tree:
        return None
    bm = bmesh.new()
    welded = None
    transferred = False
    try:
        bm.from_mesh(mesh)
        # A previous decimation can leave open fans meeting at a vertex.
        # They may disappear with a hidden strip; only weld manifold interiors.
        if any(not (e.is_contiguous or e.is_boundary or e.is_wire) for e in bm.edges):
            return None
        origin = bm.faces.layers.int.new("__lodgen_parent_" + uuid.uuid4().hex)
        for face in bm.faces:
            face[origin] = face.index
        base = before
        pairs = _weld(bm, before.points, guard, len(before.faces) - requested)
        if pairs:
            welded = _candidate(bm, mesh, staging)
            parents = appearance._array(welded.attributes[origin.name].data, "value", 1, np.int32).ravel()
            welded.attributes.remove(welded.attributes[origin.name])
            if not _valid(mesh, welded, guard, bounds=True) or any(
                not (e.is_contiguous or e.is_boundary or e.is_wire) for e in bm.edges
            ):
                return None
            if surface:
                try:
                    transferred = surface.transfer(welded)
                except appearance.TransferError:
                    return None
            base = _Surface(welded, frame)
            if not base.tree or len(base.faces) != len(before.faces) - 2 * pairs:
                return None
            if np.any(far._bad_triangles(mesh, welded, parents, mesh.uv_layers.keys())):
                return None
            bm.clear()
            bm.from_mesh(welded)
        else:
            bm.faces.layers.int.remove(origin)
            parents = range(len(bm.faces))
        savings = len(base.faces) - requested
        patches = _patches(bm, base, guard) if savings > 0 else []
        for removed in _cuts(bm, guard, patches, base, savings):
            # One local repair before the conservative fallback. It must
            # independently pass the same checks, including all 26 views.
            for attempt in range(2):
                candidate = _cut_mesh(bm, welded or mesh, staging, removed)
                feedback = None
                # A shell can intentionally lose hidden thickness. Check
                # identities and pins, then exterior depth instead of PCA.
                if _valid(mesh, candidate, guard, bounds=False):
                    after = _Surface(candidate, frame)
                    if after.tree:
                        loss, feedback = _coverage(before, after)
                        if loss is not None:
                            return candidate, loss, transferred
                staging.discard_mesh(candidate)
                if attempt or not feedback:
                    break
                removed = _repair(bm, guard, patches, removed, parents, feedback)
                if not removed:
                    break
        if welded is not None:
            loss, _ = _coverage(before, base)
            if loss is not None:
                result, welded = welded, None
                return result, loss, transferred
        return None
    finally:
        bm.free()
        if welded is not None:
            staging.discard_mesh(welded)
