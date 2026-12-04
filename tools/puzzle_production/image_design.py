"""Closed data-only image design contract shared by request and image ingress."""
import re

from .contract import InvalidInput, exact_keys, integer

MAX_AXIS = 8192
MAX_VARIANTS = 8
ID = re.compile(r"[a-z][a-z0-9_-]{0,31}\Z")
RGB = re.compile(r"#[0-9a-fA-F]{6}\Z")


def rgb(value: object) -> tuple[int, int, int]:
    if not isinstance(value, str) or not RGB.fullmatch(value):
        raise InvalidInput("RGB must be #rrggbb")
    return tuple(int(value[i:i + 2], 16) for i in (1, 3, 5))


def validate_design(value: object) -> dict:
    d = exact_keys(value, {"format", "source_id", "origin", "rights", "briefing",
                           "working_mode", "width", "height", "crop", "fit",
                           "background", "alpha_below", "mode", "palette", "variants"})
    if d["format"] != "picross-image-design-v1":
        raise InvalidInput("Unsupported image design version")
    if not isinstance(d["source_id"], str) or not ID.fullmatch(d["source_id"]):
        raise InvalidInput("Invalid source_id")
    for key in ("origin", "rights", "briefing"):
        if not isinstance(d[key], str) or not 1 <= len(d[key]) <= 4096:
            raise InvalidInput(f"{key} requires 1..4096 characters")
    if d["working_mode"] not in ("faithful", "free"):
        raise InvalidInput("working_mode must explicitly be faithful or free")
    integer(d["width"], 1, 100, "width")
    integer(d["height"], 1, 100, "height")
    if d["fit"] not in ("contain", "exact"):
        raise InvalidInput("fit must be contain (letterbox) or exact (matching crop ratio)")
    if not isinstance(d["crop"], list) or len(d["crop"]) != 4:
        raise InvalidInput("crop requires [left, top, right, bottom] in oriented source pixels")
    for coord in d["crop"]:
        integer(coord, 0, MAX_AXIS, "crop coordinate")
    if d["crop"][2] <= d["crop"][0] or d["crop"][3] <= d["crop"][1]:
        raise InvalidInput("crop must have positive dimensions")
    rgb(d["background"])
    integer(d["alpha_below"], 1, 255, "alpha_below")
    if d["mode"] not in ("mono", "color"):
        raise InvalidInput("mode must be mono or color")
    palette = d["palette"]
    if not isinstance(palette, list) or not 1 <= len(palette) <= 8:
        raise InvalidInput("Expected 1..8 foreground colors")
    ids, colors = [], []
    for entry in palette:
        exact_keys(entry, {"id", "rgb"})
        if not isinstance(entry["id"], str) or not ID.fullmatch(entry["id"]) or entry["id"] == "empty":
            raise InvalidInput("Invalid foreground ID")
        ids.append(entry["id"])
        colors.append(rgb(entry["rgb"]))
    if len(set(ids)) != len(ids) or len(set(colors)) != len(colors):
        raise InvalidInput("Duplicate foreground ID/RGB")
    if rgb(d["background"]) in colors:
        raise InvalidInput("Empty/background RGB must differ from each foreground, including light colors")
    if d["mode"] == "mono" and ids != ["ink"]:
        raise InvalidInput("Mono mode requires only foreground ink")
    variants = d["variants"]
    if not isinstance(variants, list) or not 1 <= len(variants) <= MAX_VARIANTS:
        raise InvalidInput(f"Expected 1..{MAX_VARIANTS} variants")
    seen = set()
    for v in variants:
        exact_keys(v, {"id", "method", "threshold"})
        if not isinstance(v["id"], str) or not ID.fullmatch(v["id"]) or v["id"] in seen:
            raise InvalidInput("Invalid/duplicate variant ID")
        seen.add(v["id"])
        if v["method"] not in ("area", "contour"):
            raise InvalidInput("Only area and contour variants are supported")
        integer(v["threshold"], 0, 255, "threshold")
    # Palette input order is not a semantic or tie-breaking distinction.
    return {**d, "palette": sorted(palette, key=lambda e: e["id"])}
