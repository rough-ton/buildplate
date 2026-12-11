"""Stand-in models of real components, for fit and interference checks.

    from cadkit import components as K
    print(K.list())                        # what's available
    board = K.heltec_v4()                  # dict of named meshes in the board's own frame
    cell = K.pouch_lipo(36, 67, 12)        # a 3000 mAh-class pouch cell with swell room
    sma = K.sma_bulkhead(panel=2.5)
    placed = K.place(board, translate=(0, 0, 3), rotate_z=180)   # move the whole set

Data lives in components.json next to this file. Values there are either "measured"
(datasheet or a measured board) or "estimate" (a conservative guess): every stand-in
lists which of its pieces are estimates in its "_estimates" entry, so check those before
trusting a tight fit. Envelopes for connector plugs include room to bend the wire.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np

DATA = json.loads((Path(__file__).parent / "components.json").read_text())


def list() -> dict:  # noqa: A001 - mirrors the data file
    return {k: v["name"] for k, v in DATA.items() if not k.startswith("_")}


def _box(size, center):
    import trimesh

    b = trimesh.creation.box(size)
    b.apply_translation(center)
    return b


def place(parts: dict, translate=(0, 0, 0), rotate_z: float = 0.0, rotate_x: float = 0.0) -> dict:
    """A copy of a stand-in set, rotated (degrees, about the origin) then moved."""
    import trimesh

    m = trimesh.transformations.rotation_matrix(np.radians(rotate_x), (1, 0, 0))
    m = trimesh.transformations.rotation_matrix(np.radians(rotate_z), (0, 0, 1)) @ m
    m[:3, 3] = translate
    out = {}
    for k, v in parts.items():
        if k.startswith("_"):
            out[k] = v
            continue
        c = v.copy()
        c.apply_transform(m)
        out[k] = c
    return out


def heltec_v4(plugs: bool = True) -> dict:
    """Heltec WiFi LoRa 32 V4: board, OLED glass, USB-C, buttons and connectors (with
    plug-and-bend envelopes when plugs=True), in the board's frame: origin at the board
    centre on its bottom face, +X away from the USB end, +Z up."""
    d = DATA["heltec_wifi_lora_32_v4"]
    me, es = d["measured"], d["estimate"]
    L, W, T = me["board"]
    parts = {"board": _box((L, W, T), (0, 0, T / 2))}
    gw, gl = es["oled_glass"]
    glass_top = T + me["oled_glass_top_above_pcb"]
    parts["oled"] = _box((gw, gl, glass_top - T), (me["oled_window_offset_x"], 0, (T + glass_top) / 2))
    ux, uy, uz = es["usb_c"]["size"]
    parts["usb_c"] = _box((ux, uy, uz), (-L / 2 + ux / 2 - es["usb_c"]["overhang"], 0, T + uz / 2))
    bx, by, bz = es["button"]
    for i, y in enumerate(me["buttons_y"]):
        parts[f"button_{i + 1}"] = _box((bx, by, bz), (-L / 2 + me["buttons_from_usb_end"], y, T + bz / 2))
    bend = es["plug_bend"]
    for key in ("battery_jst_sh125", "solar_jst", "gnss_8pin", "lora_ipex", "wifi_ipex"):
        c = es[key]
        sx, sy, sz = c["size"]
        z = -sz / 2 if c["side"] == "bottom" else T + sz / 2
        parts[key] = _box((sx, sy, sz), (c["at_x"], c["at_y"], z))
        if plugs:
            # the mating plug plus room to bend its wire, out of the side it faces (or straight out)
            if c.get("plug_faces") == "-x":
                parts[key + "_plug"] = _box((sx + bend, sy, sz), (c["at_x"] - (sx + bend) / 2 - sx / 2, c["at_y"], z))
            else:
                dz = -(sz + bend) / 2 - sz / 2 if c["side"] == "bottom" else (sz + bend) / 2 + sz / 2
                parts[key + "_plug"] = _box((sx, sy, sz + bend), (c["at_x"], c["at_y"], z + dz))
    parts["_estimates"] = sorted(k for k in parts if k not in ("board", "_estimates") and not k.startswith("button"))
    parts["_notes"] = d["notes"]
    return parts


def pouch_lipo(width: float, length: float, thickness: float, leads_side: str = "-y", swell: float | None = None) -> dict:
    """A pouch cell (width x length x thickness, as sold) with room to swell and its
    protection-board strip on the leads side, centred at the origin on Z=0."""
    es = DATA["pouch_lipo"]["estimate"]
    swell = es["swell"] if swell is None else swell
    t = thickness * (1 + swell)
    parts = {"cell": _box((width, length, t), (0, 0, t / 2))}
    strip = es["pcb_strip"]
    if leads_side in ("-y", "+y"):
        s = -1 if leads_side == "-y" else 1
        parts["pcb_strip"] = _box((width * 0.6, strip, thickness * 0.6), (0, s * (length / 2 + strip / 2), thickness * 0.3))
    else:
        s = -1 if leads_side == "-x" else 1
        parts["pcb_strip"] = _box((strip, length * 0.6, thickness * 0.6), (s * (width / 2 + strip / 2), 0, thickness * 0.3))
    parts["_estimates"] = ["pcb_strip", "swell"]
    return parts


def gps_patch() -> dict:
    es = DATA["gps_patch_module"]["estimate"]
    px, py, pz = es["pcb"]
    ax, ay, az = es["patch"]
    return {"pcb": _box((px, py, pz), (0, 0, pz / 2)), "patch": _box((ax, ay, az), (0, 0, pz + az / 2)),
            "connector": _box((5, 4, es["connector_height"]), (0, -py / 2 + 3, -es["connector_height"] / 2)),
            "_estimates": ["pcb", "patch", "connector"]}


def sma_bulkhead(panel: float = 2.0) -> dict:
    """An SMA bulkhead through a wall of the given thickness: the wall's inner face at
    Z=0, outside towards +Z. Includes the hole to cut (hole) and the nut inside."""
    import trimesh

    d = DATA["sma_bulkhead"]
    es = d["estimate"]
    body = trimesh.creation.cylinder(radius=d["measured"]["thread_diameter"] / 2, height=es["length"])
    body.apply_translation((0, 0, es["length"] / 2 - es["nut_thickness"] - 1))
    nut = trimesh.creation.cylinder(radius=es["nut_across_flats"] / np.sqrt(3), height=es["nut_thickness"], sections=6)
    nut.apply_translation((0, 0, -es["nut_thickness"] / 2))
    hole = trimesh.creation.cylinder(radius=es["panel_hole"] / 2, height=panel + 2)
    hole.apply_translation((0, 0, panel / 2))
    return {"body": body, "nut": nut, "hole": hole, "_estimates": ["body", "nut", "hole"], "_notes": d["notes"]}
