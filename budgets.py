"""Triangle targets; changing the budget basis never changes the mesh input."""

from dataclasses import dataclass
import json
import math


@dataclass(frozen=True)
class Budget:
    ratio: float = 0.5
    from_lod0: bool = False

    def validate(self):
        if (
            isinstance(self.ratio, bool) or not isinstance(self.ratio, (int, float))
            or not math.isfinite(self.ratio) or not 0 < self.ratio <= 1
        ):
            raise ValueError("The ratio must be greater than zero and at most one")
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
    """Preserve nominal cumulative targets, without rounding/clamping a schedule."""
    result = []
    previous = 1.0
    for ratio in ratios:
        Budget(ratio).validate()
        if to_lod0:
            previous *= ratio
            result.append(previous)
        else:
            if ratio > previous + 1e-7:
                raise ValueError(
                    "Increasing LOD0 targets cannot be converted to ratios of at most 100%; "
                    "lower the later target first"
                )
            result.append(min(1.0, ratio / previous))
            previous = ratio
    return result
