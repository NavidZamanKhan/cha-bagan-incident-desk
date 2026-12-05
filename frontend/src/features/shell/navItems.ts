import { Activity, BookOpen, LayoutDashboard, Network, PlayCircle, type LucideIcon } from "lucide-react";
import type { NavSection } from "@/components/Layout.tsx";

export interface ShellNavItem {
  id: NavSection;
  label: string;
  icon: LucideIcon;
}

/** Sidebar menu. Labels say what the user does there, in plain words. */
export const SHELL_NAV: readonly ShellNavItem[] = [
  { id: "desk", label: "Command desk", icon: LayoutDashboard },
  { id: "scenarios", label: "Run a scenario", icon: PlayCircle },
  { id: "review", label: "Review and learning", icon: BookOpen },
  { id: "platform", label: "Platform health", icon: Activity },
  { id: "architecture", label: "Architecture", icon: Network },
];
