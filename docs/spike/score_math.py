from rewardkit.models import Binary, Likert, Numeric, Score
from rewardkit.reward import aggregate_scores

print("== normalization ==")
print("binary 'yes'      ->", Binary().normalize("yes"))
print("binary 'no'       ->", Binary().normalize("no"))
print("binary 'maybe'    ->", Binary().normalize("maybe"))
print("likert5 raw=1     ->", Likert(points=5).normalize(1))
print("likert5 raw=3     ->", Likert(points=5).normalize(3))
print("likert5 raw=5     ->", Likert(points=5).normalize(5))
print("likert7 raw=4     ->", round(Likert(points=7).normalize(4), 4))
print("numeric0-100 r=40 ->", Numeric(min=0, max=100).normalize(40))
print("numeric clamp 150 ->", Numeric(min=0, max=100).normalize(150))


def S(v, w=1.0, opt=False):
    return Score(name="c", value=v, raw=v, weight=w, optional=opt)


print("\n== aggregation ==")
cases = {
    "weighted_mean w=3/1 (1.0,0.0)": (
        aggregate_scores([S(1.0, 3.0), S(0.0, 1.0)], "weighted_mean")
    ),
    "all_pass (1.0,0.2)": (aggregate_scores([S(1.0), S(0.2)], "all_pass")),
    "all_pass (1.0,0.0)": (aggregate_scores([S(1.0), S(0.0)], "all_pass")),
    "any_pass (0.0,0.1)": (aggregate_scores([S(0.0), S(0.1)], "any_pass")),
    "threshold@0.7 mean=0.75": (aggregate_scores([S(1.0), S(0.5)], "threshold", 0.7)),
    "threshold@0.7 mean=0.6": (aggregate_scores([S(1.0), S(0.2)], "threshold", 0.7)),
    "required_pass req ok, opt fail": (
        aggregate_scores([S(1.0), S(0.0, opt=True)], "required_pass")
    ),
    "required_pass req fail": (
        aggregate_scores([S(0.0), S(1.0, opt=True)], "required_pass")
    ),
}
for k, v in cases.items():
    print(f"{k:34s} -> {v}")
