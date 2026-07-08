"""
Pure sizing math for NV_SmartResize (no torch/comfy imports — offline-testable).

Four planning modes:
  - wan_closest:    numeric parity with WanVideoWrapper's "Image Resize To Closest"
                    (area budget + /16 latent-stride snap).
  - seedance_image: comply with the Seedance 2.0 image-input contract while keeping
                    aspect ratio: AR 0.4-2.5 (w/h; the range is exactly symmetric so
                    orientation doesn't matter), sides 300-6000 px.
  - seedance_video: comply with the video-input contract: pixel area within
                    [409,600 .. 8,295,044]; even dimensions for h264.
  - custom_area:    plain fit-to-area-budget with a caller divisor.

Seedance limits are doc-verbatim from SEEDANCE_2.0_CAPABILITIES.md "Input limits"
(BytePlus doc 2298881): images "AR 0.4-2.5; 300-6000px; <30 MB", videos
"pixel area 409,600-8,295,044; 24-60 fps; <200 MB". File-size/fps caps are NOT this
module's job — it only owns pixel geometry.

Smart-adjust principles (agreed 2026-07-07):
  - Maintain aspect ratio; never silently change it. An image AR outside the legal
    window RAISES unless the caller chose crop_to_new (explicit crop consent).
  - Never upscale a source beyond its native size just to fill the budget (upscaling
    a reference buys nothing) — EXCEPT to satisfy a hard API minimum (video area
    floor, image 300px min side), which is noted.
  - If the planned dims equal the input dims, report changed=False so the node can
    pass the tensor through untouched (no pointless lossy resample).
"""
from __future__ import annotations

import math
from typing import List, NamedTuple, Tuple

# --- WAN parity constants (VAE stride x patch = /16 snap, from WanVideoWrapper) ---
WAN_STRIDE_HW = 8
WAN_PATCH_HW = 2

# --- Seedance 2.0 input limits (doc 2298881 via SEEDANCE_2.0_CAPABILITIES.md) ---
SEEDANCE_IMG_AR_MIN = 0.4
SEEDANCE_IMG_AR_MAX = 2.5
SEEDANCE_IMG_SIDE_MIN = 300
SEEDANCE_IMG_SIDE_MAX = 6000
SEEDANCE_VID_AREA_MIN = 409_600
SEEDANCE_VID_AREA_MAX = 8_295_044

MODES = ("wan_closest", "seedance_image", "seedance_video", "custom_area")
AR_MODES = ("keep_input", "stretch_to_new", "crop_to_new")


class ResizePlan(NamedTuple):
    """Planned output geometry. crop is a common_upscale crop arg."""

    width: int
    height: int
    crop: str  # "disabled" | "center"
    changed: bool
    notes: Tuple[str, ...]


def _aspect_and_crop(in_h: int, in_w: int, gen_w: int, gen_h: int, preservation: str) -> Tuple[float, str]:
    """Resolve the target aspect (h/w) + crop flag from the preservation mode."""
    if preservation == "keep_input":
        return in_h / in_w, "disabled"
    if preservation == "stretch_to_new":
        return gen_h / gen_w, "disabled"
    if preservation == "crop_to_new":
        return gen_h / gen_w, "center"
    raise ValueError(f"[NV_SmartResize] unknown aspect_ratio_preservation {preservation!r} (want one of {AR_MODES})")


def _even_divisor(divisor: int) -> int:
    """Seedance outputs feed h264 (yuv420) — force an even snap divisor."""
    divisor = max(1, int(divisor))
    return divisor if divisor % 2 == 0 else divisor + 1


def _snap_round(value: float, divisor: int) -> int:
    return max(divisor, int(round(value / divisor)) * divisor)


def _snap_ceil(value: float, divisor: int) -> int:
    return max(divisor, int(math.ceil(value / divisor)) * divisor)


def _snap_floor(value: float, divisor: int) -> int:
    return max(divisor, int(math.floor(value / divisor)) * divisor)


def _dims_from_area(area: float, aspect_h_over_w: float) -> Tuple[float, float]:
    """Ideal float (w, h) with w*h == area and h/w == aspect."""
    h = math.sqrt(area * aspect_h_over_w)
    w = math.sqrt(area / aspect_h_over_w)
    return w, h


def _nudge_into_area_window(w: int, h: int, divisor: int, area_min: int, area_max: int) -> Tuple[int, int]:
    """Post-snap correction: step the larger/smaller dim by one divisor until the
    pixel area sits inside [area_min, area_max]. Snapping moves area by at most a
    few percent, so this converges in a handful of steps; 64 is a hard backstop."""
    for _ in range(64):
        area = w * h
        if area > area_max:
            if w >= h:
                w -= divisor
            else:
                h -= divisor
        elif area < area_min:
            if w <= h:
                w += divisor
            else:
                h += divisor
        else:
            break
        w = max(w, divisor)
        h = max(h, divisor)
    return w, h


def wan_closest_dims(in_h: int, in_w: int, gen_w: int, gen_h: int, preservation: str) -> Tuple[int, int, str]:
    """Numeric parity with WanVideoWrapper's WanVideoImageResizeToClosest.process()."""
    aspect, crop = _aspect_and_crop(in_h, in_w, gen_w, gen_h, preservation)
    max_area = gen_w * gen_h
    lat_h = round(math.sqrt(max_area * aspect) // WAN_STRIDE_HW // WAN_PATCH_HW * WAN_PATCH_HW)
    lat_w = round(math.sqrt(max_area / aspect) // WAN_STRIDE_HW // WAN_PATCH_HW * WAN_PATCH_HW)
    return int(lat_w * WAN_STRIDE_HW), int(lat_h * WAN_STRIDE_HW), crop


def custom_area_dims(in_h: int, in_w: int, gen_w: int, gen_h: int, preservation: str, divisor: int) -> Tuple[int, int, str]:
    """Plain fit to the gen_w*gen_h area budget, snapped to `divisor`."""
    aspect, crop = _aspect_and_crop(in_h, in_w, gen_w, gen_h, preservation)
    divisor = max(1, int(divisor))
    w_f, h_f = _dims_from_area(float(gen_w * gen_h), aspect)
    return _snap_round(w_f, divisor), _snap_round(h_f, divisor), crop


def seedance_image_dims(
    in_h: int, in_w: int, gen_w: int, gen_h: int, preservation: str, divisor: int
) -> Tuple[int, int, str, List[str]]:
    """Seedance image-ref contract: AR 0.4-2.5, sides 300-6000, no needless upscale."""
    notes: List[str] = []
    aspect, crop = _aspect_and_crop(in_h, in_w, gen_w, gen_h, preservation)
    div = _even_divisor(divisor)

    ar_wh = 1.0 / aspect  # width/height; the [0.4, 2.5] window is exactly symmetric
    if not (SEEDANCE_IMG_AR_MIN <= ar_wh <= SEEDANCE_IMG_AR_MAX):
        source = "input" if preservation == "keep_input" else "requested generation"
        raise ValueError(
            f"[NV_SmartResize] {source} aspect ratio {ar_wh:.3f} (w/h) is outside the Seedance image "
            f"window [{SEEDANCE_IMG_AR_MIN}, {SEEDANCE_IMG_AR_MAX}] (doc 2298881). Fix: pre-crop the "
            f"source, or use aspect_ratio_preservation='crop_to_new' with a legal generation AR."
        )

    in_area = float(in_h * in_w)
    budget = float(gen_w * gen_h)
    target_area = min(in_area, budget)
    if budget > in_area:
        notes.append(f"budget {int(budget)}px² exceeds source {int(in_area)}px² — not upscaling a reference")

    w_f, h_f = _dims_from_area(target_area, aspect)
    long_f, short_f = max(w_f, h_f), min(w_f, h_f)
    if long_f > SEEDANCE_IMG_SIDE_MAX:
        scale = SEEDANCE_IMG_SIDE_MAX / long_f
        w_f, h_f = w_f * scale, h_f * scale
        notes.append(f"long side exceeded Seedance {SEEDANCE_IMG_SIDE_MAX}px cap — downscaled")
        short_f = min(w_f, h_f)
    if short_f < SEEDANCE_IMG_SIDE_MIN:
        scale = SEEDANCE_IMG_SIDE_MIN / short_f
        w_f, h_f = w_f * scale, h_f * scale
        notes.append(f"short side below Seedance {SEEDANCE_IMG_SIDE_MIN}px floor — upscaled to comply")

    w, h = _snap_round(w_f, div), _snap_round(h_f, div)
    # Hard re-clamp: rounding must never break the contract itself.
    side_max = _snap_floor(SEEDANCE_IMG_SIDE_MAX, div)
    side_min = _snap_ceil(SEEDANCE_IMG_SIDE_MIN, div)
    w = min(max(w, side_min), side_max)
    h = min(max(h, side_min), side_max)
    return w, h, crop, notes


def seedance_video_dims(
    in_h: int, in_w: int, gen_w: int, gen_h: int, preservation: str, divisor: int
) -> Tuple[int, int, str, List[str]]:
    """Seedance video-ref contract: pixel area within [409,600 .. 8,295,044], even dims.

    No AR window is documented for video inputs — none is invented here."""
    notes: List[str] = []
    aspect, crop = _aspect_and_crop(in_h, in_w, gen_w, gen_h, preservation)
    div = _even_divisor(divisor)

    in_area = in_h * in_w
    budget = gen_w * gen_h
    if budget < SEEDANCE_VID_AREA_MIN:
        notes.append(
            f"budget {budget}px² is below the Seedance video area floor {SEEDANCE_VID_AREA_MIN} — raised to the floor"
        )
    if in_area < SEEDANCE_VID_AREA_MIN:
        notes.append(f"source area {in_area}px² below the Seedance floor {SEEDANCE_VID_AREA_MIN} — upscaling to comply")
    elif in_area > SEEDANCE_VID_AREA_MAX and budget >= SEEDANCE_VID_AREA_MAX:
        notes.append(f"source area {in_area}px² above the Seedance cap {SEEDANCE_VID_AREA_MAX} — downscaling to the cap")

    target_area = float(min(max(min(in_area, budget), SEEDANCE_VID_AREA_MIN), SEEDANCE_VID_AREA_MAX))
    w_f, h_f = _dims_from_area(target_area, aspect)
    w, h = _snap_round(w_f, div), _snap_round(h_f, div)
    w, h = _nudge_into_area_window(w, h, div, SEEDANCE_VID_AREA_MIN, SEEDANCE_VID_AREA_MAX)
    return w, h, crop, notes


def plan_resize(
    mode: str, in_h: int, in_w: int, gen_w: int, gen_h: int, preservation: str, divisor: int
) -> ResizePlan:
    """Single entry point: plan the output geometry for any mode."""
    if in_h <= 0 or in_w <= 0:
        raise ValueError(f"[NV_SmartResize] invalid input dims {in_w}x{in_h}")
    if gen_w <= 0 or gen_h <= 0:
        raise ValueError(f"[NV_SmartResize] invalid generation dims {gen_w}x{gen_h}")

    notes: List[str] = []
    if mode == "wan_closest":
        w, h, crop = wan_closest_dims(in_h, in_w, gen_w, gen_h, preservation)
    elif mode == "custom_area":
        w, h, crop = custom_area_dims(in_h, in_w, gen_w, gen_h, preservation, divisor)
    elif mode == "seedance_image":
        w, h, crop, notes = seedance_image_dims(in_h, in_w, gen_w, gen_h, preservation, divisor)
    elif mode == "seedance_video":
        w, h, crop, notes = seedance_video_dims(in_h, in_w, gen_w, gen_h, preservation, divisor)
    else:
        raise ValueError(f"[NV_SmartResize] unknown mode {mode!r} (want one of {MODES})")

    changed = (w != in_w) or (h != in_h)
    if not changed:
        notes = list(notes) + ["already compliant — passthrough, no resample"]
    return ResizePlan(width=w, height=h, crop=crop, changed=changed, notes=tuple(notes))


def chunk_bounds(total: int, chunk: int) -> List[Tuple[int, int]]:
    """[(start, end), ...] frame windows; chunk<=0 means one window for everything."""
    if total <= 0:
        return []
    if chunk <= 0 or chunk >= total:
        return [(0, total)]
    return [(s, min(s + chunk, total)) for s in range(0, total, chunk)]
