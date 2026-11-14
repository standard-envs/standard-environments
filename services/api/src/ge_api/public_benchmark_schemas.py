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


class PublicAnalysisDomain(_Closed):
    """One domain and the tasks whose primary domain it is."""

    key: str
    tasks: int


class PublicAnalysisMean(_Closed):
    """One model's mean reward over a pair and `scored`, how many of the pair's tasks it
    has a reward for; a task it ran and only failed counts as unscored."""

    mean: float
    scored: int


class PublicAnalysisPair(_Closed):
    """A domain and capability of five or more tasks, with each model's mean in the
    order of `PublicAnalysis.models`; null where that model ran none."""

    domain: str
    capability: str
    tasks: int
    means: list[PublicAnalysisMean | None]


class PublicAnalysisModel(_Closed):
    """A model as the leaderboard names it, so a mean finds its row."""

    model: str
    harness: str
    reasoning: str
    unfinished: bool


class PublicAnalysis(_Closed):
    """The stranger's sector figures; `terms` words each key as the registry does."""

    terms: dict[str, PublicAnalysisTerm]
    domains: list[PublicAnalysisDomain]
    unlabelled: int
    pairs: list[PublicAnalysisPair]
    models: list[PublicAnalysisModel]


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
