"""What a two-MCP composed image has to produce, graded off the snapshot.

Every line here fails for a different reason, which is the point:

* `app/answer.md`     -- the agent ran at all.
* `filesystem/brief.md` -- Harbor uploaded `environment/` and `ge-stage` moved
  it into the world before the agent started. Absent if a Dockerfile had crept
  into `environment/`.
* `.ge_state/clock/reads.log` and `.ge_state/notes/notes.txt` -- both composed
  servers dispatched over `ge-mcp`, *and* `ge-collect` covered both of their
  state roots. This pair is the composition property: neither directory is named
  anywhere in the base image, and `ge-roots` learned about them from the two
  layers the build added.
"""

import rewardkit as rk

import ge_criteria  # noqa: F401 -- registers the domain criteria

rk.file_contains("app/answer.md", "forty-two")
rk.file_exists("filesystem/brief.md")
rk.file_exists(".ge_state/clock/reads.log")
rk.file_exists(".ge_state/notes/notes.txt")
