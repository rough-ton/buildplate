# cadkit

CAD helpers for editing existing models. Import in Python in your working folder:
`import cadkit` works as is, and so do `from cadkit import mesh, project3mf, ...`.
Everything is in millimetres, uses trimesh meshes, and runs headless. Read a module's
docstring (`python3 -c "import cadkit.mesh as m; help(m)"`) for details.

| Module | Use it to |
|---|---|
| `project3mf` | Open a 3MF project (Bambu, Orca, Prusa), list its parts, replace part meshes, and save it back with plates, colours, extruders, settings and attribution intact |
| `mesh` | Edit solids: `stretch` (lengthen without distorting features), `constant_ranges` (where it's safe to stretch), `recut` (move a hole or window), `fill_footprint` (close pockets), `union` / `difference` / `intersection`, primitives (`box`, `rounded_rect_prism`, `stadium_prism`, `chamfered_opening`, `teardrop_tunnel`), `section` / `section_shapely`, `report` and `clean` |
| `assembly` | Put parts exported in their own frames back together: `holes` in a section, `match_holes` between parts, `stack` until touching, `interference` |
| `check` | Fit checks: `interference`, `wall_thickness`, `fasteners` (screw columns, edge distance, screw lengths that fit) |
| `route` | `route_cable`: does a cable of a given diameter fit between two points inside the assembly, how long must it be, where is it tightest |
| `render` | Review pictures: `view`, `sheet` (iso, front, right, top), `section_image` with stand-ins and a cable path. Save as PNG and look at them |
| `components` | Stand-ins for real parts: `heltec_v4`, `pouch_lipo`, `gps_patch`, `sma_bulkhead`, and `place` to position them. Each lists its estimated values in `_estimates` |

## Remixing a 3MF project

```python
from cadkit import project3mf, mesh as M, check as C, render as V, components as K

proj = project3mf.load("attachments/case.3mf")
print(proj.summary())                          # parts, plates, designer and license

bottom = proj.part("Bottom")
m = bottom.mesh()                              # in the part's own frame
print(M.constant_ranges(m, "x"))               # where the cross-section is constant
m = M.stretch(m, "x", plane=5.0, delta=13.0)   # 13 mm longer
m = M.recut(m, lo=(-8, -14, 3), hi=(8, -12, 9), offset=(0, 0, 4))   # move a window up 4 mm
print(M.report(m))                             # watertight, one body, no bad edges?

board = K.place(K.heltec_v4(), translate=(0, 0, 2))
print(C.interference({"bottom": m, **{k: v for k, v in board.items() if not k.startswith("_")}}))
V.sheet({"bottom": m}).save("review.png")      # then look at review.png

proj.save("out/case.3mf", replace={bottom.object_id: m}, metadata={"Title": "Case for Heltec V4"}, bed=(256, 256))
```

Then `check_design(model_file="out/case.3mf")` and `submit_design(model_file="out/case.3mf", recipe_file="remix.py", ...)`.

## Rules that save time

- Put the whole edit in a script (for example `remix.py`) with the values someone might
  change (battery size, lengths, offsets) as constants at the top, and re-run it after
  each change. Submit it as `recipe_file`, so a follow-up can re-run it with new values.
- Stretch only inside a `constant_ranges` range, or the inserted slab won't match the
  part's chamfers and bosses.
- Part meshes in a 3MF are in their own frames. To check how parts fit together, place
  them first (`proj.item_meshes(item)` gives them as placed on the plate; an assembly
  usually needs `assembly.stack` and `match_holes` to rebuild).
- Write polygons counter-clockwise (`mesh.ccw`); a clockwise outline gives an empty
  solid without an error.
- Pass stand-in components to `route_cable` along with the parts, so the cable goes
  around them.
- `project3mf.save` keeps the designer and license metadata. Keep them: a remix of a
  CC BY or BY-NC-SA model must keep its attribution.
