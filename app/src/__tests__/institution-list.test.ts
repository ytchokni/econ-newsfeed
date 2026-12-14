import { joinInstitutions, splitInstitutions } from "@/lib/institution-list";

describe("institution list parameter", () => {
  it("round-trips names that contain commas", () => {
    const names = ["University of California, Berkeley", "DIW Berlin", "Back\\slash"];
    const joined = joinInstitutions(names);
    expect(joined).toBe("University of California\\, Berkeley,DIW Berlin,Back\\\\slash");
    expect(splitInstitutions(joined)).toEqual(names);
  });

  it("reads older unescaped lists as before", () => {
    expect(splitInstitutions("Harvard University,DIW Berlin")).toEqual(["Harvard University", "DIW Berlin"]);
    expect(splitInstitutions(" a , ,b")).toEqual(["a", "b"]);
    expect(splitInstitutions(undefined)).toEqual([]);
    expect(splitInstitutions("")).toEqual([]);
  });
});
