"""Explicit reduction recipes and measured guards, operating on private copies."""

from dataclasses import asdict, dataclass, replace
import json
import math
import uuid

import numpy as np
from . import appearance, far, sections, shell


PROFILES = (
    ("GENERAL", "General", "Collapse with the requested triangle ratio"),
    ("HARD_SURFACE", "Hard Surface", "Planar pre-pass, then Collapse; guard parts and measured bounds"),
    ("THIN", "Thin Parts", "Collapse without planar dissolving; guard parts and measured bounds"),
)
PLANAR_DELIMITERS = {"NORMAL", "MATERIAL", "SEAM", "SHARP", "UV"}
MAX_ATTEMPTS = 4


class ReductionError(ValueError):
    pass


@dataclass(frozen=True)
class Settings:
    profile: str = "GENERAL"
    protected_group: str = ""
    planar_angle: float = math.radians(1)
    bounds_error: float = 0.05
    surface_transfer: bool = True
    far_error: float = 0.0
    outer_shell: bool = False
    sections: str = "OFF"

    def encoded(self):
        values = {"profile": self.profile, "protected_group": self.protected_group,
                  "surface_transfer": self.surface_transfer}
        if self.far_error:
            values["far_error"] = float(np.float32(self.far_error))
        if self.outer_shell:
            values["outer_shell"] = True
        if self.sections != "OFF":
            values["sections"] = self.sections
        if self.profile != "GENERAL" or self.far_error or self.outer_shell or self.sections != "OFF":
            values["bounds_error"] = float(np.float32(self.bounds_error))
        if self.profile == "HARD_SURFACE":
            values["planar_angle"] = float(np.float32(self.planar_angle))
        return json.dumps(values, sort_keys=True, allow_nan=False)


@dataclass(frozen=True)
class Report:
    profile: str
    input_triangles: int
    requested_triangles: int
    actual_triangles: int
    protected_vertices: int
    guarded_components: int
    attempts: int
    planar_applied: bool
    limited: bool
    reason: str
    appearance_channels: tuple = ()
    appearance_vertices: int = 0
    appearance_transferred: bool = False
    appearance_unhandled: tuple = ()
    straightened_parts: int = 0
    bend_triangles_saved: int = 0
    shell_triangles_saved: int = 0
    shell_coverage_loss: float | None = None
    shell_skipped: bool = False
    section_parts: int = 0
    panel_joints: int = 0
    section_triangles_saved: int = 0
    sphere_boxes: int = 0
    sections_applied: bool = False

    def encoded(self):
        return json.dumps(asdict(self), sort_keys=True)


def validate(settings, obj):
    if not isinstance(settings, Settings) or settings.profile not in {item[0] for item in PROFILES}:
        raise ReductionError("Choose a known simplification profile")
    if not math.isfinite(settings.planar_angle) or not 0 <= settings.planar_angle <= math.radians(15) + 1e-7:
        raise ReductionError("Planar angle must be between 0 and 15 degrees")
    if not math.isfinite(settings.bounds_error) or not 0 <= settings.bounds_error <= 0.25:
        raise ReductionError("Component bounds error must be between 0% and 25%")
    if (
        isinstance(settings.far_error, bool) or not isinstance(settings.far_error, (float, int))
        or not math.isfinite(settings.far_error) or not 0 <= settings.far_error <= 0.05 + 1e-8
    ):
        raise ReductionError("Far bend error must be between 0% and 5%")
    if not isinstance(settings.protected_group, str):
        raise ReductionError("Protection group must be a vertex-group name")
    if not isinstance(settings.surface_transfer, bool):
        raise ReductionError("Surface transfer must be enabled or disabled")
    if not isinstance(settings.outer_shell, bool):
        raise ReductionError("Outer Shell must be enabled or disabled")
    if settings.sections not in tuple(item[0] for item in sections.MODES):
        raise ReductionError("Choose a known section reduction mode")
    if settings.protected_group:
        group = obj.vertex_groups.get(settings.protected_group)
        if group is None:
            raise ReductionError(f"{obj.name}: protection group {settings.protected_group!r} does not exist")
        weights = [
            item.weight for vertex in obj.data.vertices
            for item in vertex.groups if item.group == group.index
        ]
        if any(weight not in (0.0, 1.0) for weight in weights):
            raise ReductionError("Protection groups must use binary weights: 0 = free, 1 = fixed")
        if not any(weight == 1.0 for weight in weights):
            raise ReductionError("The protection group contains no fully weighted vertices")
    return Settings(
        settings.profile, settings.protected_group,
        float(np.float32(min(settings.planar_angle, math.radians(15)))),
        float(np.float32(settings.bounds_error)),
        settings.surface_transfer, float(np.float32(settings.far_error)), settings.outer_shell, settings.sections,
    )


def _triangles(mesh):
    mesh.calc_loop_triangles()
    return len(mesh.loop_triangles)


def _disjoint_sets(size):
    parent = list(range(size))

    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    return parent, find


def _parts(mesh):
    """Face-connected vertex components; loose authoring edges do not join parts."""
    parent, find = _disjoint_sets(len(mesh.vertices))
    used = set()
    for polygon in mesh.polygons:
        vertices = list(polygon.vertices)
        used.update(vertices)
        first = find(vertices[0])
        for index in vertices[1:]:
            parent[find(index)] = first
    components = {}
    for index in sorted(used):
        components.setdefault(find(index), []).append(index)
    return list(components.values()), used


def _edge_sides(mesh):
    """Return each two-sided edge and its two face indices, independent of winding."""
    edges = appearance._array(mesh.loops, "edge_index", 1, np.int32).ravel()
    sizes = appearance._array(mesh.polygons, "loop_total", 1, np.int32).ravel()
    faces = np.repeat(np.arange(len(sizes), dtype=np.int32), sizes)
    counts = np.bincount(edges, minlength=len(mesh.edges))
    pairs = np.flatnonzero(counts == 2)
    starts = np.cumsum(counts)[pairs] - 2
    by_edge = faces[np.argsort(edges, kind="stable")]
    return pairs, by_edge[starts], by_edge[starts + 1]


def _sharp_regions(mesh):
    """Track only explicit Sharp cuts, not flat faces, UV seams or a guessed angle."""
    if "sharp_edge" not in mesh.attributes:
        return None, []
    sharp = appearance._array(mesh.edges, "use_edge_sharp", 1, np.bool_).ravel()
    if not sharp.any():
        return None, []
    edges, a, b = _edge_sides(mesh)
    cuts = sharp[edges]
    if not cuts.any():
        return None, []
    # Blender's calc_smooth_groups also splits every flat-shaded polygon.
    # Flood through unmarked edges so those splits never turn into Sharp marks.
    parent, find = _disjoint_sets(len(mesh.polygons))
    for left, right in zip(a[~cuts].tolist(), b[~cuts].tolist()):
        parent[find(left)] = find(right)
    regions = np.fromiter((find(i) + 1 for i in range(len(parent))), dtype=np.int32)
    # An open crease can be reached from both sides within the same region.
    # Pin only those edges; closed rims can simplify along their full length.
    interior = edges[cuts & (regions[a] == regions[b])]
    pins = []
    if interior.size:
        vertices = appearance._array(mesh.edges, "vertices", 2, np.int32)
        pins = np.unique(vertices[interior]).tolist()
    return regions, pins


def _restore_sharp_edges(mesh, tag):
    regions = appearance._array(mesh.attributes[tag].data, "value", 1, np.int32).ravel()
    edges, a, b = _edge_sides(mesh)
    borders = edges[regions[a] != regions[b]]
    sharp = appearance._array(mesh.edges, "use_edge_sharp", 1, np.bool_).ravel()
    if not sharp[borders].all():
        sharp[borders] = True
        mesh.edges.foreach_set("use_edge_sharp", sharp)
        mesh.update()


def _positions(mesh):
    values = np.empty(len(mesh.vertices) * 3, dtype=np.float32)
    mesh.vertices.foreach_get("co", values)
    return values.reshape((-1, 3)).astype(np.float64)


class _Guard:
    def __init__(self, mesh, template, settings, *, locked_vertices=()):
        self.settings = settings
        self.positions = _positions(mesh)
        self.parts, self.rendered = _parts(mesh)
        self.guard_parts = (settings.profile != "GENERAL" or bool(settings.far_error)
                            or settings.outer_shell or settings.sections != "OFF")
        self.anchors = {}
        if settings.protected_group:
            index = template.vertex_groups[settings.protected_group].index
            for vertex in mesh.vertices:
                weights = [item.weight for item in vertex.groups if item.group == index]
                if weights and weights[0] not in (0.0, 1.0):
                    raise ReductionError("Evaluated protection weights are no longer binary")
                if weights and weights[0] == 1.0:
                    self.anchors[vertex.index + 1] = tuple(vertex.co)
            if not self.anchors:
                raise ReductionError("The evaluated input has lost the protection group")
        self.user_anchor_count = len(self.anchors)
        for index in locked_vertices:
            self.anchors[index + 1] = tuple(mesh.vertices[index].co)
        self.bounds = {}
        self.out_of_bounds = set()
        if self.guard_parts:
            for label, indices in enumerate(self.parts, 1):
                points = self.positions[indices]
                center = points.mean(axis=0)
                relative = points - center
                _, axes = np.linalg.eigh(relative.T @ relative)
                projected = relative @ axes
                self.bounds[label] = (center, axes, projected.min(axis=0), projected.max(axis=0))
        self.component_tag = ""
        self.anchor_tag = ""
        self.sharp_tag = ""
        self.sharp_limit = 0
        self.side_tag = ""

    @property
    def names(self):
        return [name for name in (self.component_tag, self.anchor_tag, self.sharp_tag, self.side_tag) if name]

    def stamp(self, mesh):
        suffix = uuid.uuid4().hex
        regions, pins = _sharp_regions(mesh)
        if regions is not None:
            layer = mesh.attributes.new(name=f"__lodgen_sharp_{suffix}", type="INT", domain="FACE")
            self.sharp_tag = layer.name
            self.sharp_limit = len(regions)
            layer.data.foreach_set("value", regions)
            for index in pins:
                self.anchors[index + 1] = tuple(mesh.vertices[index].co)
        # Adding a layer can invalidate earlier RNA attribute handles.
        if self.guard_parts:
            self.component_tag = mesh.attributes.new(name=f"__lodgen_parts_{suffix}", type="INT", domain="POINT").name
        if self.anchors:
            self.anchor_tag = mesh.attributes.new(name=f"__lodgen_pins_{suffix}", type="INT", domain="POINT").name
        if self.component_tag:
            values = [0] * len(mesh.vertices)
            for label, indices in enumerate(self.parts, 1):
                for index in indices:
                    values[index] = label
            mesh.attributes[self.component_tag].data.foreach_set("value", values)
        if self.anchor_tag:
            mesh.attributes[self.anchor_tag].data.foreach_set(
                "value", [index + 1 if index + 1 in self.anchors else 0 for index in range(len(mesh.vertices))]
            )

    def check(self, mesh, *, check_bounds=True):
        self.out_of_bounds.clear()
        if self.sharp_tag:
            layer = mesh.attributes.get(self.sharp_tag)
            if layer is None or layer.domain != "FACE" or layer.data_type != "INT":
                return "Sharp edge regions were lost"
            regions = appearance._array(layer.data, "value", 1, np.int32)
            if np.any(regions <= 0) or np.any(regions > self.sharp_limit):
                return "Sharp edge regions became invalid"
        parts, rendered = _parts(mesh)
        if self.anchor_tag:
            attribute = mesh.attributes.get(self.anchor_tag)
            if attribute is None:
                return "protected-vertex identities were lost"
            found = set()
            for vertex, item in zip(mesh.vertices, attribute.data):
                label = item.value
                if (
                    label in self.anchors and tuple(vertex.co) == self.anchors[label]
                    and ((label - 1 not in self.rendered) or vertex.index in rendered)
                ):
                    found.add(label)
            if found != self.anchors.keys():
                return "a protected vertex moved or disappeared"
        if self.component_tag:
            attribute = mesh.attributes.get(self.component_tag)
            if attribute is None:
                return "component identities were lost"
            labels = [item.value for item in attribute.data]
            mapped = {}
            for indices in parts:
                identities = {labels[index] for index in indices}
                if len(identities) != 1:
                    return "a component identity became ambiguous"
                label = identities.pop()
                if label not in self.bounds or label in mapped:
                    return "a rendered component split or changed identity"
                mapped[label] = indices
            if mapped.keys() != self.bounds.keys():
                return "a rendered component disappeared"
            if not check_bounds:
                return ""
            positions = _positions(mesh)
            for label, indices in mapped.items():
                center, axes, lower, upper = self.bounds[label]
                projected = (positions[indices] - center) @ axes
                # Relative to each measured axis, not the long axis of a thin part.
                epsilon = 1e-6
                tolerance = np.maximum((upper - lower) * self.settings.bounds_error, epsilon)
                if (
                    np.any(np.abs(projected.min(axis=0) - lower) > tolerance)
                    or np.any(np.abs(projected.max(axis=0) - upper) > tolerance)
                ):
                    self.out_of_bounds.add(label)
            if self.out_of_bounds:
                return (
                    f"Trial exceeded the {self.settings.bounds_error * 100:g}% bounds limit "
                    f"on {len(self.out_of_bounds)} of {len(self.bounds)} parts"
                )
        return ""

    def local_retry(self, mesh, remaining):
        """Lock offending parts only when cheaper than halving the savings."""
        if not self.out_of_bounds:
            return [], 0
        # Use the actual Collapse input, since planar dissolve may have
        # changed vertex indices. Each triangle belongs to exactly one part.
        labels = np.empty(len(mesh.vertices), dtype=np.int32)
        mesh.attributes[self.component_tag].data.foreach_get("value", labels)
        mask = np.isin(labels, list(self.out_of_bounds))
        mesh.calc_loop_triangles()
        vertices = np.empty(3 * len(mesh.loop_triangles), dtype=np.int32)
        mesh.loop_triangles.foreach_get("vertices", vertices)
        # Reserve the full cost only for the fallback. Other parts may
        # still have enough room to meet the original budget.
        cost = np.count_nonzero(mask[vertices[::3]])
        if not cost or 2 * cost >= remaining:
            return [], 0
        return np.flatnonzero(mask).tolist(), cost

    def finish(self, mesh):
        if self.sharp_tag:
            _restore_sharp_edges(mesh, self.sharp_tag)
        for name in self.names:
            attribute = mesh.attributes.get(name)
            if attribute is not None:
                mesh.attributes.remove(attribute)


def _reduce_sections(context, template, mesh, collection, staging, settings, evaluate, surface, requested):
    guard = _Guard(mesh, template, settings)
    if guard.user_anchor_count == len(mesh.vertices):
        return None
    _, crease_pins = _sharp_regions(mesh)
    for index in crease_pins:
        guard.anchors[index + 1] = tuple(mesh.vertices[index].co)
    locked = surface.locked_vertices(mesh) if surface else []
    channels = surface.channels if surface else ()
    result = sections.partition(mesh, template, guard, locked, channels, staging, requested)
    if not result:
        return None
    shape, remainder, cost, rings, grooves, boxes = result
    count = _triangles(shape)
    saved = cost - count
    if remainder is None:
        report = Report(settings.profile, cost, requested, count, guard.user_anchor_count, len(guard.parts),
                        0, False, False, "")
        accepted = shape
    else:
        # Collapse triangulates even untouched regions. Only pass unrecognized
        # components through it, including any parts containing artist pins.
        target = max(1, requested - count)
        other, report = reduce(
            context, template, remainder, collection, staging, min(1, target / _triangles(remainder)),
            replace(settings, sections="OFF"), evaluate, requested_triangles=target,
        )
        accepted = sections.combine(shape, other, staging)
        for temp in (shape, other, remainder):
            staging.discard_mesh(temp)
    total = _triangles(accepted)
    limited = total > requested
    return accepted, replace(
        report, input_triangles=_triangles(mesh), requested_triangles=requested, actual_triangles=total,
        sections_applied=True, section_parts=rings, panel_joints=grooves, section_triangles_saved=saved,
        sphere_boxes=boxes,
        guarded_components=len(guard.parts), limited=limited,
        reason=(report.reason or "Regular sections or protected details limited reduction") if limited else "",
        appearance_channels=tuple(c.name for c in channels), appearance_vertices=len(locked),
        appearance_transferred=report.appearance_transferred or bool(saved and channels),
        appearance_unhandled=surface.unhandled if surface else (),
    )


def reduce(
    context, template, input_mesh, collection, staging, ratio, settings, evaluate, surface=None,
    *, requested_triangles=None,
):
    """Reduce a private mesh; relax the budget rather than silently break guards."""
    input_count = _triangles(input_mesh)
    requested = max(1, int(input_count * ratio)) if requested_triangles is None else requested_triangles
    if isinstance(requested, bool) or not isinstance(requested, int) or requested < 1:
        raise ReductionError("The triangle target must be a positive integer")
    own_surface = surface is None
    try:
        if surface is None and settings.surface_transfer:
            surface = appearance.Reference(input_mesh, template)
    except appearance.TransferError as error:
        raise ReductionError(str(error)) from error
    if settings.sections != "OFF":
        # Occlusion queries for Outer Shell must see the entire mesh.
        if not settings.outer_shell and requested < input_count:
            result = _reduce_sections(
                context, template, input_mesh, collection, staging, settings, evaluate, surface, requested,
            )
            if result is not None:
                return result
        settings = replace(settings, sections="OFF")
    locked = surface.locked_vertices(input_mesh) if surface else []
    guard = _Guard(input_mesh, template, settings, locked_vertices=locked)
    if requested > input_count or guard.user_anchor_count == len(input_mesh.vertices):
        # Neither an oversized budget nor a fully fixed input calls for
        # remeshing. Preserve its exact corner data and hand edits.
        accepted = input_mesh.copy()
        accepted.use_fake_user = False
        staging.meshes.append(accepted)
        if surface and not own_surface:
            surface.stamp(accepted)
        return accepted, Report(
            settings.profile, input_count, requested, input_count, guard.user_anchor_count,
            len(guard.parts) if guard.guard_parts else 0, 0, False, requested != input_count,
            "target exceeds the previous LOD; kept full input without upsampling"
            if requested > input_count else f"All {guard.user_anchor_count:,} vertices are fixed",
            tuple(channel.name for channel in surface.channels) if surface else (),
            len(locked), False, surface.unhandled if surface else (),
        )
    working_mesh = input_mesh.copy()
    staging.meshes.append(working_mesh)
    working_mesh.use_fake_user = False
    guard.stamp(working_mesh)
    if surface:
        surface.stamp(working_mesh)
    straightened = saved = 0
    if settings.far_error and requested < input_count:
        shape, tips, straightened = far.straighten(working_mesh, template, guard, surface, staging)
        if shape is not None:
            staging.discard_mesh(working_mesh)
            if own_surface and surface:
                surface.strip(shape)
            shape_count = _triangles(shape)
            saved = input_count - shape_count
            if shape_count <= requested:
                return shape, Report(
                    settings.profile, input_count, requested, shape_count, guard.user_anchor_count,
                    len(guard.parts), 0, False, False, "",
                    tuple(channel.name for channel in surface.channels) if surface else (),
                    len(locked), bool(surface and any(ch.uv for ch in surface.channels)),
                    surface.unhandled if surface else (), straightened, saved,
                )
            # Collapse measures against the accepted straightened shape. Its
            # UVs and colors are now the local reference. Keep the original
            # LOD0 reference separate until the creation batch retires it.
            working_mesh = shape
            if surface:
                try:
                    surface = appearance.Reference(shape, template)
                except appearance.TransferError as error:
                    raise ReductionError(str(error)) from error
                own_surface = True
                locked = surface.locked_vertices(shape)
                surface.stamp(shape)
            guard = _Guard(shape, template, settings, locked_vertices=locked + tips)
            guard.stamp(shape)
            if not surface or not surface.channels:
                # With no appearance transfer there is no face provenance to
                # reuse for the winding check after Collapse.
                side = shape.attributes.new(name="__lodgen_side_" + uuid.uuid4().hex, type="INT", domain="FACE")
                side.data.foreach_set("value", list(range(len(shape.polygons))))
                guard.side_tag = side.name
    exterior = None
    try_shell = settings.outer_shell and requested < input_count
    if try_shell:
        result = shell.trim(working_mesh, template, guard, surface, staging, requested)
        if result is not None:
            exterior, loss, weld_transfer = result
            guard.finish(exterior)
            if surface and own_surface:
                surface.strip(exterior)
            count = _triangles(exterior)
            shell_report = Report(
                settings.profile, input_count, requested, count, guard.user_anchor_count,
                len(guard.parts), 0, False, count > requested,
                "Exterior coverage or fixed topology limited reduction" if count > requested else "",
                tuple(channel.name for channel in surface.channels) if surface else (),
                len(locked), weld_transfer or bool(straightened and surface and any(ch.uv for ch in surface.channels)),
                surface.unhandled if surface else (), straightened, saved,
                shell_triangles_saved=input_count - saved - count, shell_coverage_loss=loss,
            )
            if count <= requested:
                staging.discard_mesh(working_mesh)
                return exterior, shell_report
    working = staging.copy_object(template, working_mesh, collection, "__LODGen_reduce__")
    working.hide_viewport = False
    planar_applied = False
    reason = ""
    if settings.profile == "HARD_SURFACE" and settings.planar_angle > 0 and not locked and not straightened:
        modifier = working.modifiers.new("LODGen planar pre-pass", "DECIMATE")
        modifier.decimate_type = "DISSOLVE"
        modifier.angle_limit = settings.planar_angle
        modifier.delimit = PLANAR_DELIMITERS
        modifier.use_dissolve_boundaries = False
        planar = evaluate(context, working, staging)
        planar_reason = guard.check(planar)
        if _triangles(planar) and _triangles(planar) <= input_count and not planar_reason:
            staging.discard_temporary(working, working_mesh)
            working_mesh = planar
            working = staging.copy_object(template, working_mesh, collection, "__LODGen_reduce__")
            working.hide_viewport = False
            planar_applied = True
        else:
            staging.discard_mesh(planar)
            working.modifiers.clear()
            reason = "planar pre-pass skipped: " + (planar_reason or "invalid triangle count")
    modifier = working.modifiers.new("LODGen Collapse", "DECIMATE")
    modifier.decimate_type = "COLLAPSE"
    modifier.use_collapse_triangulate = True
    modifier.use_symmetry = False
    auto_group = ""

    def pin_vertices(indices):
        nonlocal auto_group
        if not auto_group:
            group = working.vertex_groups.new(name="__LODGen_fixed_" + uuid.uuid4().hex)
            auto_group = group.name
            # Combine the artist's mask with appearance, crease and bend locks
            # without adding retry weights to the artist's group, even after planar.
            if guard.anchor_tag:
                pins = working_mesh.attributes[guard.anchor_tag].data
                group.add([i for i, item in enumerate(pins) if item.value in guard.anchors], 1.0, "REPLACE")
            modifier.vertex_group = auto_group
        if indices:
            working.vertex_groups[auto_group].add(indices, 1.0, "REPLACE")

    if guard.anchors or guard.guard_parts:
        # Invert influence: weight 1 cannot participate in edge collapses.
        modifier.invert_vertex_group = True
        modifier.vertex_group_factor = 1.0
        if len(guard.anchors) > guard.user_anchor_count:
            pin_vertices([])
        elif settings.protected_group:
            modifier.vertex_group = settings.protected_group
    base_count = _triangles(working_mesh)
    trial_ratio = min(1.0, requested / max(1, base_count))
    tighter_ratio = None
    accepted = None
    transferred = False
    for attempts in range(1, MAX_ATTEMPTS + 1):
        modifier.ratio = trial_ratio
        candidate = evaluate(context, working, staging)
        count = _triangles(candidate)
        failure = guard.check(candidate)
        if not 0 < count <= input_count:
            failure = failure or "invalid triangle count"
        if not failure:
            if accepted is not None and count >= _triangles(accepted):
                staging.discard_mesh(candidate)
                break
            try:
                candidate_transferred = surface.transfer(candidate) if surface else False
                if straightened:
                    failure = far.check_collapse(working_mesh, candidate, guard, surface)
            except appearance.TransferError as error:
                failure = str(error) or "appearance transfer failed"
        if not failure:
            if accepted is not None:
                staging.discard_mesh(accepted)
            accepted, transferred = candidate, candidate_transferred
            # With the offending parts pinned, try the pre-reserve budget
            # again. Keep the validated mesh until a smaller one passes both
            # the dimensional and appearance checks, within the same cap.
            if tighter_ratio is None or count <= requested:
                break
            trial_ratio, tighter_ratio = tighter_ratio, None
            continue

        reason = failure
        staging.discard_mesh(candidate)
        if attempts == MAX_ATTEMPTS:
            break
        indices, cost = guard.local_retry(working_mesh, base_count - count)
        if indices:
            pin_vertices(indices)
            # Once a fallback exists, add any new locks at the tighter ratio.
            if accepted is None:
                tighter_ratio = trial_ratio
                trial_ratio = (count + cost) / base_count
        elif accepted is not None:
            break
        elif straightened and attempts == 1 and requested < input_count // 2 < base_count:
            # A very low budget can hit the fixed-vertex floor repeatedly.
            # Try a half-input fallback while there are still enough trials
            # to identify and lock local outliers at that budget.
            trial_ratio = (input_count // 2) / base_count
            tighter_ratio = (min(count, input_count // 2) / base_count + trial_ratio) / 2
        else:
            tighter_ratio = None
            trial_ratio = (trial_ratio + 1.0) * 0.5
    if accepted is None and straightened:
        # A failed Collapse must not throw away the checked bend reduction.
        accepted = working_mesh.copy()
        staging.meshes.append(accepted)
        accepted.use_fake_user = False
        transferred = bool(surface and any(ch.uv for ch in surface.channels))
    if accepted is not None and auto_group:
        clean = staging.copy_object(working, accepted, collection, "__LODGen_fixed_clean__")
        clean.vertex_groups.remove(clean.vertex_groups[auto_group])
        staging.discard_object(clean)
    staging.discard_temporary(working, working_mesh)
    if accepted is None:
        accepted = input_mesh.copy()
        staging.meshes.append(accepted)
        accepted.use_fake_user = False
        planar_applied = False
        transferred = False
        reason = "kept full input: " + reason
        if surface and not own_surface:
            surface.stamp(accepted)
    else:
        guard.finish(accepted)
    if surface and own_surface:
        surface.strip(accepted)
    actual = _triangles(accepted)
    if exterior is not None:
        # A partial shell should never prevent a better guarded Collapse on
        # e.g. a dense smooth object with just a few hidden faces.
        if shell_report.actual_triangles < actual:
            staging.discard_mesh(accepted)
            return exterior, replace(shell_report, attempts=attempts)
        staging.discard_mesh(exterior)
    limited = actual > requested
    if not limited and not reason.startswith("planar pre-pass skipped"):
        reason = ""
    return accepted, Report(
        settings.profile, input_count, requested, actual, guard.user_anchor_count,
        len(guard.parts) if guard.guard_parts else 0, attempts, planar_applied,
        limited, reason if reason else ("protected topology or Blender's minimum mesh size" if limited else ""),
        tuple(channel.name for channel in surface.channels) if surface else (),
        len(locked), transferred,
        surface.unhandled if surface else (), straightened, saved, shell_skipped=try_shell,
    )
