"""How raw readings become model inputs. Used by the converter AND by the live observation.

Keeping these in one place is what makes training data and run-time observations identical:
units, joint order, image rotation and tactile ordering are decided here and nowhere else.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import cv2
import numpy as np

from tactile_rec.streams.specs import HAND_JOINTS
from tactile_rec.tactile import to_newtons

KEY_STATE = "observation.state"
KEY_ACTION = "action"
KEY_TACTILE = "observation.tactile.resultant"
KEY_TACTILE_DIST = "observation.tactile.distributed"
KEY_TACTILE_HR = "observation.tactile.resultant_hr"
KEY_TACTILE_DIST_HR = "observation.tactile.distributed_hr"
KEY_CURRENT = "observation.hand_current"
KEY_IMAGE = "observation.images."

_ROTATIONS = {
    90: cv2.ROTATE_90_CLOCKWISE,
    180: cv2.ROTATE_180,
    270: cv2.ROTATE_90_COUNTERCLOCKWISE,
}


def joint_vector(arm_rad: np.ndarray, hand_deg: np.ndarray, arm_dof: int) -> np.ndarray:
    """[arm joints (rad), 16 hand joints (rad)] as float32. Works on (D,) or (T, D) inputs.

    The arm values are used as recorded. In the wrist-flip mount joint6 sits near pi/2 in both
    the follower state and the leader command, so state and action stay consistent.
    """
    arm = np.asarray(arm_rad, dtype=np.float64)[..., :arm_dof]
    hand = np.deg2rad(np.asarray(hand_deg, dtype=np.float64))
    return np.concatenate([arm, hand], axis=-1).astype(np.float32)


def joint_names(arm_joints: list[str], arm_dof: int) -> list[str]:
    return list(arm_joints[:arm_dof]) + [f"leap_{name}" for name in HAND_JOINTS]


def tactile_vectors(
    decoded: dict[str, dict[str, np.ndarray]], order: tuple[str, ...]
) -> tuple[np.ndarray, np.ndarray]:
    """Decoded counts -> (resultant, distributed) in newtons, flattened in `order`.

    resultant: (T, len(order) * 3), distributed: (T, total_points * 3).
    Raises KeyError naming the missing place if the hand does not have a sensor in `order`.
    """
    missing = [place for place in order if place not in decoded]
    if missing:
        raise KeyError(f"no tactile sensor recorded for {missing}; recorded: {sorted(decoded)}")
    frames = decoded[order[0]]["resultant"].shape[0]
    resultant = np.concatenate([decoded[p]["resultant"] for p in order], axis=1)
    distributed = np.concatenate(
        [decoded[p]["distributed"].reshape(frames, -1) for p in order], axis=1
    )
    return to_newtons(resultant), to_newtons(distributed)


def tactile_names(order: tuple[str, ...], points: dict[str, int]) -> tuple[list[str], list[str]]:
    axes = ("fx", "fy", "fz")
    resultant = [f"{place}.{axis}" for place in order for axis in axes]
    distributed = [
        f"{place}.{index}.{axis}" for place in order for index in range(points[place])
        for axis in axes
    ]
    return resultant, distributed


_CROP_KEYS = frozenset(("x", "y", "width", "height"))


def normalize_crop(
    crop: Mapping[str, Any] | None,
    height: int | None = None,
    width: int | None = None,
) -> dict[str, int] | None:
    """Validate and copy a post-rotation crop `{x, y, width, height}` (pixels).

    When `height` and `width` (the upright frame dimensions) are given, checks that the crop
    fits inside the frame. Returns None when `crop` is None.
    """
    if crop is None:
        return None
    if not isinstance(crop, Mapping):
        raise ValueError("crop must be a mapping {x, y, width, height}")
    keys = set(crop)
    if keys != _CROP_KEYS:
        raise ValueError(
            f"crop must have keys {sorted(_CROP_KEYS)}, got {sorted(keys)}"
        )
    out: dict[str, int] = {}
    for key in ("x", "y", "width", "height"):
        value = crop[key]
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"crop.{key} must be an integer, got {value!r}")
        out[key] = value
    if out["x"] < 0 or out["y"] < 0:
        raise ValueError(f"crop x and y must be >= 0, got x={out['x']}, y={out['y']}")
    if out["width"] <= 0 or out["height"] <= 0:
        raise ValueError(
            f"crop width and height must be > 0, got {out['width']}x{out['height']}"
        )
    if height is not None and width is not None:
        if out["x"] + out["width"] > width or out["y"] + out["height"] > height:
            raise ValueError(
                f"crop {out['x']}..{out['x'] + out['width']} x "
                f"{out['y']}..{out['y'] + out['height']} exceeds upright frame {width}x{height}"
            )
    return out


def resolve_crop(
    camera: str,
    meta: Mapping[str, Any],
    overrides: Mapping[str, Mapping[str, Any] | None] | None = None,
) -> dict[str, int] | None:
    """Effective post-rotation crop for `camera`: dataset override if present, else stream meta."""
    if overrides is not None and camera in overrides:
        return normalize_crop(overrides[camera])
    return normalize_crop(meta.get("crop"))


def rotate_bgr(image_bgr: np.ndarray, rotation_deg: int) -> np.ndarray:
    """Stored camera frame (BGR, as captured) -> upright BGR.

    rotation_deg is the clockwise rotation that makes the stored frame upright.
    """
    if rotation_deg in _ROTATIONS:
        return cv2.rotate(image_bgr, _ROTATIONS[rotation_deg])
    if rotation_deg != 0:
        raise ValueError(f"rotation_deg must be 0, 90, 180 or 270, got {rotation_deg}")
    return image_bgr


def crop_image(image: np.ndarray, crop: Mapping[str, int] | None) -> np.ndarray:
    """Crop an already-upright image `(H, W, ...)` using `{x, y, width, height}`."""
    if crop is None:
        return image
    norm = normalize_crop(crop, int(image.shape[0]), int(image.shape[1]))
    assert norm is not None
    y, x, h, w = norm["y"], norm["x"], norm["height"], norm["width"]
    return image[y : y + h, x : x + w]


def transform_bgr(
    image_bgr: np.ndarray,
    rotation_deg: int,
    crop: Mapping[str, int] | None = None,
) -> np.ndarray:
    """Stored camera frame (BGR, as captured) -> upright (and optionally cropped) BGR.

    The only place rotation and crop happen: the dataset, the live observation and the UI
    preview all go through here.
    """
    return crop_image(rotate_bgr(image_bgr, rotation_deg), crop)


def orient_image(
    image_bgr: np.ndarray,
    rotation_deg: int,
    crop: Mapping[str, int] | None = None,
) -> np.ndarray:
    """Stored camera frame (BGR, as captured) -> upright (and optionally cropped) RGB."""
    return cv2.cvtColor(transform_bgr(image_bgr, rotation_deg, crop), cv2.COLOR_BGR2RGB)


def oriented_shape(
    height: int,
    width: int,
    rotation_deg: int,
    crop: Mapping[str, int] | None = None,
) -> tuple[int, int, int]:
    upright_h, upright_w = (width, height) if rotation_deg in (90, 270) else (height, width)
    if crop is not None:
        norm = normalize_crop(crop, upright_h, upright_w)
        assert norm is not None
        return (norm["height"], norm["width"], 3)
    return (upright_h, upright_w, 3)
