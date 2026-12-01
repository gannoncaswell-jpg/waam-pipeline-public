from __future__ import annotations

from array import array
from dataclasses import dataclass, replace
import hashlib
import math
import statistics
import sys
from typing import Iterable

SCHEMA = "thermal-range-calibration/1"
SETTLE_S = 7.0
MIN_PIXELS = 50
Calibration = dict


def finite(value) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def emissivity_key(value) -> float:

    if not finite(value) or not 0 < value <= 1:
        raise ValueError("valid emissivity is required")
    return round(value, 4)


@dataclass(frozen=True)
class Frame:
    at: float
    case: int
    raw: bytes
    sha256: str
    serial: str
    emissivity: float
    settings_hash: str
    configuration: str
    run_id: str
    scope: str
    switch_at: float
    reason: str = "cooled"
    settling: bool = False
    still_since: float | None = None
    nuc: bool = False
    width: int = 320
    height: int = 240
    recording_identities: tuple[dict, ...] = ()

    def values(self) -> list[float] | None:
        if (not isinstance(self.raw, bytes) or len(self.raw) != self.width * self.height * 2
                or self.width != 320 or self.height != 240
                or hashlib.sha256(self.raw).hexdigest() != self.sha256
                or not finite(self.at) or not finite(self.switch_at)
                or not self.serial or not self.scope or not self.configuration
                or not self.settings_hash or not self.run_id
                or not finite(self.emissivity) or not 0 < self.emissivity <= 1
                or self.settling or self.nuc or type(self.case) is not int or self.case not in (1, 2)):
            return None
        counts = array("H", self.raw)
        if sys.byteorder != "little":
            counts.byteswap()
        values = [count * 0.1 - 273.15 for count in counts]
        sample = sorted(values[::17])
        if sample[int(len(sample) * .99)] - sample[int(len(sample) * .01)] < .5:
            return None
        maximum = max(values)
        if not ((self.case == 1 and 0 <= maximum < 350)
                or (self.case == 2 and 200 <= maximum < 1200)):
            return None
        return values


@dataclass(frozen=True)
class PixelPair:
    pixel: int
    reported_c: float
    case1_c: float
    before_at: float
    after_at: float
    evidence: dict
    correction_c: float | None = None
    estimate_c: float | None = None
    cooling_frames: tuple[str, ...] = ()


def pairs_at_switch(frames_before: Iterable[Frame], frames_after: Iterable[Frame], *,
                    max_gap_s: float = 15.0, min_still_s: float = 60.0) -> list[PixelPair]:


    if not finite(max_gap_s) or max_gap_s <= 0 or not finite(min_still_s) or min_still_s < 60:
        raise ValueError("invalid pair limits")
    def first_valid(frames):
        for frame in frames:
            values = frame.values()
            if values is not None:
                return [(frame, values)]
        return []
    before = first_valid(f for f in sorted(frames_before, key=lambda f: f.at, reverse=True)
                         if f.case == 2 and f.at < f.switch_at and f.reason in ("cooled", "under 320"))
    after = first_valid(f for f in sorted(frames_after, key=lambda f: f.at)
                        if f.case == 1 and f.at >= f.switch_at + SETTLE_S)
    if not before or not after:
        return []
    first, high = before[0]
    last, low = after[0]
    if (not 0 < last.at - first.at <= max_gap_s
            or first.switch_at != last.switch_at
            or (first.serial, first.emissivity, first.configuration, first.scope)
            != (last.serial, last.emissivity, last.configuration, last.scope)
            or not finite(first.still_since) or first.at - first.still_since < min_still_s
            or not finite(last.still_since) or last.still_since != first.still_since):
        return []
    evidence = {
        "serial": first.serial, "emissivity": first.emissivity,
        "configuration": first.configuration, "scope": first.scope,
        "switch_at": first.switch_at, "reason": first.reason,
        "run_ids": sorted({first.run_id, last.run_id}),
        "settings_hashes": sorted({first.settings_hash, last.settings_hash}),
        "before_sha": first.sha256, "after_sha": last.sha256,
        "before_at": first.at, "after_at": last.at, "still_since": first.still_since,
        "recording_identities": list(first.recording_identities),
    }
    evidence["id"] = hashlib.sha256(
        f"{first.serial}:{first.emissivity}:{first.scope}:{first.switch_at:.6f}".encode()
    ).hexdigest()
    return [PixelPair(i, reported, true, first.at, last.at, evidence)
            for i, (reported, true) in enumerate(zip(high, low))
            if 100 <= reported < 200 and 0 <= true < 350]


def cooling_series(pair: PixelPair, later_case1_frames: Iterable[Frame]) -> list[tuple[Frame, list[float]]]:

    evidence = pair.evidence
    unique = {}
    for frame in later_case1_frames:
        if (frame.case == 1 and pair.after_at < frame.at <= pair.after_at + 30
                and frame.at >= frame.switch_at + SETTLE_S
                and (frame.serial, frame.emissivity, frame.configuration, frame.scope, frame.switch_at)
                == (evidence["serial"], evidence["emissivity"], evidence["configuration"],
                    evidence["scope"], evidence["switch_at"])
                and frame.still_since == evidence["still_since"]):
            values = frame.values()
            if values is not None:
                unique[frame.at] = (frame, values)
    return [unique[t] for t in sorted(unique)]


def _remove_cooling(pair: PixelPair, series: list[tuple[Frame, list[float]]]) -> PixelPair:
    valid = [(frame, values[pair.pixel]) for frame, values in series if 0 <= values[pair.pixel] < 350]
    if len(valid) < 2:
        return replace(pair, estimate_c=None, correction_c=None, cooling_frames=())
    xs = [frame.at - pair.after_at for frame, _value in valid]
    mean = statistics.mean(xs)
    denominator = sum((x - mean) ** 2 for x in xs)
    if denominator <= 0:
        return replace(pair, estimate_c=None, correction_c=None, cooling_frames=())
    slope = sum((x - mean) * value for x, (_frame, value) in zip(xs, valid)) / denominator
    correction = -slope * (pair.after_at - pair.before_at)
    estimate = pair.case1_c + correction
    return replace(pair, estimate_c=estimate if 0 <= estimate < 350 else None,
                   correction_c=correction, cooling_frames=tuple(frame.sha256 for frame, _value in valid))


def remove_cooling(pair: PixelPair, later_case1_frames: Iterable[Frame]) -> PixelPair:
    return _remove_cooling(pair, cooling_series(pair, later_case1_frames))


def correct_pairs(pairs: list[PixelPair], later_case1_frames: Iterable[Frame]) -> list[PixelPair]:

    if not pairs:
        return []
    series = cooling_series(pairs[0], later_case1_frames)
    if any(pair.evidence != pairs[0].evidence for pair in pairs):
        raise ValueError("cooling correction requires one switch")
    return [_remove_cooling(pair, series) for pair in pairs]


def _bins(pairs: list[PixelPair]) -> list[dict]:
    grouped = {start: [] for start in range(100, 200, 5)}
    for pair in pairs:
        if (finite(pair.reported_c) and 100 <= pair.reported_c < 200
                and finite(pair.estimate_c) and 0 <= pair.estimate_c < 350
                and finite(pair.correction_c) and len(pair.cooling_frames) >= 2):
            grouped[100 + int((pair.reported_c - 100) // 5) * 5].append(pair)
    result = []
    for start, samples in grouped.items():
        if not samples:
            continue
        median = statistics.median(p.estimate_c for p in samples)
        mad = statistics.median(abs(p.estimate_c - median) for p in samples)
        result.append({"low_c": start, "high_c": start + 5, "reported_c": statistics.median(
            p.reported_c for p in samples), "estimate_c": median, "median_c": median,
            "plus_minus_c": max(15.0 if start < 145 else .1, 2 * 1.4826 * mad),
            "count": len(samples), "min_reported_c": min(p.reported_c for p in samples),
            "max_reported_c": max(p.reported_c for p in samples)})

    blocks = []
    for index, row in enumerate(result):
        if row["count"] < MIN_PIXELS:
            continue
        blocks.append(([index], row["estimate_c"] * row["count"], row["count"]))
        while len(blocks) > 1 and blocks[-2][1] / blocks[-2][2] > blocks[-1][1] / blocks[-1][2]:
            right, left = blocks.pop(), blocks.pop()
            blocks.append((left[0] + right[0], left[1] + right[1], left[2] + right[2]))
    for indexes, total, count in blocks:
        for index in indexes:
            row = result[index]
            row["estimate_c"] = total / count

            row["plus_minus_c"] += abs(row["estimate_c"] - row["median_c"])
    return result


def fit(pairs: Iterable[PixelPair]) -> Calibration:
    usable = [p for p in pairs if finite(p.estimate_c) and finite(p.correction_c) and len(p.cooling_frames) >= 2]
    if not usable:
        raise ValueError("no cooling-corrected pixels")
    identities = {(p.evidence["serial"], emissivity_key(p.evidence["emissivity"])) for p in usable}
    if len(identities) != 1:
        raise ValueError("cannot combine camera serials or emissivities")
    if len({(p.evidence["id"], p.pixel) for p in usable}) != len(usable):
        raise ValueError("duplicate pixel evidence")
    switches = {}
    for pair in usable:
        switches.setdefault(pair.evidence["id"], []).append(pair)
    serial, emissivity = next(iter(identities))
    bindings = {}
    for items in switches.values():
        for binding in items[0].evidence.get("recording_identities", []):
            key = binding["run_key"]
            if key in bindings and bindings[key] != binding:
                raise ValueError("conflicting recording identity")
            if (binding["serial"], emissivity_key(binding["emissivity"])) == (serial, emissivity):
                bindings[key] = binding
    return {"schema": SCHEMA, "serial": serial, "emissivity": emissivity,
            "recording_identities": list(bindings.values()),
            "bins": _bins(usable), "switches": [
                {**items[0].evidence, "bins": _bins(items), "pixels": len(items),
                 "cooling_frame_shas": sorted({sha for p in items for sha in p.cooling_frames}),
                 "correction_min_c": min(p.correction_c for p in items),
                 "correction_max_c": max(p.correction_c for p in items)}
                for _key, items in sorted(switches.items())],
            "run_ids": sorted({r for p in usable for r in p.evidence["run_ids"]}),
            "settings_hashes": sorted({h for p in usable for h in p.evidence["settings_hashes"]})}


def apply(calibration: Calibration, reported_c: float) -> tuple[float, float] | None:

    if not finite(reported_c) or not 100 <= reported_c < 200 or calibration.get("schema") != SCHEMA:
        return None
    bins = [b for b in calibration.get("bins", []) if b.get("count", 0) >= MIN_PIXELS]
    selected = next((b for b in bins if b["low_c"] <= reported_c < b["high_c"]), None)
    if selected is None or not bins or not bins[0]["min_reported_c"] <= reported_c <= bins[-1]["max_reported_c"]:
        return None
    value = selected["estimate_c"]
    uncertainty = selected["plus_minus_c"]
    for left, right in zip(bins, bins[1:]):
        if (left["high_c"] == right["low_c"]
                and left["reported_c"] <= reported_c <= right["reported_c"]):
            fraction = (reported_c - left["reported_c"]) / (right["reported_c"] - left["reported_c"])
            value = left["estimate_c"] + fraction * (right["estimate_c"] - left["estimate_c"])
            uncertainty = max(uncertainty, left["plus_minus_c"], right["plus_minus_c"])
            break
    return value, max(uncertainty, 15.0 if reported_c < 145 else .1)


def main(argv=None) -> int:
    from .thermal_calibration_store import cli
    return cli(argv)


if __name__ == "__main__":
    raise SystemExit(main())
