import { act, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { repoImportKeys } from "@/components/repo-imports";
import { apiUrl } from "@/data/test-support";
import * as identityStore from "@/lib/identity-store";

import { importWire, mount, response, routes, SOURCE, sourceWire } from "./repositories.test-support";

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("Repositories refresh alerts", () => {
  it("keeps cached repositories and shows an alert when a refresh fails", async () => {
    let fail = false;
    routes({
      [`GET ${apiUrl("/repo-sources")}?limit=200`]: () =>
        fail ? response({ detail: "Server error" }, 500) : response([sourceWire]),
      [`GET ${apiUrl(`/repo-sources/${SOURCE}/manifest`)}`]: () =>
        response({
          status: "found",
          commit: "871cadc",
          reason: null,
          manifest: null,
          sets: [{ path: "se.toml", status: "found", reason: null }],
          full_name: "davidbzyk/Ollama",
          default_branch: "main",
        }),
    });
    const client = mount();
    expect(await screen.findByText("davidbzyk/Ollama")).toBeInTheDocument();

    fail = true;
    await act(async () => {
      await client.refetchQueries({
        queryKey: repoImportKeys.sources(identityStore.getSnapshot().userId),
      });
    });

    expect(screen.getByText("davidbzyk/Ollama")).toBeInTheDocument();
    expect(await screen.findByRole("alert")).toHaveTextContent("Server error");
  });

  it("keeps the empty-list notice and shows an alert when refreshing an empty list fails", async () => {
    let fail = false;
    routes({
      [`GET ${apiUrl("/repo-sources")}?limit=200`]: () =>
        fail ? response({ detail: "Server error" }, 500) : response([]),
    });
    const client = mount();
    expect(await screen.findByText("No repositories connected yet.")).toBeInTheDocument();

    fail = true;
    await act(async () => {
      await client.refetchQueries({
        queryKey: repoImportKeys.sources(identityStore.getSnapshot().userId),
      });
    });

    expect(screen.getByText("No repositories connected yet.")).toBeInTheDocument();
    expect(await screen.findByRole("alert")).toHaveTextContent("Server error");
  });

  it("keeps cached manifest and import history beside their alerts when refreshes fail", async () => {
    let failManifest = false;
    let failImports = false;
    routes({
      [`GET ${apiUrl("/repo-sources")}?limit=200`]: () => response([sourceWire]),
      [`GET ${apiUrl(`/repo-sources/${SOURCE}/manifest`)}`]: () =>
        failManifest
          ? response({ detail: "Manifest refresh failed" }, 500)
          : response({
              status: "found",
              commit: "871cadc",
              reason: null,
              manifest: null,
              sets: [{ path: "se.toml", status: "found", reason: null }],
              full_name: "davidbzyk/Ollama",
              default_branch: "main",
            }),
      [`GET ${apiUrl(`/repo-sources/${SOURCE}/imports`)}`]: () =>
        failImports
          ? response({ detail: "unavailable" }, 503)
          : response([importWire("done", 2)]),
    });
    const client = mount();
    const row = (await screen.findByText("davidbzyk/Ollama")).closest("tr")!;
    expect(await within(row).findByText("se.toml found")).toBeInTheDocument();
    expect(await within(row).findByText("2 of 2 read")).toBeInTheDocument();

    failManifest = true;
    failImports = true;
    await act(async () => {
      await client.refetchQueries({
        queryKey: ["repo-manifest", identityStore.getSnapshot().userId, SOURCE],
      });
      await client.refetchQueries({
        queryKey: repoImportKeys.imports(identityStore.getSnapshot().userId, SOURCE),
      });
    });

    expect(within(row).getByText("se.toml found")).toBeInTheDocument();
    expect(within(row).getByText("2 of 2 read")).toBeInTheDocument();
    const alerts = await within(row).findAllByRole("alert");
    expect(alerts.map((node) => node.textContent)).toEqual(
      expect.arrayContaining([
        expect.stringContaining("Manifest refresh failed"),
        expect.stringContaining("The import history could not be read."),
      ]),
    );
  });
});
