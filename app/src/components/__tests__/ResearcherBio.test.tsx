/**
 * Bios say where they come from: a word-for-word quote from the researcher's
 * homepage, or a summary written by an AI model.
 */
import { render, screen } from "@testing-library/react";
import ResearcherBio from "../ResearcherBio";

const BIO = "I am an assistant professor of economics working on migration.";

describe("ResearcherBio", () => {
  it("shows a quoted bio as a quote with a link to its page", () => {
    const { container } = render(
      <ResearcherBio description={BIO} source="homepage_quote" sourceUrl="https://jane.org/about"
        websiteUrl="https://jane.org" />,
    );
    expect(container.querySelector("blockquote")?.textContent).toBe(`“${BIO}”`);
    expect(screen.getByText(/Quoted from/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "their homepage" })).toHaveAttribute("href", "https://jane.org/about");
    expect(screen.queryByText("AI-generated")).not.toBeInTheDocument();
  });

  it("says when a long quote was shortened", () => {
    render(<ResearcherBio description={"I study prices and wages and …"} source="homepage_quote"
      sourceUrl="https://jane.org/about" />);
    expect(screen.getByText(/\(shortened\)/)).toBeInTheDocument();
  });

  it("does not call a whole quote shortened", () => {
    render(<ResearcherBio description={BIO} source="homepage_quote" sourceUrl="https://jane.org/about" />);
    expect(screen.queryByText(/shortened/)).not.toBeInTheDocument();
  });

  it("falls back to the website for a quote without its page", () => {
    render(<ResearcherBio description={BIO} source="homepage_quote" websiteUrl="https://jane.org" />);
    expect(screen.getByRole("link", { name: "their homepage" })).toHaveAttribute("href", "https://jane.org");
  });

  it("labels an AI-written bio as AI-generated and does not quote it", () => {
    const { container } = render(<ResearcherBio description={BIO} source="ai_summary" websiteUrl="https://jane.org" />);
    expect(screen.getByText("AI-generated")).toBeInTheDocument();
    expect(screen.getByText(/written by an AI model/)).toBeInTheDocument();
    expect(container.querySelector("blockquote")).toBeNull();
  });

  it("treats a bio without a known source as AI-written, never as a quote", () => {
    const { container } = render(<ResearcherBio description={BIO} />);
    expect(screen.getByText("AI-generated")).toBeInTheDocument();
    expect(container.querySelector("blockquote")).toBeNull();
  });

  it("renders nothing without a bio", () => {
    const { container } = render(<ResearcherBio description={null} source={null} />);
    expect(container).toBeEmptyDOMElement();
    render(<ResearcherBio description="   " source="ai_summary" />);
    expect(screen.queryByText("AI-generated")).not.toBeInTheDocument();
  });
});
