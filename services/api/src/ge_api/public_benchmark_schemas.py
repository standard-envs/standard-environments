"""What a signed-out page may read: every stored public document passes these closed
models, so a new field on an app read cannot reach the public site by accident."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict


class _Closed(BaseModel):
    """A public document's shape: an unknown field is an error, never dropped."""

    model_config = ConfigDict(extra="forbid")


class PublicLeaderboardRow(_Closed):
    """One leaderboard row as the page shows it, at its default position."""

    rank: int | None
    model: str
    harness: str
    reasoning: str
    mean_score: float | None
    rounds: int
    covered_tasks: int
    task_count: int
    tokens_per_round: float | None
    input_tokens_per_round: float | None
    cached_tokens_per_round: float | None
    output_tokens_per_round: float | None
    completion_seconds_per_round: float | None
    cost_per_round: float | None
    cost_estimated: bool
    pass_at_1: float | None
    unfinished: bool


class PublicLeaderboard(_Closed):
    """The benchmark's name and leaderboard; `orders` maps `<column>:asc|desc` to row
    positions, so the page sorts by choosing a list."""

    name: str
    task_count: int
    rows: list[PublicLeaderboardRow]
    orders: dict[str, list[int]]


class PublicAnalysisTerm(_Closed):
    """A domain or capability as the registry words it."""

    label: str
    definition: str


class PublicAnalysisTerms(_Closed):
    """Each listed key's wording, one map per axis, since the registry keeps a key
    unique only within its axis."""

    domain: dict[str, PublicAnalysisTerm]
    capability: dict[str, PublicAnalysisTerm]


class PublicAnalysisMean(_Closed):
    """One model's mean reward over a pair or sector and `scored`, the leaderboard's
    `covered_tasks` there: tasks with a rewarded attempt; a failed one is ungraded."""

    mean: float
    scored: int


class PublicAnalysisSector(_Closed):
    """A domain or capability, the tasks whose primary term it is, whether it is thin
    (under five, shown unranked) and each model's mean in models order; null if none."""

    key: str
    tasks: int
    thin: bool
    means: list[PublicAnalysisMean | None]


class PublicAnalysisPair(_Closed):
    """A domain and capability of five or more tasks, with each model's mean in the
    order of `PublicAnalysis.models`; null where that model ran none."""

    domain: str
    capability: str
    tasks: int
    means: list[PublicAnalysisMean | None]


class PublicAnalysisModel(_Closed):
    """A model the means are listed for, named as the leaderboard names it; a held
    part can list other rows than the live leaderboard, so never join by position."""

    model: str
    harness: str
    reasoning: str
    unfinished: bool


class PublicAnalysis(_Closed):
    """The stranger's sector figures; `terms` words each key as the registry does."""

    terms: PublicAnalysisTerms
    domains: list[PublicAnalysisSector]
    capabilities: list[PublicAnalysisSector]
    unlabelled: int
    pairs: list[PublicAnalysisPair]
    models: list[PublicAnalysisModel]


class PublicMeasure(_Closed):
    """One measure of a group by the registry's aggregate over its task means, recorded
    on `tasks` tasks; with none recorded, every figure is null and `tasks` is 0."""

    key: str
    value: float | None
    tasks: int
    median: float | None


class PublicRound(_Closed):
    """One round's usage of a key: the group's task means summed over `tasks` tasks."""

    key: str
    total: float
    tasks: int


class PublicMeasureRow(PublicAnalysisModel):
    """A leaderboard row by its stable public `group` key, with the tasks it was scored
    on; a held part can list other rows than the live one, so join by `group`."""

    group: str
    scored: int
    measures: list[PublicMeasure]
    rounds: list[PublicRound]


class PublicMeasures(_Closed):
    """The stranger's figures behind the app's Ranked, Per round, Reward against cost
    and wall time cards, one entry per leaderboard row."""

    rows: list[PublicMeasureRow]


class PublicTaskMeans(_Closed):
    """One member task, by the `org` and `name` its Tasks row shows: its mean per group
    over `n` trials, indexed as the part's `groups`; null on 0 where none ran it."""

    org: str
    name: str
    means: list[float | None]
    n: list[int]


class PublicByTask(_Closed):
    """One measure's task means behind the By task card; `groups` are the public keys
    the `measures` rows carry, so a figure joins by key, never by part order."""

    groups: list[str]
    tasks: list[PublicTaskMeans]


class PublicCard(_Closed):
    """One benchmark in the public list."""

    name: str
    owner: str | None
    task_count: int


class PublicTask(_Closed):
    """One member of the task list as the page shows it."""

    ordinal: int
    org: str
    name: str
    version: int
    title: str
    benchmark: str | None
    domain: str | None
    capability: str | None
    graded_trials: int
    #: The keys the Analysis ring counts the task's family under: its newest member
    #: version's primary domain and capability, or null.
    domain_key: str | None
    capability_key: str | None


class PublicTaskChunk(_Closed):
    """A run of members in saved order."""

    tasks: list[PublicTask]


class PublicRun(_Closed):
    """One graded-run row as the page shows it, under its member's ordinal; tokens and
    cost are finished text because their wording carries how much was recorded."""

    ordinal: int
    ran_at: datetime | None
    version: int | None
    elapsed_seconds: float | None
    #: A row of several runs, whose Run elapsed cell counts rounds instead.
    grouped: bool
    model: str
    harness: str
    reasoning: str
    best_grade: float | None
    pass_at_k: dict[str, float]
    trials: int
    tokens: str
    cost: str


class PublicRunChunk(_Closed):
    """The graded runs of one chunk of members."""

    runs: list[PublicRun]
