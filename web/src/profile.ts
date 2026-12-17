// Skill names and years found by "Match my resume", kept for this browser tab so the Ask
// tab's job-fit agent can use them. Only the names are kept, never the resume text.
// sessionStorage can be missing or throw (private mode, blocked storage): then nothing is
// kept and Ask simply asks the visitor to run "Match my resume" first.
const KEY = "jobradar.profile";

export interface SkillProfile {
  skills: string[];
  years: number | null;
}

export function saveProfile(p: SkillProfile): void {
  try {
    sessionStorage.setItem(KEY, JSON.stringify(p));
  } catch {
    /* storage unavailable: nothing kept */
  }
}

export function loadProfile(): SkillProfile | null {
  try {
    const raw = sessionStorage.getItem(KEY);
    if (!raw) return null;
    const p = JSON.parse(raw) as SkillProfile;
    return Array.isArray(p.skills) && p.skills.length ? p : null;
  } catch {
    return null;
  }
}
