import { highlightParts } from "@/lib/highlight";

/** Text with the words of the current search marked (see lib/highlight). */
export default function Highlight({ text, terms }: { text: string; terms?: string[] }) {
  if (!terms || terms.length === 0) return <>{text}</>;
  return (
    <>
      {highlightParts(text, terms).map((part, i) =>
        part.match ? (
          <mark key={i} className="bg-[#FBEFC5] text-inherit rounded-[2px] px-[1px] -mx-[1px]">
            {part.text}
          </mark>
        ) : (
          part.text
        ),
      )}
    </>
  );
}
