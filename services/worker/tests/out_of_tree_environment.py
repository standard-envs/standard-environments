#!/usr/bin/env python3
"""An out-of-tree Harbor environment used only for ticket-106 fixture capture.

Ticket 106 R6a needs one real Harbor run whose *recorded* environment is not
``docker``, because the platform classifies a run's topology from the
identity-pinned ``environment.type`` in its trial lock and nothing else.

Every non-Docker provider Harbor ships with (Daytona, E2B, Modal, EC2, GKE,
Runloop, ...) needs a paid remote credential, and the two locally-backed ones
(``apple-container``, ``singularity``) need host binaries that are not
installed here.  Harbor's own extension seam covers the gap: ``harbor run --env
module:ClassName`` loads a custom :class:`BaseEnvironment`, records
``environment.import_path`` in the trial lock, and leaves ``environment.type``
unset entirely.

Stated plainly, because the fixture is only as honest as its description:

* What this proves.  The captured artifacts are a genuine, unedited Harbor run
  whose trial lock records an out-of-tree environment and no ``docker`` type.
  That is exactly the byte the platform reads, so the classification and
  projection properties R6a pins are exercised on the real input.
* What this does not prove.  It says nothing about how any particular
  non-Docker provider behaves at runtime, because the backend here *is*
  Harbor's Docker environment -- only the declared identity differs.  A
  provider-specific runtime proof is A1c's problem, not R6a's.

Nothing here is production code.  It is never imported by ``ge_core``, never
copied into a job, and only ever reached through the recorded capture command.
"""

from __future__ import annotations

from harbor.environments.docker.docker import DockerEnvironment

ENVIRONMENT_TYPE = "ge-out-of-tree"


class OutOfTreeEnvironment(DockerEnvironment):
    """A custom environment Harbor cannot record as the built-in ``docker`` type.

    The single override is the reported type.  ``BaseEnvironment.type()``
    returns ``str`` precisely so out-of-tree environments can name themselves
    without touching the ``EnvironmentType`` enum, and Harbor reaches this class
    only through ``environment.import_path``, which forces ``environment.type``
    to stay unset in the lock.
    """

    @staticmethod
    def type() -> str:
        return ENVIRONMENT_TYPE
