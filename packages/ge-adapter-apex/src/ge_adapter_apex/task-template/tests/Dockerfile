# Verifier image. Under `[verifier] environment_mode = "separate"` Harbor builds
# this image from the task's tests/ directory and does NOT upload tests at run
# time — the image must ship /tests/test.sh itself.
#
# Dependencies and the dimension-level judge failure boundary are baked into
# the versioned platform verifier image. Resolving RewardKit independently
# here would bypass both the pin and the hardening in ge-rewardkit.
FROM ge-verifier:0.4.5

COPY . /tests/
RUN chmod +x /tests/test.sh

WORKDIR /app
