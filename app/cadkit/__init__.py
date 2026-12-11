"""cadkit: CAD helpers for Buildplate's design agent (issue #48).

The agent imports this in its sandbox (`import cadkit`) to open and edit existing
models instead of starting over; Buildplate's server uses the same code to validate and
store what the agent submits. It depends only on numpy, scipy, trimesh, manifold3d,
shapely, lxml and Pillow, never on the rest of the app, so it works inside the sandbox.

See README.md in this folder for what each module does.
"""

__all__ = ["assembly", "check", "components", "mesh", "project3mf", "render", "route"]
