import json

import rewardkit as rk

rewards = rk.discover("tests", workspace="/app")
for r in sorted(rewards, key=lambda x: x.name):
    j = r.judge
    print(
        f"=== reward name={r.name!r} reward_weight={r.reward_weight} aggregation={r.aggregation} threshold={r.threshold}"
    )
    print(f"    judge_type={type(j).__name__}")
    print(f"    judge_fields={json.dumps(j.model_dump(), default=str)}")
    print(f"    system_prompt_set={r.system_prompt is not None}")
    for c, w in zip(r.criteria, r.weights):
        print(
            f"    - id={c.id!r} name={c.name!r} fmt={type(c.output_format).__name__}{c.output_format.model_dump()} "
            f"weight={w} negate={c.negate} optional={c.optional} files={c.files}"
        )
