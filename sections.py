"""Reduce regular sweeps as a grid, before spending the rest of the budget on Collapse."""

from dataclasses import dataclass
from itertools import product
import math

import bmesh
import numpy as np

from . import appearance


MODES = (
    ("OFF", "Classic", "Use the regular reduction profile on all parts"),
    ("RINGS", "Regular Sections", "Reduce complete rings of round tubes and keep narrow panel details"),
    ("COARSE", "Simplify Details",
     "Remove narrow panel grooves; reduce tubes to four sides and simple spheres to boxes at low budgets"),
)


def _norm(x):
    return np.linalg.norm(x, axis=-1)


def _unit(x):
    return x / np.maximum(_norm(x)[..., None], 1e-20)


def _recover_grid(bm, verts, cuts):
    """Reunite triangles only on the private recognition mesh, never on a fallback part."""
    faces = {f for v in verts for f in v.link_faces}
    if not all(len(f.verts) == 3 for f in faces):
        return
    internal = {e for f in faces for e in f.edges if e not in cuts and e.is_contiguous}
    # Keep triangle fans at cap centers and sphere poles. Their neighbours
    # form a planar ring, even on an already coarse four-sided tube.
    fans = []
    for v in verts:
        if len(v.link_edges) < 4 or v.is_boundary:
            continue
        neighbors = np.asarray([e.other_vert(v).co for e in v.link_edges])
        lengths = _norm(neighbors - v.co)
        if np.ptp(lengths) > 0.001 * lengths.mean():
            continue
        singular = np.linalg.svd(neighbors - neighbors.mean(axis=0), compute_uv=False)
        if singular[-1] < 0.001 * singular[0]:
            fans.append(v)
    if len(fans) > 2:
        # A regular latitude can also contain a vertex with four equidistant
        # neighbours. The two poles have the highest matching valence.
        degree = max(len(v.link_edges) for v in fans)
        fans = [v for v in fans if len(v.link_edges) == degree]
    if len(fans) == 2:
        faces.difference_update(f for v in fans for f in v.link_faces)
    # A triangulated disk cap has one rim, no interior vertices and lies on
    # a circle. Do not treat the flat annular bands of a torus as caps.
    caps = []
    seen = set()
    for seed in sorted(faces, key=lambda f: f.index):
        if seed in seen:
            continue
        patch = [seed]
        seen.add(seed)
        for face in patch:
            for edge in face.edges:
                if edge in internal:
                    for peer in edge.link_faces:
                        if peer in faces and peer not in seen and peer.normal.dot(seed.normal) > 0.999999:
                            seen.add(peer)
                            patch.append(peer)
        if len(patch) < 3:
            continue
        points = {v for f in patch for v in f.verts}
        if len(points) != len(patch) + 2:
            continue
        x = np.asarray([v.co for v in points])
        x -= x.mean(axis=0)
        squared = np.sum(x*x, axis=1)
        center = np.linalg.lstsq(2*x, squared - squared.mean(), rcond=1e-4)[0]
        radius = _norm(x - center)
        if np.ptp(radius) < 0.02 * radius.mean():
            caps.append(set(patch))
    if caps and (len(caps) != 2 or len(caps[0]) != len(caps[1])):
        return
    remove = []
    for cap in caps:
        faces.difference_update(cap)
        remove.extend(e for e in {e for f in cap for e in f.edges} if e in internal and set(e.link_faces) <= cap)
    if not faces:
        return
    # Opposite corners of the correct pair have nearly coincident midpoints.
    # The longest edge heuristic fails on tapered walls and narrow bevels.
    choices = {}
    for edge in sorted(internal, key=lambda e: e.index):
        a, b = edge.link_faces
        if a not in faces or b not in faces or a.normal.dot(b.normal) < 0.95:
            continue
        p, q = (l.link_loop_prev.vert.co for l in edge.link_loops)
        u, v = (vert.co for vert in edge.verts)
        score = (p + q - u - v).length / max((u - v).length, 1e-20)
        for face in (a, b):
            if face not in choices or score < choices[face][0]:
                choices[face] = score, edge
    pairs = {edge for _, edge in choices.values()}
    if len(choices) == len(faces) == 2 * len(pairs):
        bmesh.ops.dissolve_edges(bm, edges=sorted(remove + list(pairs), key=lambda e: e.index), use_verts=False)


def _walk(start, sides):
    """Follow opposite quad edges in both directions. Reject branches and helical wraps."""
    seen = set()
    rows = []
    first = start
    while True:
        row = []
        loop = first
        while True:
            if loop.face not in sides or loop.face in seen:
                return None
            seen.add(loop.face)
            row.append(loop)
            loop = loop.link_loop_next.link_loop_radial_next.link_loop_next
            if loop == first:
                break
        if len(row) < 4 or (rows and len(row) != len(rows[0])):
            return None
        rows.append(row)
        across = [l.link_loop_next.link_loop_next.link_loop_radial_next for l in row]
        first = across[0]
        if first == start or first.face not in sides or first.face == row[0].face:
            if seen != sides or (first == start and across != rows[0]):
                return None
            return rows, first == start
        if any(l.link_loop_next.link_loop_radial_next.link_loop_next != r
               for l, r in zip(across, across[1:] + across[:1])):
            return None


def _grid(verts, faces):
    """Return oriented side cells, closed-path flag and optional pole vertices."""
    caps = [f for f in faces if len(f.verts) != 4]
    poles = []
    if not caps and not any(v.is_boundary for v in verts):
        # A four-sided tube still has two ends of valence three.
        caps = [f for f in faces if all(len(v.link_edges) == 3 for v in f.verts)]
    if len(caps) == 2 and len(caps[0].verts) == len(caps[1].verts) >= 4:
        cap = min(caps, key=lambda f: min(v.index for v in f.verts))
        start = min(cap.loops, key=lambda l: l.vert.index).link_loop_radial_next
    elif caps and all(len(f.verts) == 3 for f in caps):
        poles = [v for v in verts if all(len(f.verts) == 3 for f in v.link_faces)]
        if len(poles) != 2 or set(caps) != {f for v in poles for f in v.link_faces}:
            return None
        first = min(poles[0].link_faces, key=lambda f: sorted(v.index for v in f.verts))
        start = next((l.link_loop_radial_next for l in first.loops
                      if poles[0] not in l.edge.verts), None)
    elif not caps:
        start = next((l for v in verts if v.is_boundary for l in v.link_loops if l.edge.is_boundary), None)
        if start is None:
            if not all(len(v.link_edges) == 4 for v in verts):
                return None
            start = min(verts[0].link_loops, key=lambda l: l.link_loop_next.vert.index)
    else:
        return None
    sides = faces.difference(caps)
    if not start or not sides:
        return None
    grid = _walk(start, sides)
    if not grid:
        return None
    rows, cyclic = grid
    if cyclic and len(rows) < len(rows[0]):
        grid = _walk(start.link_loop_next, sides)
        if not grid:
            return None
        rows, cyclic = grid
    if cyclic and (caps or len(rows) < 6):
        return None
    if not cyclic:
        ends = ([l.edge for l in rows[0]], [l.link_loop_next.link_loop_next.edge for l in rows[-1]])
        if any(e.is_boundary == bool(caps) for end in ends for e in end):
            return None
    if (len(rows) + int(not cyclic)) * len(rows[0]) + len(poles) != len(verts):
        return None
    return rows, cyclic, bool(caps), poles


def _panels(x):
    """Find repeated narrow strips between broad faces in *every* ring."""
    widths = _norm(np.roll(x, -1, axis=1) - x)
    relative = widths / np.maximum(widths.max(axis=1, keepdims=True), 1e-20)
    broad = np.flatnonzero(relative.min(axis=0) > 0.45)
    if len(broad) < 4 or 2 * len(broad) > x.shape[1]:
        return None
    centers = []
    for i, j in zip(np.roll(broad, 1), broad):
        gap = int((j - i - 1) % x.shape[1])
        if not 1 <= gap <= 3:
            return None
        narrow = (i + 1 + np.arange(gap)) % x.shape[1]
        if np.any(widths[:, narrow].sum(axis=1) > 0.08 * np.minimum(widths[:, i], widths[:, j])):
            return None
        centers.append((j - gap // 2) % x.shape[1])
    return centers, broad


def _basis(n, steps):
    a = math.tau * np.asarray(steps) / n
    return np.column_stack((np.cos(a), np.sin(a)))


def _circular(x, cyclic):
    """A first harmonic describes a regular ring in any plane, including a bent sweep."""
    centers = x.mean(axis=1)
    offsets = x - centers[:, None]
    n = x.shape[1]
    basis = _basis(n, np.arange(n))
    axes = (2 / n) * (basis.T @ offsets)
    radius = _norm(axes).mean(axis=1)
    if np.any(radius < 1e-9) or np.any(_norm(offsets - basis @ axes) > 0.015 * radius[:, None]):
        return False
    if np.any(abs(_norm(offsets) - radius[:, None]) > 0.035 * radius[:, None]):
        return False
    if np.any(abs(np.sum(_unit(axes[:, 0]) * _unit(axes[:, 1]), axis=1)) > 0.05):
        return False
    normals = _unit(np.cross(axes[:, 0], axes[:, 1]))
    path = np.roll(centers, -1, axis=0) - centers
    stop = len(x) if cyclic else len(x) - 1
    directions = _unit(path[:stop])
    # Reject doubled-back hollow walls, crossed rails and twists between sections.
    for field in (normals, np.roll(normals, -1, axis=0)):
        if np.any(np.sum(field[:stop] * directions, axis=1) < 0.80):
            return False
    u = _unit(axes[:, 0])
    return np.all(np.sum(u * np.roll(u, -1, axis=0), axis=1)[:stop] > 0.65)


def _tracked_uv(mesh, channels):
    names = {c.name for c in channels if c.uv}
    names.update(layer.name for layer in mesh.uv_layers if layer.active or layer.active_render)
    return names


def _cuts(mesh, bm, channels):
    """Use actual chart discontinuities, including unmarked cuts in the render UV."""
    names = _tracked_uv(mesh, channels)
    fields = [appearance._array(mesh.attributes[name].data, "vector", 2) for name in names]
    fields.extend(appearance._array(mesh.attributes[c.name].data, c.field, c.width)
                  for c in channels if not c.uv)
    cuts = set()
    for face in bm.faces:
        for loop, i in zip(face.loops, mesh.polygons[face.index].loop_indices):
            loop.index = i
    candidates = []
    corners = []
    for edge in bm.edges:
        if edge.seam or not edge.smooth or not edge.is_contiguous:
            cuts.add(edge)
            continue
        a, b = edge.link_loops
        if a.face.material_index != b.face.material_index or a.face.smooth != b.face.smooth:
            cuts.add(edge)
        elif fields:
            candidates.append(edge)
            corners.append((a.index, a.link_loop_next.index, b.link_loop_next.index, b.index))
    if corners:
        indices = np.asarray(corners)
        for field in fields:
            delta = field[indices[:, :2]] - field[indices[:, 2:]]
            cuts.update(candidates[i] for i in np.flatnonzero(np.max(abs(delta), axis=(1, 2)) > 2e-5))
    return cuts


@dataclass
class _Sweep:
    verts: list
    rows: list
    cyclic: bool
    capped: bool
    poles: list
    panels: tuple | None
    points: np.ndarray
    cost: int
    start: int = 0
    column: int = 0
    sphere: bool = False

    def price(self, steps, sides):
        return 2 * steps * sides + (2 * sides - 4 if self.capped else 0) + 4 * int(self.sphere)

    def resolution(self, budget, coarse):
        n, m = len(self.rows), len(self.rows[0])
        if self.panels:
            return n, len(self.panels[0]) if coarse else m
        if self.sphere:
            # Keep the equator and opposite longitudes whenever possible.
            best, score = (min(n, 2), 4), float("inf")
            for sides in range(4, m + 1, 2):
                steps = min(n, budget // (2 * sides) - 1)
                steps -= steps % 2
                if steps < 2:
                    break
                penalty = abs(math.log((steps + 2) * m / ((n + 2) * sides)))
                error = 1 - self.price(steps, sides) / budget + penalty * 0.25
                if error < score:
                    best, score = (steps, sides), error
            return best
        if n == 1:
            count = budget // 2 if not self.capped else (budget + 4) // 4
            if count > 4:
                count -= count % 2
            return 1, min(m, max(4, count))
        # Keep a symmetric sampling of curved paths and prefer an even profile.
        sides = min(m, max(4 if coarse else 6, 2 * round(m * math.sqrt(budget / self.cost) / 2)))
        minimum = 8 if self.cyclic else 1
        while sides > 4 and self.price(minimum, sides) > budget:
            sides = max(4, sides - 2)
        steps = (budget - self.price(0, sides)) // (2 * sides)
        if steps > 2:
            steps -= steps % 2
        return min(n, max(minimum, steps)), sides

    def samples(self, steps):
        n = len(self.rows)
        # Latitude zero and the last latitude are implicit fan tips.
        margin = (n - steps) / (steps + 2) if self.sphere else 0
        return np.linspace(margin, n - margin, steps + 1)


@dataclass
class _Box:
    verts: list
    cost: int
    points: np.ndarray | None = None


def _box(verts, bounds, budget, error, mesh):
    """Keep terminal prisms. Only fit a box to a closed, untextured, round solid."""
    faces = {f for v in verts for f in v.link_faces}
    if len(verts) == 8 and len(faces) == 6 and all(len(f.verts) == 4 for f in faces):
        if all(v.is_manifold and not v.is_boundary and len(v.link_edges) == 3 for v in verts):
            return _Box(verts, 12)
    if budget > 20 or len(verts) < 10 or mesh.has_custom_normals or len(mesh.uv_layers) > 1:
        return None
    if mesh.uv_layers and len(verts) != len(mesh.vertices):
        # A fresh projection for one component could overlap another chart.
        return None
    if any(not v.is_manifold or v.is_boundary for v in verts) or any(
        not e.smooth or e.seam or not e.is_contiguous for v in verts for e in v.link_edges
    ):
        return None
    if len({(f.material_index, f.smooth) for f in faces}) != 1:
        return None
    if any(a.domain == "CORNER" and not a.name.startswith(".") and a.name not in mesh.uv_layers
           for a in mesh.attributes):
        return None
    cost = sum(len(f.verts) - 2 for f in faces)
    if cost != 2 * len(verts) - 4:
        return None
    center, axes, low, high = bounds
    x = np.asarray([v.co for v in verts]) - center
    squared = np.sum(x*x, axis=1)
    origin = np.linalg.lstsq(2*x, squared - squared.mean(), rcond=None)[0]
    radii = _norm(x - origin)
    radius = radii.mean()
    if radius <= 1e-8 or np.max(abs(radii - radius)) > 0.09 * radius:
        return None
    # Reject cylinders (even though every rim vertex can lie on one sphere),
    # concavities, flat disks, and clusters on one side of the fitted center.
    if any(len(f.verts) > 4 for f in faces) or np.min(high - low) < 1.38 * radius or any(
        (np.asarray(f.calc_center_median()) - center - origin) @ f.normal < 0.62 * radius for f in faces
    ):
        return None
    # A tessellated short cylinder can also pass a radial least-squares fit.
    if any(len(v.link_faces) >= 4 and all(f.normal.dot(v.link_faces[0].normal) > .99999
                                        for f in v.link_faces) for v in verts):
        return None
    frame = axes.copy()
    if np.linalg.det(frame) < 0:
        frame[:, 0] *= -1
    half = (high - low) * (0.5 - min(0.049, 0.99 * error))
    points = center + axes @ ((low + high) / 2) + (np.asarray(list(product((-1, 1), repeat=3))) * half) @ frame.T
    return _Box(verts, cost, points)


def _recognize(verts, positions, cuts, paint):
    faces = {f for v in verts for f in v.link_faces}
    grid = _grid(verts, faces)
    if not grid:
        return None
    rows, cyclic, capped, poles = grid
    rings = [[l.vert.index for l in row] for row in rows]
    if not cyclic:
        rings.append([l.link_loop_prev.vert.index for l in rows[-1]])
    x = positions[rings]
    cost = sum(len(f.verts) - 2 for f in faces)
    panels = _panels(x) if capped and not poles else None
    item = _Sweep(verts, rows, cyclic, capped, poles, panels, x, cost)
    if panels:
        # A disappearing bevel may carry its own tint, never a different material.
        if any(len({l.face.material_index for l in row}) != 1 for row in rows):
            return None
        return item
    if any(v.index in paint for v in verts) or not _circular(x, cyclic):
        return None
    if poles:
        # Planar fans can become n-gons. On a sphere retain the two poles,
        # including their separate UVs on each incident triangle.
        if any(f.normal.dot(v.link_faces[0].normal) < 0.99999 for v in poles for f in v.link_faces):
            tips = positions[[v.index for v in poles]]
            radius = _norm(tips[0] - tips[1]) / 2
            if radius == 0 or np.max(abs(_norm(x - tips.mean(axis=0)) - radius)) > 0.01 * radius:
                return None
            if any(len({f.material_index for f in v.link_faces}) > 1 or any(not e.smooth for e in v.link_edges)
                   for v in poles):
                return None
            if any(l.edge in cuts or r.link_loop_next.link_loop_next.edge in cuts
                   for l, r in zip(rows[0], rows[-1])):
                return None
            item.sphere = True
        elif any(e in cuts for v in poles for e in v.link_edges):
            return None
    cross = {i for i, row in enumerate(rows) if (cyclic or i) and any(l.edge in cuts for l in row)}
    rails = {j for row in rows for j, l in enumerate(row) if l.link_loop_prev.edge in cuts}
    if len(cross) > int(cyclic) or len(rails) > 1:
        return None
    item.start = next(iter(cross), 0)
    item.column = next(iter(rails), 0)
    return item


def _coordinates(item, steps, sides):
    """Sample the centerline and the ring frame separately, never cut a diagonal across a bend."""
    n, m = len(item.rows), len(item.rows[0])
    if item.panels:
        return item.points[:, item.panels[0]]
    x = np.roll(item.points, -item.start, axis=0)
    # Cubic interpolation keeps each new ring on the curve rather than on a chord.
    r = item.samples(steps)
    if item.cyclic:
        r = r[:-1]
    i = np.floor(r).astype(int)
    w = (r - i)[:, None, None]
    a, b, c, d = (x[(i + k) % n if item.cyclic else np.clip(i + k, 0, n)] for k in (-1, 0, 1, 2))
    q = b + 0.5 * w * (c - a + w * (2*a - 5*b + 4*c - d + w * (3*(b - c) + d - a)))
    if item.cyclic and steps < n:
        # Chords cut into a surface encircled by a hoop. Match the mean
        # radial support of its old polygon rather than just its vertices.
        centers = x.mean(axis=1)
        relative = centers - centers.mean(axis=0)
        harmonics = _basis(n, np.arange(n))
        circle = harmonics @ ((2/n) * (harmonics.T @ relative))
        if np.max(_norm(circle - relative)) < 0.001 * _norm(relative).mean():
            shift = (2/3) * (math.cos(math.pi/n) - math.cos(math.pi/steps))
            q += shift * (q.mean(axis=1, keepdims=True) - centers.mean(axis=0))
    if sides == m and not item.sphere:
        return np.roll(q, -item.column, axis=1)
    center = q.mean(axis=1, keepdims=True)
    axes = (2 / m) * (_basis(m, np.arange(m)).T @ (q - center))
    result = center + _basis(m, item.column + np.arange(sides) * m / sides) @ axes
    if item.sphere:
        tips = np.asarray([v.co for v in item.poles])
        center = tips.mean(axis=0)
        result = center + _unit(result - center) * _norm(tips[1] - center)
    return result


def _sample(item, r, c, end_r=False, end_c=False, cap=False):
    """Choose the cell on the inside of a corner, so both sides of a seam stay distinct."""
    n, m = len(item.rows), len(item.rows[0])
    i = math.ceil(r) - 1 if end_r else math.floor(r)
    j = math.ceil(c) - 1 if end_c else math.floor(c)
    u, v = r - i, c - j
    a = item.rows[(i + item.start) % n][(j + item.column) % m]
    b = a.link_loop_next
    if cap:
        edge = (b.link_loop_next if end_r else a).link_loop_radial_next
        left, right = (edge, edge.link_loop_next) if end_r else (edge.link_loop_next, edge)
        return [(left, 1 - v), (right, v)]
    return [(a, (1-u)*(1-v)), (b, (1-u)*v), (b.link_loop_next, u*v), (a.link_loop_prev, u*(1-v))]


class _Writer:
    def __init__(self, bm, tracked):
        self.bm = bm
        layers = bm.loops.layers
        self.uv = list(layers.uv.values())
        self.tracked = [layer for layer in self.uv if layer.name in tracked]
        self.fields = [layer for kind in (layers.float, layers.float_color, layers.color, layers.float_vector)
                       for layer in kind.values()]
        self.normal = layers.float_vector.get("custom_normal")
        self.vectors = set(layers.float_vector.keys())
        self.discrete = [layer for kind in (layers.int, layers.bool, layers.string) for layer in kind.values()]

    def corner(self, dest, samples):
        samples = [(l, w) for l, w in samples if w > 0]
        closest = max(samples, key=lambda s: s[1])[0]
        for layer in self.discrete:
            dest[layer] = closest[layer]
        for layer in self.uv:
            dest[layer].uv = sum((l[layer].uv * w for l, w in samples), dest[layer].uv * 0)
        for layer in self.fields:
            values = np.asarray([l[layer] for l, w in samples])
            value = np.asarray([w for l, w in samples]) @ values
            if self.normal and layer.name == self.normal.name:
                value = _unit(value)
            elif layer.name in self.vectors:
                # Object-space coordinates, possibly translated into an atlas frame.
                check = [l for l, w in samples] if len(samples) > 1 else closest.face.loops
                delta = np.asarray([np.asarray(l[layer]) - l.vert.co for l in check])
                if np.max(np.ptp(delta, axis=0)) < 3e-6:
                    value = delta.mean(axis=0) + np.asarray(dest.vert.co)
            dest[layer] = value

    def face(self, verts, samples, edges, source):
        face = self.bm.faces.new(verts, source)
        for loop, sample, edge in zip(face.loops, samples, edges):
            self.corner(loop, sample)
            loop.edge.copy_from(edge)
        self.cells.append((source, face))

    def valid_uv(self):
        """Check both possible quad diagonals. Respect mirrored charts, ignore empty ones."""
        for layer in self.tracked:
            for cells in (self.cells, self.fans):
                if not cells:
                    continue
                uv = np.array([[[loop[layer].uv for loop in face.loops] for face in pair] for pair in cells])
                if not np.isfinite(uv).all():
                    return False
                edges = np.roll(uv, -1, axis=2) - uv
                x, y = edges[..., 0], edges[..., 1]
                turns = x * np.roll(y, -1, axis=2) - y * np.roll(x, -1, axis=2)
                area = turns[:, 0].mean(axis=-1)
                if np.any((turns[:, 1] * area[:, None] <= 0) & (abs(area[:, None]) > 1e-14)):
                    return False
            for source, face in self.caps:
                # Cap sizes can differ, including a fan becoming one polygon.
                old = np.array([l[layer].uv for l in source.loops])
                uv = np.array([l[layer].uv for l in face.loops])
                x, y = old.T
                area = np.sum(x * np.roll(y, -1) - y * np.roll(x, -1))
                if not np.isfinite(uv).all():
                    return False
                if abs(area) > 1e-14:
                    u, v = (np.roll(uv, -1, axis=0) - uv).T
                    if np.any((u * np.roll(v, -1) - v * np.roll(u, -1)) * area <= 0):
                        return False
        return True

    def box(self, item):
        # A plain sphere's pole chart cannot cover flat cube caps. Give each
        # side its own padded cell, only when no material reads the old UV.
        original = np.asarray([v.co for v in item.verts])
        nearest = np.argmin(_norm(item.points[:, None] - original), axis=1)
        verts = [self.bm.verts.new(p, item.verts[k]) for p, k in zip(item.points, nearest)]
        sides = ((0, 1, 3, 2), (4, 6, 7, 5), (0, 4, 5, 1),
                 (2, 3, 7, 6), (0, 2, 6, 4), (1, 5, 7, 3))
        for i, ids in enumerate(sides):
            face = self.bm.faces.new([verts[j] for j in ids], item.verts[nearest[ids[0]]].link_faces[0])
            for loop, (u, v) in zip(face.loops, ((0, 0), (1, 0), (1, 1), (0, 1))):
                for layer in self.uv:
                    loop[layer].uv = ((i % 3 + .05 + .9*u)/3, (i // 3 + .05 + .9*v)/3)
                    loop.edge.seam = True
        bmesh.ops.delete(self.bm, geom=item.verts, context="VERTS")

    def fan(self, item, ring, row, cols, end):
        old = item.poles[int(end)]
        tip = self.bm.verts.new(old.co, old)
        for j, (a, b) in enumerate(zip(cols, cols[1:])):
            sample = _sample(item, len(item.rows) if end else 0, (a + b) / 2, end, cap=True)
            face = sample[0][0].face
            pole = next(l for l in face.loops if l.vert == old)
            pair = [ring[j], ring[(j + 1) % len(ring)]]
            corners = [_sample(item, row, a, end), _sample(item, row, b, end, True)]
            if not end:
                pair.reverse()
                corners.reverse()
            new = self.bm.faces.new(pair + [tip], face)
            for dest, values in zip(new.loops, corners + [[(pole, 1)]]):
                self.corner(dest, values)
            new.loops[1].edge.copy_from(pole.link_loop_prev.edge)
            new.loops[2].edge.copy_from(pole.edge)
            self.fans.append((face, new))
        return tip

    def sweep(self, item, points):
        self.cells = []
        self.fans = []
        self.caps = []
        size, sides = points.shape[:2]
        n, m = len(item.rows), len(item.rows[0])
        steps = size - int(not item.cyclic)
        rows = item.samples(steps)
        cols = np.arange(sides + 1) * m / sides
        grid = []
        for i, ring in enumerate(points):
            line = []
            for j, point in enumerate(ring):
                col = item.panels[0][j] if item.panels else cols[j]
                sample = _sample(item, rows[i], col, i == steps)
                line.append(self.bm.verts.new(point, max(sample, key=lambda s: s[1])[0].vert))
            grid.append(line)
        for i in range(steps):
            r, s = rows[i:i+2]
            for j in range(sides):
                a, b = cols[j:j+2]
                if item.panels:
                    a = item.panels[1][j]
                    b = a + 1
                samples = [_sample(item, r, a), _sample(item, r, b, end_c=True),
                           _sample(item, s, b, True, True), _sample(item, s, a, True)]
                edges = [samples[k][k][0].edge for k in range(4)]
                if item.panels:
                    # The old joint becomes a single boundary shared by two full panels.
                    left = item.rows[i][item.panels[0][j]]
                    right = item.rows[i][item.panels[0][(j + 1) % sides]]
                    edges[3], edges[1] = left.link_loop_prev.edge, right.link_loop_prev.edge
                verts = [grid[x % size][y % sides] for x, y in ((i, j), (i, j+1), (i+1, j+1), (i+1, j))]
                source = _sample(item, (r+s)/2, (a+b)/2)[0][0].face
                self.face(verts, samples, edges, source)
        tips = []
        if item.capped:
            for end in (False, True):
                i = -1 if end else 0
                if item.sphere:
                    tips.append(self.fan(item, grid[i], rows[i], cols, end))
                    continue
                order = list(range(sides)) if end else list(reversed(range(sides)))
                samples = [_sample(item, rows[i], item.panels[0][j] if item.panels else cols[j],
                                   end, cap=True) for j in order]
                verts = [grid[i][j] for j in order]
                face = self.bm.faces.new(verts, samples[0][0][0].face)
                for loop, sample in zip(face.loops, samples):
                    self.corner(loop, sample)
                self.caps.append((samples[0][0][0].face, face))
        valid = self.valid_uv()
        if item.panels or self.normal:
            for source, face in self.cells + self.caps + self.fans:
                face.normal_update()
                if item.panels and face.normal.dot(source.normal) < 0.95:
                    valid = False
                    break
                if self.normal and any(face.normal.dot(l[self.normal]) < -1e-5 for l in face.loops):
                    valid = False
                    break
        remove = item.verts if valid else [v for ring in grid for v in ring] + tips
        bmesh.ops.delete(self.bm, geom=remove, context="VERTS")
        return valid


def _mesh(bm, mesh, staging):
    result = mesh.copy()
    result.use_fake_user = False
    staging.meshes.append(result)
    bm.to_mesh(result)
    result.update()
    return result


def _fits(points, bounds, error):
    center, axes, low, high = bounds
    proj = (points.reshape(-1, 3) - center) @ axes
    tolerance = np.maximum(1e-6, error * (high - low))
    return np.all(abs(proj.min(axis=0) - low) <= tolerance) and np.all(abs(proj.max(axis=0) - high) <= tolerance)


def _fit(item, steps, sides, bounds, error):
    points = _coordinates(item, steps, sides)
    tips = np.asarray([v.co for v in item.poles]) if item.sphere else None

    def fits(rings):
        sample = np.vstack((rings.reshape(-1, 3), tips)) if item.sphere else rings
        return _fits(sample, bounds, error)

    if fits(points):
        return points
    if item.panels:
        return None
    # A square can lose a thin part's entire minor-axis support, depending on phase.
    # Keep one common phase and radius adjustment along the full length.
    center = points.mean(axis=1, keepdims=True)
    frame = (2 / sides) * (_basis(sides, np.arange(sides)).T @ (points - center))
    for angle in (0, 0.125, -0.125, 0.25, -0.25, 0.375, -0.375, 0.5):
        offset = _basis(sides, np.arange(sides) + angle) @ frame
        for scale in (1,) if item.sphere else (1, 0.96, 1.04, 0.92, 1.08):
            trial = center + offset * scale
            if fits(trial):
                return trial
            if steps == 1 and len(item.rows[0]) % 2 and not item.sphere:
                # Odd polygons have asymmetric extrema. Allow only the minimum
                # translation needed for a centered square to meet both limits.
                origin, axes, low, high = bounds
                local = (trial.reshape(-1, 3) - origin) @ axes
                tol = error * (high - low)
                delta = np.clip(np.zeros(3), low - local.min(axis=0) - tol, high - local.max(axis=0) + tol)
                if _norm(delta) <= min(0.03, error) * _norm(offset).min():
                    shifted = trial + axes @ delta
                    if fits(shifted):
                        return shifted
    return None


def _outward(points, cyclic):
    """Even a correct input can fold across a very short inside bend after resampling."""
    centers = points.mean(axis=1, keepdims=True)
    radial = points - centers
    across = np.roll(points, -1, axis=1) - points
    along = np.roll(points, -1, axis=0) - points
    stop = len(points) if cyclic else len(points) - 1
    for dc, dr in product((0, 1), repeat=2):
        a = np.roll(across, -dr, axis=0)
        b = np.roll(along, -dc, axis=1)
        expected = np.roll(radial, (-dr, -dc), axis=(0, 1))
        cosine = np.sum(_unit(np.cross(a, b)) * _unit(expected), axis=2)
        if not (cosine[:stop] > 0.05).all():
            return False
    return True


def _allocate(plans, total, requested, coarse):
    """Reserve intact panels first, then return rounding slack to the broadest arcs."""
    for item in plans.values():
        if isinstance(item, _Box):
            total -= item.cost
            requested -= 12 if item.points is not None else item.cost
    plans = {label: item for label, item in plans.items() if not isinstance(item, _Box)}
    reserved = sum(item.price(*item.resolution(item.cost, coarse)) for item in plans.values() if item.panels)
    free = total - sum(item.cost for item in plans.values() if item.panels)
    ratio = max(0, min(1, (requested - reserved) / max(1, free)))
    sizes = {k: item.resolution(round(item.cost * ratio), coarse) for k, item in plans.items()}
    slack = requested - sum(plans[k].price(*size) for k, size in sizes.items())
    slack -= round((total - sum(item.cost for item in plans.values())) * ratio)
    priorities = []
    for label, item in plans.items():
        steps, sides = sizes[label]
        if item.panels or steps + 2 > len(item.rows):
            continue
        centers = item.points.mean(axis=1)
        length = _norm(np.diff(centers, axis=0)).sum()
        priorities.append((length / steps, label))
    for _, label in sorted(priorities, reverse=True):
        steps, sides = sizes[label]
        if slack >= 4 * sides:
            sizes[label] = steps + 2, sides
            slack -= 4 * sides
    return sizes


def partition(mesh, template, guard, locked, channels, staging, requested):
    """Separate whole recognized components. No native triangulation of their quads."""
    coarse = guard.settings.sections == "COARSE"
    bm = bmesh.new()
    try:
        bm.from_mesh(mesh)
        bm.verts.ensure_lookup_table()
        cuts = _cuts(mesh, bm, channels)
        fixed = {i - 1 for i in guard.anchors}
        paint = set(locked)
        plans = {}
        total = len(mesh.loop_triangles)
        for label, indices in enumerate(guard.parts, 1):
            if len(indices) < 8 or fixed.intersection(indices):
                continue
            verts = [bm.verts[i] for i in indices]
            if any(not v.is_manifold or any(not (e.is_contiguous or e.is_boundary) for e in v.link_edges)
                   for v in verts):
                continue
            _recover_grid(bm, verts, cuts)
            item = _recognize(verts, guard.positions, cuts, paint)
            if not item or item.sphere:
                nominal = (2 * len(verts) - 4) * requested / total
                plain = not template.material_slots and not mesh.materials and not template.vertex_groups
                box = _box(verts, guard.bounds[label], nominal if plain else math.inf,
                           guard.settings.bounds_error, mesh)
                if box and (coarse or box.cost <= 24):
                    if not coarse:
                        # Do not let Collapse turn a low-poly sphere into a
                        # tetrahedron before reaching Simplify Details.
                        box.points = None
                    plans[label] = box
                    continue
            if item:
                plans[label] = item
        if not plans:
            return None
        cost = sum(item.cost for item in plans.values())
        sizes = _allocate(plans, total, requested, coarse)
        rest = [v for v in bm.verts if not v.link_faces]
        rest.extend(bm.verts[i] for label, part in enumerate(guard.parts, 1) if label not in plans for i in part)
        remainder = None
        if cost < total:
            other = bmesh.new()
            try:
                other.from_mesh(mesh)
                other.verts.ensure_lookup_table()
                remove = [other.verts[i] for label in plans for i in guard.parts[label-1]]
                bmesh.ops.delete(other, geom=remove, context="VERTS")
                remainder = _mesh(other, mesh, staging)
            finally:
                other.free()
            bmesh.ops.delete(bm, geom=rest, context="VERTS")
        writer = _Writer(bm, _tracked_uv(mesh, channels))
        rings = grooves = boxes = 0
        for label, item in plans.items():
            if isinstance(item, _Box):
                if item.points is not None:
                    writer.box(item)
                    boxes += 1
                continue
            steps, sides = sizes[label]
            if item.price(steps, sides) >= item.cost:
                continue
            points = _fit(item, steps, sides, guard.bounds[label], guard.settings.bounds_error)
            if points is None:
                continue
            if not item.panels and not _outward(points, item.cyclic):
                continue
            if not writer.sweep(item, points):
                continue
            if item.panels:
                grooves += sides
            else:
                rings += 1
        result = _mesh(bm, mesh, staging)
        result.calc_loop_triangles()
        return result, remainder, cost, rings, grooves, boxes
    finally:
        bm.free()


def combine(structured, rest, staging):
    bm = bmesh.new()
    try:
        bm.from_mesh(structured)
        bm.from_mesh(rest)
        return _mesh(bm, structured, staging)
    finally:
        bm.free()
