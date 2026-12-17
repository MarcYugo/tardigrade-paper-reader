#!/usr/bin/env python
"""Convert the tardigrade logo PNG into editable SVG paths with a transparent background."""

from __future__ import annotations

import argparse
import os
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

import cv2
import numpy as np
import vtracer
from PIL import Image


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_INPUT = PROJECT_ROOT / "frontend" / "logo" / "tardigrade3.png"
SVG_NAMESPACE = "{http://www.w3.org/2000/svg}"


def remove_edge_background(image: Image.Image, threshold: int) -> Image.Image:
    rgba = np.asarray(image.convert("RGBA")).copy()
    rgb = rgba[:, :, :3]

    # The source page is mostly an off-white background. Removing all near-white
    # pixels makes enclosed white areas transparent too, which is preferable for
    # this logo because VTracer should represent those areas as canvas cutouts.
    near_white = np.all(rgb >= threshold, axis=2)

    # Remove the source's bottom-right watermark regardless of its antialiasing.
    # This is intentionally outside the logo's actual wire bounds in the supplied
    # asset; keep this region separate from the general near-white mask so changing
    # the threshold does not alter logo geometry.
    height, width = rgba.shape[:2]
    watermark = np.zeros((height, width), dtype=bool)
    watermark[int(height * 0.88) :, int(width * 0.70) :] = True

    rgba[near_white | watermark, 3] = 0

    # Drop isolated alpha fragments left around antialiased edges. Small connected
    # foreground components are usually tracing noise rather than logo details.
    alpha = rgba[:, :, 3]
    foreground = (alpha > 127).astype(np.uint8)
    count, labels, stats, _ = cv2.connectedComponentsWithStats(foreground, 8)
    keep = np.zeros(count, dtype=bool)
    # Scale with the source while retaining meaningful long/thin logo wires.
    minimum_area = max(24, int(height * width * 0.00003))
    keep[stats[:, cv2.CC_STAT_AREA] >= minimum_area] = True
    keep[0] = False
    rgba[:, :, 3] = np.where(keep[labels], alpha, 0).astype(np.uint8)

    return Image.fromarray(rgba)


def vectorize(input_path: Path, output_path: Path, threshold: int) -> int:
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="tardigrade-vector-") as temp_dir:
        temp_path = Path(temp_dir)
        transparent_png = temp_path / "transparent.png"
        temporary_svg = temp_path / "vector.svg"

        with Image.open(input_path) as source:
            remove_edge_background(source, threshold).save(transparent_png)

        vtracer.convert_image_to_svg_py(
            str(transparent_png),
            str(temporary_svg),
            colormode="binary",
            hierarchical="stacked",
            mode="polygon",
            filter_speckle=20,
            color_precision=6,
            layer_difference=16,
            corner_threshold=60,
            length_threshold=4.0,
            max_iterations=10,
            splice_threshold=45,
            path_precision=2,
        )

        root = ET.parse(temporary_svg).getroot()
        path_count = sum(1 for element in root.iter() if element.tag == f"{SVG_NAMESPACE}path")
        if path_count == 0:
            raise RuntimeError("Vectorizer produced an SVG with no editable paths.")
        if any(element.tag == f"{SVG_NAMESPACE}image" for element in root.iter()):
            raise RuntimeError("Vectorizer output unexpectedly contains a raster image.")

        os.replace(temporary_svg, output_path)

    return path_count


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=DEFAULT_INPUT)
    parser.add_argument(
        "--output",
        type=Path,
        help="Output SVG path (defaults to the input path with an .svg extension).",
    )
    parser.add_argument(
        "--background-threshold",
        type=int,
        default=242,
        help="Minimum RGB channel value treated as removable edge-connected background.",
    )
    args = parser.parse_args()

    if not 0 <= args.background_threshold <= 255:
        parser.error("--background-threshold must be between 0 and 255.")
    if not args.input.is_file():
        parser.error(f"Input image does not exist: {args.input}")

    output_path = args.output or args.input.with_suffix(".svg")
    path_count = vectorize(args.input, output_path, args.background_threshold)
    print(f"Created {output_path} with {path_count:,} editable paths and transparent background.")


if __name__ == "__main__":
    main()
