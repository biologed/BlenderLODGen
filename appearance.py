"""Local, seam-aware transfer of mesh-backed shader fields on private LOD meshes."""
import uuid
from collections import defaultdict
from dataclasses import dataclass
from itertools import chain

import numpy as np
from mathutils import Vector
from mathutils.geometry import closest_point_on_tri


class TransferError(ValueError):
    pass


def _array(collection, field, width, dtype=np.float64):
    values = np.empty(len(collection) * width, dtype=dtype)
    collection.foreach_get(field, values)
    return values.reshape((-1, width))


@dataclass(frozen=True)
class Channel:
    name: str
    field: str
    width: int
    uv: bool
    color: bool


def _channel(mesh, name, *, uv=False):
    attribute = mesh.attributes.get(name)
    if attribute is None or attribute.domain != "CORNER" or not attribute.data:
        return None
    if uv and attribute.data_type != "FLOAT2":
        return None
    props = attribute.data[0].bl_rna.properties
    field = next((name for name in ("vector", "color", "value") if name in props), None)
    if field is None or props[field].type != "FLOAT":
        return None
    return Channel(name, field, props[field].array_length or 1, uv,
                   attribute.data_type in {"FLOAT_COLOR", "BYTE_COLOR"})


def channels_for(mesh, template, *, unsupported=None):
    """Read live shader branches, not material names or disconnected old nodes."""
    names = {}
    seen = set()

    def request(name, uv=False):
        uv = uv or name in mesh.uv_layers
        channel = _channel(mesh, name, uv=uv)
        if channel is not None:
            names[name] = channel
        elif unsupported is not None and name in mesh.attributes:
            attribute = mesh.attributes[name]
            unsupported.add(f"{name} ({attribute.domain}/{attribute.data_type})")

    def default_uv():
        return next((layer.name for layer in mesh.uv_layers if layer.active_render),
                    mesh.uv_layers.active.name if mesh.uv_layers.active else "")

    def visit(node, output=""):
        key = node.as_pointer(), output
        if key in seen:
            return
        seen.add(key)
        if node.type == "UVMAP":
            request(node.uv_map or default_uv(), True)
        elif node.type == "TEX_COORD":
            if output == "UV":
                request(default_uv(), True)
            elif output == "Generated" and unsupported is not None:
                unsupported.add("Generated coordinates (mesh bounds)")
        elif node.type == "OBJECT_INFO" and output == "Random" and unsupported is not None:
            unsupported.add("Object Info.Random (per-object state)")
        elif node.type == "VERTEX_COLOR":
            request(node.layer_name or mesh.color_attributes.active_color_name)
        elif node.type == "ATTRIBUTE":
            request(node.attribute_name)
        elif node.type == "TEX_IMAGE" and not node.inputs["Vector"].is_linked:
            request(default_uv(), True)
        elif node.type == "GROUP" and node.node_tree:
            for output in node.node_tree.nodes:
                if output.type == "GROUP_OUTPUT" and output.is_active_output:
                    visit(output)
        for socket in node.inputs:
            for link in socket.links:
                visit(link.from_node, link.from_socket.identifier)

    used = {face.material_index for face in mesh.polygons}
    for index in used:
        if index >= len(template.material_slots):
            continue
        material = template.material_slots[index].material
        if material is not None and material.node_tree:
            for node in material.node_tree.nodes:
                if node.type == "OUTPUT_MATERIAL" and node.is_active_output:
                    visit(node)
    if not any(channel.uv for channel in names.values()) and mesh.uv_layers.active:
        request(mesh.uv_layers.active.name, True)
    return tuple(names[name] for name in sorted(names))


def tile_periods(template):
    """Recognize only direct UV map → repeating image links, never assume an atlas tiles."""
    periods = {}
    for index, slot in enumerate(template.material_slots):
        tree = slot.material.node_tree if slot.material else None
        if not tree:
            continue
        # A second reader of the default UV map can see a different texture
        # phase. Be conservative with implicit maps and nested shader graphs.
        if any(
            node.type == "GROUP"
            or (node.type == "TEX_COORD" and node.outputs["UV"].is_linked)
            or (node.type == "UVMAP" and not node.uv_map and node.outputs["UV"].is_linked)
            or (node.type == "TEX_IMAGE" and not node.inputs["Vector"].is_linked)
            for node in tree.nodes
        ):
            continue
        uses = defaultdict(set)
        for node in tree.nodes:
            if node.type == "ATTRIBUTE":
                uses[node.attribute_name].add(None)
            if node.type != "UVMAP" or not node.uv_map:
                continue
            for link in node.outputs["UV"].links:
                image = link.to_node
                direct = (
                    image.type == "TEX_IMAGE" and link.to_socket == image.inputs["Vector"]
                    and image.projection == "FLAT" and image.image and image.image.source != "TILED"
                )
                uses[node.uv_map].add(image.extension if direct else None)
        for name, modes in uses.items():
            if modes <= {"REPEAT", "MIRROR"}:
                periods[index, name] = 2 if "MIRROR" in modes else 1
    return periods


class Reference:
    """A fixed input appearance reference; never modifies input data or materials."""

    def __init__(self, mesh, template):
        unsupported = set()
        self.channels = channels_for(mesh, template, unsupported=unsupported)
        self.unhandled = tuple(sorted(unsupported))
        self.tag = "__lodgen_surface_" + uuid.uuid4().hex
        self.data = {}
        self.locked_positions = set()
        if not self.channels:
            return
        self.positions = _array(mesh.vertices, "co", 3)
        self.data = {
            channel.name: _array(mesh.attributes[channel.name].data, channel.field, channel.width)
            for channel in self.channels
        }
        if not all(np.isfinite(values).all() for values in self.data.values()):
            raise TransferError("A mesh-backed shader channel contains non-finite values")
        mesh.calc_loop_triangles()
        self.triangles = _array(mesh.loop_triangles, "vertices", 3, np.int32)
        self.loops = _array(mesh.loop_triangles, "loops", 3, np.int32)
        self.faces = _array(mesh.loop_triangles, "polygon_index", 1, np.int32).ravel()
        self.points = self.positions[self.triangles]
        self.inverse = np.linalg.pinv(np.stack(
            (self.points[:, 1] - self.points[:, 0], self.points[:, 2] - self.points[:, 0]), axis=-1,
        ))
        self.materials = _array(mesh.polygons, "material_index", 1, np.int32).ravel()
        self.corners = [
            {tuple(mesh.vertices[mesh.loops[loop].vertex_index].co): loop for loop in face.loop_indices}
            for face in mesh.polygons
        ]
        edges = defaultdict(list)
        for face in mesh.polygons:
            loops = list(face.loop_indices)
            for offset, loop in enumerate(loops):
                following = loops[(offset + 1) % len(loops)]
                a, b = mesh.loops[loop].vertex_index, mesh.loops[following].vertex_index
                edges[tuple(sorted((a, b)))].append(
                    (face.index, loop, following) if a < b else (face.index, following, loop)
                )
        self._build_fans(edges, len(mesh.loops))
        locked = self._color_boundaries(edges)
        self.locked_positions = {tuple(mesh.vertices[index].co) for index in locked}

    def _build_fans(self, edges, count):
        """Join corners locally at each vertex, not whole UV islands.

        A sleeve can unwrap to one connected chart. Its two sides at the cut
        still need separate projections, even when the seam isn't marked.
        """
        parent = list(range(count))

        def find(index):
            while parent[index] != index:
                parent[index] = parent[parent[index]]
                index = parent[index]
            return index

        uv_channels = [channel for channel in self.channels if channel.uv]
        for records in edges.values():
            if len(records) != 2:
                continue
            a, b = records
            if self.materials[a[0]] != self.materials[b[0]]:
                continue
            if any(
                np.max(np.abs(self.data[channel.name][[a[1], a[2]]] -
                              self.data[channel.name][[b[1], b[2]]])) > 2e-5
                for channel in uv_channels
            ):
                continue
            # Edge records are ordered by vertex, regardless of winding.
            parent[find(a[1])] = find(b[1])
            parent[find(a[2])] = find(b[2])

        points = list(map(Vector, self.positions))
        self._triangle_vectors = [tuple(points[i] for i in tri) for tri in self.triangles.tolist()]
        self._face_triangles = [[] for _ in self.corners]
        self._fans = []
        # Share the incident lists rather than building a quadratic set of
        # triangle pairs around high-valence vertices.
        incident = defaultdict(list)
        for index, loops in enumerate(self.loops.tolist()):
            self._face_triangles[self.faces[index]].append(index)
            fans = tuple(incident[find(loop)] for loop in loops)
            self._fans.append(fans)
            for fan in fans:
                fan.append(index)

    def _color_boundaries(self, edges):
        colors = [channel for channel in self.channels if channel.color]
        if not colors:
            return set()
        normals = np.cross(self.points[:, 1] - self.points[:, 0], self.points[:, 2] - self.points[:, 0])
        normals /= np.maximum(np.linalg.norm(normals, axis=1)[:, None], 1e-30)
        locked = set()
        for edge, records in edges.items():
            if len(records) != 2:
                locked.update(edge)
                continue
            a, b = records
            if self.materials[a[0]] != self.materials[b[0]]:
                locked.update(edge)
                continue
            ai, bi = self._face_triangles[a[0]][0], self._face_triangles[b[0]][0]
            # Do not freeze every ridge of a beam merely because its sides have
            # different lighting colors. Guard color changes within a flat side.
            if float(normals[ai] @ normals[bi]) < 1 - 1e-7:
                continue
            for channel in colors:
                data = self.data[channel.name]
                if np.max(np.abs(data[[a[1], a[2]]] - data[[b[1], b[2]]])) > 5e-4:
                    locked.update(edge)
                    break
                coordinates = (self.points[bi] - self.points[ai, 0]) @ self.inverse[ai].T
                gradient = np.stack((data[self.loops[ai, 1]] - data[self.loops[ai, 0]],
                                     data[self.loops[ai, 2]] - data[self.loops[ai, 0]]))
                predicted = data[self.loops[ai, 0]] + coordinates @ gradient
                if np.max(np.abs(predicted - data[self.loops[bi]])) > 5e-4:
                    locked.update(edge)
                    break
        return locked

    def locked_vertices(self, mesh):
        return [
            vertex.index for vertex in mesh.vertices if tuple(vertex.co) in self.locked_positions
        ]

    def stamp(self, mesh):
        if not self.channels or self.tag in mesh.attributes:
            return
        attribute = mesh.attributes.new(name=self.tag, type="INT", domain="FACE")
        self.tag = attribute.name
        attribute.data.foreach_set("value", list(range(len(mesh.polygons))))

    def _local_triangle(self, face, point):
        # A global nearest point can be on a different turn of a folded
        # surface, even inside one UV chart. Walk downhill from the carried
        # face through continuous fans. Do not cross a gap to a closer layer.
        candidates = self._face_triangles[face]
        seen = set()
        best = None
        distance = float("inf")
        while True:
            previous = best
            for index in candidates:
                if index in seen:
                    continue
                seen.add(index)
                nearest = closest_point_on_tri(point, *self._triangle_vectors[index])
                squared = (nearest - point).length_squared
                # Settle ties on a shared edge identically from either side.
                if squared < distance or (squared == distance and best is not None and index < best):
                    best, distance = index, squared
            if best is None:
                raise TransferError("An input face has no usable surface")
            if best == previous:
                return best
            candidates = chain.from_iterable(self._fans[best])

    def transfer(self, mesh, *, uv_only=False):
        channels = [channel for channel in self.channels if not uv_only or channel.uv]
        if not channels:
            return False
        attribute = mesh.attributes.get(self.tag)
        if attribute is None or attribute.domain != "FACE":
            raise TransferError("Appearance face provenance was lost")
        original_faces = _array(attribute.data, "value", 1, np.int32).ravel()
        if (len(original_faces) != len(mesh.polygons) or np.any(original_faces < 0)
                or np.any(original_faces >= len(self.corners))):
            raise TransferError("Appearance face provenance became invalid")
        positions = _array(mesh.vertices, "co", 3)
        source_triangles = np.zeros(len(mesh.loops), dtype=np.int32)
        exact = np.full(len(mesh.loops), -1, dtype=np.int32)
        # Discontinuous paint can require a sample just inside a face. For
        # UV-only fields use the same query on both sides of a smooth edge.
        sample_inside = any(not channel.uv for channel in channels)
        for face in mesh.polygons:
            original_face = int(original_faces[face.index])
            if sample_inside:
                center = positions[list(face.vertices)].mean(axis=0)
            for loop in face.loop_indices:
                point = positions[mesh.loops[loop].vertex_index]
                exact[loop] = self.corners[original_face].get(tuple(point), -1)
                if exact[loop] >= 0:
                    continue
                query = point + (center - point) * 1e-4 if sample_inside else point
                source_triangles[loop] = self._local_triangle(original_face, Vector(query))
        vertices = _array(mesh.loops, "vertex_index", 1, np.int32).ravel()
        relative = positions[vertices] - self.points[source_triangles, 0]
        coordinates = np.einsum("nij,nj->ni", self.inverse[source_triangles], relative)
        weights = np.column_stack((1 - coordinates.sum(axis=1), coordinates))
        replacements = []
        for channel in channels:
            target = _channel(mesh, channel.name, uv=channel.uv)
            if target != channel:
                raise TransferError(f"Appearance channel {channel.name!r} changed layout")
            data = self.data[channel.name]
            values = np.einsum("ni,nij->nj", weights, data[self.loops[source_triangles]])
            mask = exact >= 0
            values[mask] = data[exact[mask]]
            values = values.astype(np.float32)
            if not np.isfinite(values).all():
                raise TransferError("Appearance transfer produced non-finite values")
            replacements.append((channel, values))
        # All checks first: a partial transfer must never become an accepted mesh.
        for channel, values in replacements:
            mesh.attributes[channel.name].data.foreach_set(channel.field, values.ravel())
        return True

    def strip(self, mesh):
        attribute = mesh.attributes.get(self.tag)
        if attribute is not None:
            mesh.attributes.remove(attribute)
