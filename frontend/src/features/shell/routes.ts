import type { NavSection } from "@/components/Layout.tsx";

/** Each page has its own address, so a refresh or a shared link opens the same page. */
const PATHS: Record<NavSection, string> = {
  desk: "/desk",
  scenarios: "/scenarios",
  review: "/review",
  platform: "/platform",
  architecture: "/architecture",
};

export function pathForSection(section: NavSection): string {
  return PATHS[section];
}

/** "/" and unknown paths open the command desk. */
export function sectionFromPath(pathname: string): NavSection {
  const clean = pathname.replace(/\/+$/, "") || "/";
  const match = (Object.keys(PATHS) as NavSection[]).find((s) => PATHS[s] === clean);
  return match ?? "desk";
}
