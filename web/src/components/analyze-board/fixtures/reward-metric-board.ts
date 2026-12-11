import stored from "./stored-board.json";

/** A stored-board fixture with native reward dimensions, independently measured on two tasks. */
export function rewardMetricBoard(dimensions = ["recall", "f1", "precision", "findings", "validator/recall"]) {
  const [a, b] = stored.configurations.map((c) => c.key);
  const samples: { dimension: string; config: string; value: number }[] = [
    { dimension: "recall", config: a, value: 0 },
    { dimension: "recall", config: b, value: 0.75 },
    { dimension: "f1", config: a, value: 0.5 },
    { dimension: "f1", config: b, value: 0.5 },
    { dimension: "precision", config: b, value: 0.8 },
    { dimension: "findings", config: b, value: 5 },
    { dimension: "validator/recall", config: b, value: 0.9 },
  ].filter(({ dimension }) => dimensions.includes(dimension));
  return { ...stored,
    metrics: [...stored.metrics, ...dimensions.map((dimension) => ({
      key: `reward:${dimension}`, label: dimension, unit: "reward", group: "Quality",
      direction: "higher", config_aggregate: "mean", method: `The trial's scored ${dimension} reward.`,
    }))],
    configs: [...stored.configs, ...samples.map(({ dimension, config, value }) => ({
      key: `reward:${dimension}`, config, value, mean: value, median: value, n: 2, attempts: 2,
      lo: value, hi: value, q1: value, q3: value, sd: 0, ci_low: null, ci_high: null,
    }))],
    cells: [...stored.cells, ...samples.flatMap(({ dimension, config, value }) => stored.tasks.slice(0, 2).map(({ task }) => ({
      key: `reward:${dimension}`, config, task, mean: value, lo: value, hi: value, n: 1, sd: null,
    })))],
  };
}
