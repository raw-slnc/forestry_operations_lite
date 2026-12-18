"""CS Valley: the CS Map with only its valleys kept.

The same method as the CS Valley of Quick Landscape Analysis Explorer
(terrain/sources/cs_valley.py, same author), with its lower gate only.
The valleys are picked by the CS Map's own colours, as one reads them in
it: where its valley blue outweighs its ridge red and slope brown.

1. The blueness of each cell of the CS Map: (blue - red) / 255, smoothed
   over COLOR_SMOOTH_M.
2. Its weight goes smoothly from 0 at the low to 1 at the high end of
   GATE (the higher the gate, the stronger a valley must be to pass).
3. Cut off sharply the rest looks unnatural, so the rest of the CS Map
   stays faint (BACKGROUND_ALPHA), drawn through to the layers below; the
   smoothing of 1. feathers the edges.
"""

import numpy as np

from .cs_map import _smooth_nan

COLOR_SMOOTH_M = 2.0
GATE = (-0.15, 0.0)  # QLAE の「ゲート低」
BACKGROUND_ALPHA = 0.15


def blueness(rgba, cell_size):
    """The smoothed blueness of each cell of the CS Map (uint8 RGBA)."""
    blue = (rgba[..., 2].astype(np.float64) - rgba[..., 0]) / 255.0
    blue[rgba[..., 3] == 0] = np.nan
    return np.nan_to_num(_smooth_nan(blue, COLOR_SMOOTH_M / cell_size))


def valley_weight(blue, gate=GATE):
    """How much each cell passes the gate ((low, high) blueness), 0-1."""
    low, high = gate
    t = np.clip((blue - low) / (high - low), 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def cs_valley(rgba, cell_size):
    """The CS Valley image (uint8 RGBA) made from a CS Map image."""
    weight = valley_weight(blueness(rgba, cell_size))
    alpha = BACKGROUND_ALPHA + (1.0 - BACKGROUND_ALPHA) * weight
    image = rgba.copy()
    image[..., 3] = np.where(
        rgba[..., 3] > 0, np.clip(alpha * 255.0, 0, 255), 0).astype(np.uint8)
    return image
