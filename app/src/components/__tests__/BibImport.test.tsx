import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import BibImport from "../BibImport";
import { previewBibImport, trackPapers } from "@/lib/api";
import type { BibImportPreview } from "@/lib/types";

jest.mock("@/lib/api", () => ({ previewBibImport: jest.fn(), trackPapers: jest.fn() }));

const author = { id: 1, first_name: "Ana", last_name: "Lee" };
const preview: BibImportPreview = {
  entries: 4,
  tracked_count: 1,
  max: 500,
  matched: [
    { key: "a", match: "doi", review: false, tracked: false,
      paper: { id: 7, title: "Firms and Workers", status: "working_paper", venue: null, year: "2026", authors: [author] } },
    { key: "b", match: "similar_title", review: false, tracked: false,
      paper: { id: 8, title: "Trade in Space", status: "revise_and_resubmit", venue: "Journal of Political Economy", year: "2026", authors: [author] } },
    { key: "c", match: "title", review: false, tracked: false,
      paper: { id: 9, title: "An Old Classic", status: "published", venue: "Econometrica", year: "1990", authors: [author] } },
    { key: "d", match: "title", review: false, tracked: true,
      paper: { id: 10, title: "Already Mine", status: "working_paper", venue: null, year: "2025", authors: [author] } },
  ],
  unmatched: [
    { key: "e", title: "A Book We Lack", year: "2001", checked: true },
    { key: "f", title: "Late Entry", year: null, checked: false },
  ],
};

const BIB = "@article{a,\n title = {Firms and Workers},\n abstract = {Long text},\n}\n";

function bibFile(text = BIB, name = "library.bib") {
  return new File([text], name, { type: "text/x-bibtex" });
}

beforeEach(() => jest.resetAllMocks());

it("matches a dropped file, preselects papers with something left to track, and tracks them", async () => {
  (previewBibImport as jest.Mock).mockResolvedValue(preview);
  (trackPapers as jest.Mock).mockResolvedValue({ tracked: [7, 8], already_tracked: 0, over_limit: 0, not_found: 0, max: 500 });
  const onTracked = jest.fn();
  render(<BibImport accessToken="tok" onTracked={onTracked} />);

  fireEvent.drop(screen.getByTestId("bib-dropzone"), { dataTransfer: { files: [bibFile()] } });

  expect(await screen.findByText("Found 4 of 4 entries in library.bib on Econ Newsfeed.")).toBeInTheDocument();
  // Only the kept fields are sent: the abstract stays in the browser.
  const sent = (previewBibImport as jest.Mock).mock.calls[0][0] as string;
  expect(sent).toContain("title = {Firms and Workers}");
  expect(sent).not.toContain("Long text");

  expect(screen.getByRole("checkbox", { name: /Firms and Workers/ })).toBeChecked();
  expect(screen.getByRole("checkbox", { name: /Trade in Space/ })).toBeChecked();
  expect(screen.getByRole("checkbox", { name: /An Old Classic/ })).not.toBeChecked();
  expect(screen.getByRole("checkbox", { name: /Already Mine/ })).toBeDisabled();
  expect(screen.getByText("similar title")).toBeInTheDocument();
  expect(screen.getByText("Not on Econ Newsfeed (1)")).toBeInTheDocument();
  expect(screen.getByText(/1 entry was not checked/)).toBeInTheDocument();

  await userEvent.setup().click(screen.getByRole("button", { name: "Track 2 papers" }));
  expect(trackPapers).toHaveBeenCalledWith([7, 8], "tok");
  expect(await screen.findByText("Now tracking 2 more papers.")).toBeInTheDocument();
  expect(onTracked).toHaveBeenCalledTimes(1);
});

it("lets the user change the selection", async () => {
  (previewBibImport as jest.Mock).mockResolvedValue(preview);
  (trackPapers as jest.Mock).mockResolvedValue({ tracked: [7, 8, 9], already_tracked: 0, over_limit: 0, not_found: 0, max: 500 });
  render(<BibImport accessToken="tok" onTracked={jest.fn()} />);
  const user = userEvent.setup();
  await user.upload(screen.getByLabelText("BibTeX file"), bibFile());
  await screen.findByText(/Found 4 of 4/);

  await user.click(screen.getByRole("button", { name: "Select none" }));
  expect(screen.getByRole("button", { name: "Track 0 papers" })).toBeDisabled();
  await user.click(screen.getByRole("button", { name: "Select all" }));
  await user.click(screen.getByRole("button", { name: "Track 3 papers" }));
  expect(trackPapers).toHaveBeenCalledWith([7, 8, 9], "tok");
});

it("refuses files that are not BibTeX without sending them", async () => {
  render(<BibImport accessToken="tok" onTracked={jest.fn()} />);
  fireEvent.drop(screen.getByTestId("bib-dropzone"), { dataTransfer: { files: [bibFile("x", "paper.pdf")] } });
  expect(await screen.findByRole("alert")).toHaveTextContent("Please choose a BibTeX file (.bib).");
  expect(previewBibImport).not.toHaveBeenCalled();
});

it("says so when the API is busy", async () => {
  (previewBibImport as jest.Mock).mockRejectedValue(new Error("API error: 429 Too Many Requests"));
  render(<BibImport accessToken="tok" onTracked={jest.fn()} />);
  fireEvent.drop(screen.getByTestId("bib-dropzone"), { dataTransfer: { files: [bibFile()] } });
  expect(await screen.findByRole("alert")).toHaveTextContent("Too many imports");
  await waitFor(() => expect(screen.getByTestId("bib-dropzone")).toBeInTheDocument());
});

it("explains an empty file", async () => {
  (previewBibImport as jest.Mock).mockResolvedValue({ ...preview, entries: 0, matched: [], unmatched: [] });
  render(<BibImport accessToken="tok" onTracked={jest.fn()} />);
  fireEvent.drop(screen.getByTestId("bib-dropzone"), { dataTransfer: { files: [bibFile()] } });
  expect(await screen.findByRole("alert")).toHaveTextContent("No BibTeX entries with a title");
});

it("does not tick a match found only by a generic title", async () => {
  const generic = {
    key: "g", match: "title" as const, review: true, tracked: false,
    paper: { id: 11, title: "Introduction", status: "working_paper" as const, venue: null, year: null, authors: [] },
  };
  (previewBibImport as jest.Mock).mockResolvedValue({ ...preview, entries: 1, matched: [generic], unmatched: [] });
  render(<BibImport accessToken="tok" onTracked={jest.fn()} />);
  fireEvent.drop(screen.getByTestId("bib-dropzone"), { dataTransfer: { files: [bibFile()] } });
  expect(await screen.findByRole("checkbox", { name: /Introduction/ })).not.toBeChecked();
  expect(screen.getByText("same title, no authors in the file to confirm")).toBeInTheDocument();
  expect(screen.queryByText(/not checked/)).not.toBeInTheDocument();
});
