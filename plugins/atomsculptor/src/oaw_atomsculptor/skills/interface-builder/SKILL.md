---
name: interface_builder
description: Build a coherent lattice-matched interface between two bulk structures using the pymatgen ZSL algorithm.
when_to_use: Use to create a strain-matched film/substrate interface from two bulk crystals. Consult the `interface_building` Skill when tolerances, gap, termination, or candidate selection need a design decision.
entry: scripts/interface_builder.py
---

# Interface Builder

Read this Skill from a connected OAW Skill card, then run its bundled script
with `run_skill_script` in an independently authorized Sandbox. The commands
below illustrate CLI arguments, not a host-side `build_interface` tool. The
script writes candidate files; use a fresh Atom Structure revision and
`record_interface_candidates` for a structured candidate workflow. A request
for a candidate list can end with the registered drafts. If the request asks
for a final Structure and delegates selection, apply its criteria and record
the selected candidate and reason. Registration stores an unverified draft.
Before importing the selected file, use the validation and file bridge in
`structure_inspect` for that exact file. Geometry/strain metadata alone do
not establish physical stability; use task-specific checks and explicit physics.

```bash
python3 scripts/interface_builder.py build_interface \
  --structure-1 Fe.extxyz --structure-2 SiO2.extxyz \
  --miller-1 '[1,0,0]' --miller-2 '[0,0,1]' \
  --gap 2.5 --thickness-1 4 --thickness-2 4 \
  --max-interfaces 3 \
  --max-area 400 --max-length-tol 0.03 --max-angle-tol 0.01 \
  --output-file-name Fe-SiO2_interface.extxyz
```

For dissimilar lattices try relaxed tolerances: `--max-length-tol 0.15
--max-angle-tol 0.1`. If the lowest-strain match still breaks structural
units (PS4 tetrahedra, dimers, …), build the slab manually with
`surface_builder` and stack — see the `interface_building` skill.
