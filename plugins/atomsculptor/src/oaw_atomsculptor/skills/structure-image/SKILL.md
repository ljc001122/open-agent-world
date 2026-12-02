---
name: structure_image
description: Render a PNG image of an atomic structure (rotation, DPI controllable) using ASE + matplotlib.
when_to_use: Use to write a PNG file of a Sandbox structure when an image artifact is requested. For the live open Structure workspace, use the authorized observe_atom_structure capability instead.
entry: scripts/structure_image.py
---

# Structure Image

This script renders a Sandbox file; it does not capture the live OAW Structure
workspace and does not update an Atom Structure card. Read the Skill from an
authorized card and run `scripts/structure_image.py` with `run_skill_script`
and an independently authorized Sandbox. When the user asks to receive the
image, publish the PNG with the available, authorized Artifact tool and attach
the ready version and manifest path in the current Conversation if the
messaging capability is available. Check its attachment receipt. If either
capability is unavailable, return the published reference or the saved Sandbox
path and identify the delivery step still pending.

```bash
python3 scripts/structure_image.py generate_structure_image \
  --folder . --file-name slab.extxyz \
  --output-image-name slab.png \
  --rotation '10x,20y,30z' --dpi 150
```
