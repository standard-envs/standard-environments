# Harbor builds the verifier container from tests/ as the build context.
# Basing it on the platform verifier image means rewardkit, ge-criteria,
# and every grading dependency are already present, so verification runs
# with zero network installs (SPEC D13 / 5.2a).
#
# Pin the tag. A task graded by :latest is a task whose grade cannot be
# reproduced once the image moves.
FROM ge-verifier:0.4.4
COPY . /tests
