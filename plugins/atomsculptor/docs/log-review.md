# Report Agent

Report Agent turns native OAW records into a simple sequence for a later article:

**Structure → brief decision summary + actual operation/result → Structure → …**

The card uses OAW's native Agent runtime, model selection, private Skill toolbox,
Run export and Sandbox Python. It does not run the modelling Planner/Builder team.

## Use

1. Select a model on Report Agent. Connect **Read run history** to the source Agent.
2. Connect an output Sandbox with **Execute + Start/Stop**, or **Execute** if it is
   running. Also grant access to the source Sandbox to collect its saved files;
   one Sandbox can serve both purposes. Skills are equipped internally.
3. Connect Report Agent to the Conversation with **Participate** for ZIP delivery.
4. Ask: “整理最新任务，按结构→简短思考摘要与操作→结构展示，保留结构文件和图片，导出文章用数据。”

The Agent exports the native task, inspects key operations, then builds the report.
A brief decision summary uses only retained evidence and labels inference or unknown
motivation. It need not explain every read or rewrite a full manifest. Missing data
is reported without repeated rebuilds. An explicitly supplied archive also works.

## Outputs

- `index.html` / `report.css`: only saved structure images and a short thought/action
  transition between them. Unchanged validation/import does not have a separate
  visible node. Candidates stay together; clicking a caption downloads its structure.
- `records.html`: complete operation details, results, source identities, warnings
  and the full timeline. These records stay separate from the minimal main report.
- `结构演变.md`: the same sequence with images and original-file links for editing.
- `flowchart.svg` / `flowchart.mmd`: sequence diagram and Mermaid source. SVG
  embeds every available preview so it can be taken out of the report folder;
  its text remains editable. Multiple candidates share one level.
- `trajectory.csv` / `trajectory.json`: ordered structure/action data for article
  figures and tables: decision summary, operation, result, original file, preview,
  available atom count/composition/cell/PBC, provenance and native record identity.
  Candidates from one operation share an order value; they are not serial changes.
- `structures/` and `previews/`: retained structure bytes and saved-file renders.
- `attachments/`: referenced scripts, measurements and other data, copied as evidence.
- `raw/`, `sandbox files/`, `review.json`, `操作说明.md`: complete source records and
  detailed operation facts, kept available without crowding the main sequence.
- `review.zip`: the report, data, structures, images and evidence together.

Use `inspect_batch` → `build_batch` for single and multiple task reports. The
inspection's `--view evidence` page includes source or patch references,
before/after geometry and observations. Use its cursor for the next page.
The returned `evidence_file` reuses the computed transitions across pages.
Pass the returned `archive_index` on subsequent pages and to `build_batch`.
Indexed notes are keyed by task label and contain `steps` and optional `summary`.
For partial builds, pass `resume_from` from the returned batch directory and a fresh
`batch_folder` with corrected notes for the failed labels. Completed task ZIPs are
reused; the new batch ZIP includes them alongside any newly built reports.
Use `read_review_step` for a specific missing fact. Cite each described operation
and use `basis=unknown` when the reason cannot be established. Missing or unreadable
versions and remaining operations are documented in the native ledger. Legacy single-report tools are
available for offline evidence exports.
The batch `reports.zip` includes the individual ZIPs and an index with their
Run IDs. The authorized source session title appears in the report and batch
filename when available. Existing manifest and incremental-note calls still work.

For Conversation delivery, publish the finished ZIP and attach the ready
version's exact ZIP path with `send_conversation_message`. The returned message
with its attachment confirms delivery.

## Provenance and access

Only native task_id or explicit continuation_run_id links group attempts. Similar
prompts do not merge independent runs. An active latest Run is reported rather than
silently replaced with an older one. Read run history belongs to Report Agent;
source and destination Sandbox permissions are checked independently.

Exports use the existing indexed native layout and chunk transfers. Workspace-bound
Runs contribute assigned directories and explicitly read shared inputs. Older
unpartitioned runs retain a labelled full-workspace snapshot. Export/report paths
are relative to Report Agent's assigned workspace, claimed before writing.

A preserved execution-time version is historical. A file collected later is a
collection_snapshot. Snapshot lookup uses the native command's Sandbox and working
directory, or the unambiguous historical workspace binding. A same-named file in
another Sandbox cannot fill a missing step. Lost versions are missing: a final file
at the same path is not reused as an earlier geometry. Rendered images are file previews, not historical
UI screenshots. Archived code is never executed and missing structures are not
regenerated. Validation or import alone does not create another geometry frame;
sequence arrows do not prove a dependency. Unknown usage stays unknown.

The modelling I/O helpers and built-in writing Skills stage each structure
save for OAW's private Artifact journal. The Run export links exact file
versions to their Sandbox command, including saves before a failed validation.
The review uses that version first. Valid saved frames share a viewport.
An invalid frame stays in the ledger with its original file and preview warning.
`preview_status` records image coverage independently of `explanation_status`.
Version discovery uses the persistent Artifact journal, including when recent
command history has rotated. A command known only from its saved output retains
an unknown exit status. Explicit HOST input receipts can link a producer step to
a consumer in `review.json`; these links are distinct from sequence arrows and
never infer exact consumed bytes from a filename. If no consumed version identity
was recorded, that limit remains explicit in the input receipt.

Consecutive versions with the same ordered species, PBC, cell and coordinates
share a frame, including format-only conversions. Distinct saved versions remain
in the ledger. Comparisons use a 1e-7 Å absolute tolerance for stored coordinates
and cell vectors. Data attachments and structure references without a bound
version are reported separately from missing structure outputs.
For custom scripts, use `write_extxyz` or `write_structure` to retain each
save. The historical files are available to Report through its Run-history
and Sandbox permissions. Earlier files can be rendered when independently
preserved; a missing version is a short note in the figure.

Skill version 0.3.9 provides this sequence. New cards receive it; existing
editable private toolboxes and saved Agent instructions are preserved. To adopt the
new version, create a new Report Agent or explicitly update its instruction/toolbox.
The native default run_execution_deadline_seconds=0 disables a total Run deadline;
Stop and native stream-health checks remain active.

## Design references

- [ASE trajectories](https://wiki.fysik.dtu.dk/ase/ase/io/trajectory.html): retain a
  sequence of saved structures rather than reconstructing past configurations.
- [AiiDA provenance](https://aiida.readthedocs.io/projects/aiida-core/en/stable/topics/provenance/concepts.html):
  distinguish structure data from the operation acting on it; use native OAW records.
- [OVITO export](https://www.ovito.org/manual/usage/export.html): keep per-frame
  structure files and export available metadata in tabular form.
- [Chemiscope (JOSS)](https://doi.org/10.21105/joss.02117) and its
  [viewer-grid code](https://github.com/lab-cosmo/chemiscope/blob/main/src/structure/grid.ts):
  keep structures prominent, group comparison views and offer an image export.
- [NGLview (Bioinformatics)](https://doi.org/10.1093/bioinformatics/btx789) and its
  [image-export code](https://github.com/nglviewer/nglview/blob/master/nglview/widget.py):
  use a clean molecular figure and high-resolution saved images. Report still
  renders saved data with the existing ASE/Matplotlib Skill at 300 dpi; it does
  not introduce NGLview or a browser rendering dependency. Its SVG combines
  vector labels with embedded raster previews, not all-vector atom geometry.

These references inform the presentation only. No additional platform, database,
AiiDA/OVITO dependency or scientific computation is introduced.


## Evidence for the brief scientific account

Transition pages include the submitted question/rewrite reason/previous assessment
beside the code or edits and the linked decision's head and tail. Prefer these
operation-specific facts to the response's protocol-repair preamble. Compact entries
return read_requests: model records use native view; geometry changes use transition
view. A mistaken view returns the precise native read correction. An explicit action
reason can support its own cited explanation; a separate model record is not required.

Command exit, measurement parsing and scientific checks are distinct fields. Parser
errors never become physical observations. Coordinate differences without stable
atom correspondence are named saved-row differences, not atom motion. When retained
history exists, current snapshots remain in records instead of entering historical
arrows. records_only_reason distinguishes an unavailable historical structure from
no recorded structure save. All source records remain accessible.

Main thought/action text describes the scientific reason, actual change and result;
UUIDs, filenames, script versions and tool-step IDs belong in records. A quoted model
claim is not verified scientific data. The native attachment delivery remains unchanged.
