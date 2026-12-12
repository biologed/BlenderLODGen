"""Triangle targets; changing the budget basis never changes the mesh input."""

from dataclasses import dataclass
import json
import math
import struct


@dataclass(frozen=True)
class Budget:
    ratio: float = 0.5
    from_lod0: bool = False

    def validate(self):
        if (
            isinstance(self.ratio, bool) or not isinstance(self.ratio, (int, float))
            or not math.isfinite(self.ratio) or self.ratio <= 0
        ):
            raise ValueError("The budget ratio must be finite and greater than zero")
        if not isinstance(self.from_lod0, bool):
            raise ValueError("Choose whether the budget is relative to LOD0")
        return self

    def requested(self, input_triangles, lod0_triangles):
        self.validate()
        basis = lod0_triangles if self.from_lod0 else input_triangles
        return max(1, int(basis * self.ratio))

    def encoded(self):
        self.validate()
        return json.dumps(
            {"ratio": float(self.ratio), "basis": "LOD0" if self.from_lod0 else "PREVIOUS"},
            sort_keys=True, allow_nan=False,
        )

    @classmethod
    def decode(cls, value):
        data = json.loads(value)
        if not isinstance(data, dict) or data.get("basis") not in {"LOD0", "PREVIOUS"}:
            raise ValueError("Unknown budget basis")
        return cls(data.get("ratio"), data["basis"] == "LOD0").validate()


def convert(ratios, *, to_lod0):
    """Convert a planned chain without existing meshes or guarded input counts."""
    result = []
    previous = 1.0
    for ratio in ratios:
        Budget(ratio).validate()
        if to_lod0:
            previous *= ratio
            result.append(previous)
        else:
            result.append(ratio / previous)
            previous = ratio
    return result


def convert_percent(percent, old_basis, new_basis):
    """Preserve an existing input's integer target through Blender's float32 UI."""
    if old_basis < 1 or new_basis < 1:
        raise ValueError("Budget conversion needs non-empty input meshes")
    Budget(percent / 100).validate()
    if old_basis == new_basis:
        return percent
    target = max(1, int(old_basis * (percent / 100)))
    candidate = struct.unpack("f", struct.pack("f", target * 100 / new_basis))[0]
    if max(1, int(new_basis * (candidate / 100))) < target:
        # A rounded-down UI fraction would accidentally request one triangle
        # less. Move up one float32 ULP, not an arbitrary percentage/epsilon.
        bits = struct.unpack("I", struct.pack("f", candidate))[0]
        candidate = struct.unpack("f", struct.pack("I", bits + 1))[0]
    return candidate
