import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { PersonName } from "./person-name";

describe("PersonName", () => {
  it("shows the saved name with the role label", () => {
    render(<PersonName person={{ name: "Ada Lovelace", role: "admin" }} settled />);

    expect(screen.getByText("Ada Lovelace")).toBeInTheDocument();
    expect(screen.getByText("admin")).toBeInTheDocument();
  });

  it("shows Unnamed with the role label for an account with no name", () => {
    render(<PersonName person={{ name: null, role: "contributor" }} settled />);

    expect(screen.getByText("Unnamed")).toBeInTheDocument();
    expect(screen.getByText("contributor")).toBeInTheDocument();
  });

  it("shows Unnamed alone for an id that is no account", () => {
    render(<PersonName person={undefined} settled />);

    expect(screen.getByText("Unnamed")).toBeInTheDocument();
  });

  it("shows a placeholder, not Unnamed, until the names are known", () => {
    render(<PersonName person={undefined} settled={false} />);

    expect(screen.getByText("—")).toBeInTheDocument();
    expect(screen.queryByText("Unnamed")).not.toBeInTheDocument();
  });
});
