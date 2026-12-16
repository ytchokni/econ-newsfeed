import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import PublicationCard from "../PublicationCard";
import type { Publication } from "@/lib/types";

jest.mock("next/navigation", () => ({
  useRouter: () => ({ push: jest.fn() }),
}));

const newPaper: Publication = {
  id: 1,
  title: "Immigration and Wages",
  authors: [{ id: 7, first_name: "Jane", last_name: "Doe", affiliation: null }],
  year: "2024",
  venue: "  Journal of Labor Economics ",
  source_url: "https://example.com/paper",
  discovered_at: "2026-03-15T14:30:00Z",
  status: null,
  abstract: null,
  draft_url: null,
  draft_url_status: "unchecked",
  draft_available: false,
  doi: null,
  coauthors: [],
  links: [],
};

const statusChange: Publication = {
  ...newPaper,
  venue: "Working paper",
  event_type: "status_change",
  old_status: "working_paper",
  new_status: "accepted",
  event_venue: "Journal of Finance",
};

describe("PublicationCard journal button", () => {
  it("shows the journal as plain text where nothing handles a click", () => {
    render(<PublicationCard publication={newPaper} />);

    expect(screen.queryByRole("button", { name: /Show only updates in/ })).toBeNull();
    expect(screen.getByText(/Journal of Labor Economics/)).toBeInTheDocument();
  });

  it("filters to the paper's journal when the venue is clicked", async () => {
    const onJournalClick = jest.fn();
    render(<PublicationCard publication={newPaper} onJournalClick={onJournalClick} />);

    const button = screen.getByRole("button", {
      name: "Show only updates in Journal of Labor Economics",
    });
    expect(button).toHaveAttribute("type", "button");
    await userEvent.click(button);

    expect(onJournalClick).toHaveBeenCalledWith("Journal of Labor Economics");
    // The year stays next to it as text.
    expect(screen.getByText(", 2024")).toBeInTheDocument();
  });

  it("filters to the venue shown on a status change", async () => {
    const onJournalClick = jest.fn();
    render(<PublicationCard publication={statusChange} onJournalClick={onJournalClick} />);

    await userEvent.click(screen.getByRole("button", { name: "Show only updates in Journal of Finance" }));

    expect(onJournalClick).toHaveBeenCalledTimes(1);
    expect(onJournalClick).toHaveBeenCalledWith("Journal of Finance");
  });

  it("can be reached and pressed with the keyboard", async () => {
    const onJournalClick = jest.fn();
    render(<PublicationCard publication={statusChange} onJournalClick={onJournalClick} />);
    const button = screen.getByRole("button", { name: "Show only updates in Journal of Finance" });

    button.focus();
    expect(button).toHaveFocus();
    await userEvent.keyboard("{Enter}");
    await userEvent.keyboard(" ");

    expect(onJournalClick).toHaveBeenCalledTimes(2);
  });

  it("leaves the card's other links alone", () => {
    const onJournalClick = jest.fn();
    render(<PublicationCard publication={newPaper} onJournalClick={onJournalClick} />);

    const author = screen.getByRole("link", { name: /Jane Doe/ });
    expect(author).toHaveAttribute("href", "/researchers/7");
    author.click();

    expect(onJournalClick).not.toHaveBeenCalled();
  });
});
