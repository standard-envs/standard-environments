import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { type ReactNode, useState } from "react";
import { afterEach, expect, it, vi } from "vitest";

import type { CustomBenchmarkFields, TaxonomyRegistry } from "@/data/custom-benchmarks-client";
import { customBenchmarkKeys } from "@/data/custom-benchmarks-hooks";
import { BENCHMARK_TAXONOMY, WIDE_CAPABILITIES } from "@/data/custom-benchmarks.test-support";

import {
  CustomBenchmarkFieldsEditor,
  CustomBenchmarkForm,
  EMPTY_BENCHMARK_FIELDS,
  benchmarkFieldsReady,
} from "./custom-benchmark-form";

afterEach(() => {
  vi.unstubAllGlobals();
});

const REGISTRY: TaxonomyRegistry = {
  version: "v2",
  axes: [
    {
      axis: "domain",
      maxSelections: 3,
      requiresPrimary: true,
      terms: [{ key: "software", label: "Software", definition: "Software systems." }],
    },
    {
      axis: "capability",
      maxSelections: 5,
      requiresPrimary: true,
      terms: [{ key: "coding", label: "Coding", definition: "Write and fix code." }],
    },
    // An axis the API has no field for yet must not block every new benchmark.
    {
      axis: "modality",
      maxSelections: 2,
      requiresPrimary: true,
      terms: [{ key: "text", label: "Text", definition: "Plain text input." }],
    },
  ],
};

it("is ready once every axis the API carries has its primary", () => {
  const fields: CustomBenchmarkFields = {
    ...EMPTY_BENCHMARK_FIELDS,
    name: "Tuning set",
    domainKeys: ["software"],
    capabilityKeys: ["coding"],
  };
  expect(benchmarkFieldsReady(fields, REGISTRY)).toBe(true);
  expect(benchmarkFieldsReady({ ...fields, capabilityKeys: [] }, REGISTRY)).toBe(false);
});

/** The fields editor with its value held in state, reporting each change. */
function Editor({ onChange }: { onChange: (fields: CustomBenchmarkFields) => void }) {
  const [value, setValue] = useState(EMPTY_BENCHMARK_FIELDS);
  return (
    <CustomBenchmarkFieldsEditor
      value={value}
      onChange={(next) => {
        setValue(next);
        onChange(next);
      }}
    />
  );
}

it("keeps the comma while tags are typed", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response(JSON.stringify({ version: "v1", axes: [] }))),
  );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Provides this test's query client to the tree under test. */
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  const onChange = vi.fn();
  render(<Editor onChange={onChange} />, { wrapper: Wrapper });

  const tags = screen.getByRole("textbox", { name: "tags" });
  await userEvent.setup().type(tags, "alpha, beta");

  expect(tags).toHaveValue("alpha, beta");
  expect(onChange).toHaveBeenLastCalledWith(
    expect.objectContaining({ tags: ["alpha", "beta"] }),
  );
});

/** A query wrapper over an empty taxonomy registry. */
function registryServer() {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response(JSON.stringify({ version: "v1", axes: [] }))),
  );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }
  return Wrapper;
}

// Code review, PR 576: the API stores any tag, so a stored "alpha,beta" re-split on
// every render and reset the text forever.
it("shows a stored tag that holds a comma, and still follows a new prefill", () => {
  const wrapper = registryServer();
  const stored = { ...EMPTY_BENCHMARK_FIELDS, tags: ["alpha,beta"] };
  const { rerender } = render(
    <CustomBenchmarkFieldsEditor value={stored} onChange={vi.fn()} />,
    { wrapper },
  );
  expect(screen.getByRole("textbox", { name: "tags" })).toHaveValue("alpha\\,beta");

  rerender(
    <CustomBenchmarkFieldsEditor
      value={{ ...EMPTY_BENCHMARK_FIELDS, tags: ["gamma"] }}
      onChange={vi.fn()}
    />,
  );
  expect(screen.getByRole("textbox", { name: "tags" })).toHaveValue("gamma");
});

// Code review, PR 577: the first keystroke re-split a stored "alpha,beta" into two
// tags; a comma inside a tag is now shown escaped, so it survives an edit.
it("keeps a stored comma-bearing tag whole through an edit", async () => {
  const wrapper = registryServer();
  const onChange = vi.fn();
  function Seeded() {
    const [value, setValue] = useState<CustomBenchmarkFields>({
      ...EMPTY_BENCHMARK_FIELDS,
      tags: ["alpha,beta", "c\\d"],
    });
    return (
      <CustomBenchmarkFieldsEditor
        value={value}
        onChange={(next) => {
          setValue(next);
          onChange(next);
        }}
      />
    );
  }
  render(<Seeded />, { wrapper });

  await userEvent.setup().type(screen.getByRole("textbox", { name: "tags" }), ", gamma");

  const last = onChange.mock.lastCall?.[0] as CustomBenchmarkFields;
  expect(last.tags).toEqual(["alpha,beta", "c\\d", "gamma"]);
});

// Code review, PR 576: any backslash was read as an escape, so "c:\\tools" saved as
// "c:tools"; only \\, and \\\\ are decoded.
it("keeps a typed backslash that escapes nothing", async () => {
  const wrapper = registryServer();
  const onChange = vi.fn();
  render(<Editor onChange={onChange} />, { wrapper });

  await userEvent.setup().type(screen.getByRole("textbox", { name: "tags" }), "c:\\tools, a\\,b");

  const last = onChange.mock.lastCall?.[0] as CustomBenchmarkFields;
  expect(last.tags).toEqual(["c:\\tools", "a,b"]);
});

// Code review, PR 577: Cancel hid the form while the create went on and navigated.
it("holds Cancel while a create is in flight", () => {
  render(
    <CustomBenchmarkForm
      value={EMPTY_BENCHMARK_FIELDS}
      onChange={vi.fn()}
      onSubmit={vi.fn()}
      onCancel={vi.fn()}
      submitLabel="Creating…"
      busy
    />,
    { wrapper: registryServer() },
  );
  expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();
});

// Code review, PR 576: tags past the twentieth were dropped from what was sent.
it("keeps every typed tag and holds the form past the 20-tag limit", async () => {
  const wrapper = registryServer();
  const onChange = vi.fn();
  render(<Editor onChange={onChange} />, { wrapper });

  const typed = Array.from({ length: 21 }, (_, index) => `t${index + 1}`).join(",");
  await userEvent.setup().type(screen.getByRole("textbox", { name: "tags" }), typed);

  const last = onChange.mock.lastCall?.[0] as CustomBenchmarkFields;
  expect(last.tags).toHaveLength(21);
  expect(screen.getByText(/At most 20 tags/)).toBeInTheDocument();
  expect(
    benchmarkFieldsReady(
      { ...last, name: "Tuning set", domainKeys: ["software"], capabilityKeys: ["coding"] },
      REGISTRY,
    ),
  ).toBe(false);
});

// Code review, PR 575: each tag is at most 128 characters, so the form says so.
it("holds the form on a tag past 128 characters", async () => {
  const wrapper = registryServer();
  const onChange = vi.fn();
  render(<Editor onChange={onChange} />, { wrapper });

  await userEvent.setup().type(screen.getByRole("textbox", { name: "tags" }), "a".repeat(129));

  const last = onChange.mock.lastCall?.[0] as CustomBenchmarkFields;
  expect(screen.getByText(/at most 128 characters/)).toBeInTheDocument();
  expect(
    benchmarkFieldsReady(
      { ...last, name: "Tuning set", domainKeys: ["software"], capabilityKeys: ["coding"] },
      REGISTRY,
    ),
  ).toBe(false);
});

// Code review, PR 576: the API caps a description at 4,000 characters, which the
// textarea did not, so a longer one reached the server only to be refused.
it("stops the description at the API's 4,000 characters", async () => {
  const wrapper = registryServer();
  const onChange = vi.fn();
  render(<Editor onChange={onChange} />, { wrapper });
  const user = userEvent.setup();

  await user.click(screen.getByRole("textbox", { name: "description" }));
  await user.paste("d".repeat(4001));

  const last = onChange.mock.lastCall?.[0] as CustomBenchmarkFields;
  expect(last.description).toHaveLength(4000);
});

// Code review, PR 576: the API counts characters as code points, the form counted
// UTF-16 units, so a valid emoji tag, name or description was held or cut short.
it("counts tag, name and description lengths as the API does, by code point", async () => {
  const wrapper = registryServer();
  const onChange = vi.fn();
  render(<Editor onChange={onChange} />, { wrapper });
  const user = userEvent.setup();

  await user.type(screen.getByRole("textbox", { name: "tags" }), "😀".repeat(100));
  expect(screen.queryByText(/at most 128 characters/)).toBeNull();
  await user.click(screen.getByRole("textbox", { name: "name" }));
  await user.paste("😀".repeat(150));
  await user.click(screen.getByRole("textbox", { name: "description" }));
  await user.paste("😀".repeat(2500));

  const last = onChange.mock.lastCall?.[0] as CustomBenchmarkFields;
  expect(Array.from(last.name)).toHaveLength(150);
  expect(Array.from(last.description)).toHaveLength(2500);
  expect(
    benchmarkFieldsReady(
      { ...last, domainKeys: ["software"], capabilityKeys: ["coding"] },
      REGISTRY,
    ),
  ).toBe(true);
});

// Code review, PR 576: a failed background refetch of a cached registry hid every
// taxonomy control, leaving the fields impossible to edit.
it("keeps cached taxonomy controls when a registry refetch fails, with a Retry", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => new Response("down", { status: 503 })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(customBenchmarkKeys.taxonomy(), REGISTRY);
  /** Provides this test's query client to the tree under test. */
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  render(<Editor onChange={vi.fn()} />, { wrapper: Wrapper });
  expect(screen.getByRole("group", { name: /^domain/i })).toBeInTheDocument();

  await client.invalidateQueries({ queryKey: customBenchmarkKeys.taxonomy() });

  expect(await screen.findByRole("alert")).toHaveTextContent("503");
  expect(screen.getByRole("group", { name: /^domain/i })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
});

it("lets an owner pick every capability the benchmark registry serves", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(customBenchmarkKeys.taxonomy(), BENCHMARK_TAXONOMY);
  /** Provides this test's query client to the tree under test. */
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  const onChange = vi.fn();
  render(<Editor onChange={onChange} />, { wrapper: Wrapper });
  const user = userEvent.setup();
  const picker = screen.getByRole("combobox", { name: "Add capability" });

  for (const term of WIDE_CAPABILITIES) await user.selectOptions(picker, term.key);

  const chosen = screen.getByRole("list", { name: "Capability selections" });
  expect(within(chosen).getAllByRole("listitem")).toHaveLength(WIDE_CAPABILITIES.length);
  expect(onChange).toHaveBeenLastCalledWith(
    expect.objectContaining({ capabilityKeys: WIDE_CAPABILITIES.map((term) => term.key) }),
  );
  expect(picker).toBeDisabled();
});

it("lets an owner label a benchmark Multiple beside a real domain", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(customBenchmarkKeys.taxonomy(), BENCHMARK_TAXONOMY);
  /** Provides this test's query client to the tree under test. */
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  const onChange = vi.fn();
  render(<Editor onChange={onChange} />, { wrapper: Wrapper });
  const user = userEvent.setup();
  const picker = screen.getByRole("combobox", { name: "Add domain" });

  await user.selectOptions(picker, "software_computing");
  await user.selectOptions(picker, "multiple");

  expect(onChange).toHaveBeenLastCalledWith(
    expect.objectContaining({ domainKeys: ["software_computing", "multiple"] }),
  );
  const chosen = screen.getByRole("list", { name: "Domain selections" });
  expect(within(chosen).getByText("Multiple")).toBeInTheDocument();
});
