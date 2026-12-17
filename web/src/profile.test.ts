import { beforeEach, describe, expect, it, vi } from "vitest";
import { loadProfile, saveProfile } from "./profile";

function memoryStorage() {
  const m = new Map<string, string>();
  return {
    getItem: (k: string) => m.get(k) ?? null,
    setItem: (k: string, v: string) => void m.set(k, v),
    clear: () => m.clear(),
  };
}

describe("skill profile for the Ask tab", () => {
  beforeEach(() => vi.stubGlobal("sessionStorage", memoryStorage()));

  it("keeps only skill names and years", () => {
    saveProfile({ skills: ["Python", "SQL"], years: 3 });
    expect(loadProfile()).toEqual({ skills: ["Python", "SQL"], years: 3 });
  });

  it("returns nothing when no skills were saved or the saved value is broken", () => {
    expect(loadProfile()).toBeNull();
    sessionStorage.setItem("jobradar.profile", "{not json");
    expect(loadProfile()).toBeNull();
  });

  it("works without storage at all", () => {
    vi.stubGlobal("sessionStorage", undefined);
    saveProfile({ skills: ["Python"], years: 1 });
    expect(loadProfile()).toBeNull();
  });
});
