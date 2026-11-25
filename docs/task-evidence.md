# Repository task evidence

Large task tool output and child reports are untrusted evidence. The task gives
an opaque `evidence_ref`, a bounded preview, the content SHA-256 and the byte
length when the underlying bounded artifact is available. A failed capture is
reported as unavailable. References belong to the task that issued them and
are not file paths or grants to access arbitrary files.

Use `read_evidence` with `ref`, a zero-based byte `offset`, and `length` from
1 through 4096. Responses report the next byte offset. Text is decoded as
UTF-8 with replacement; ranges splitting a multi-byte character need not
reconstruct the original text exactly. Every requested byte is charged to a
single task-wide read allowance of `output_bytes`, including unsuccessful
reads after a valid reference is selected. The underlying source is checked
against its recorded size and SHA-256 before any content is returned.

The main Agent can read its own retained tool output and child evidence. A
child can read only references it received from its own snapshot, and cannot
use another child’s or the main Agent’s references. A child that cannot read
under the configured policy cannot use evidence retrieval to bypass it. Child
snapshot references carry the snapshot version and become unavailable when
that snapshot is cleaned up. Reading an old snapshot does not verify current
workspace content or replace the `verify_evidence` requirement before writes.

Shell capture remains in the existing workspace storage quota; child reports
remain in the shared session storage quota. No second full copy is created for
retrieval. Runtime workspace and snapshot references expire on task cleanup;
permitted exported logs and child reports remain in the selected artifact
directory when export succeeds. The task result records references, ownership,
version, and post-cleanup availability; read or export failures are explicit.
