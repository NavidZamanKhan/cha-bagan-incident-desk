import type { ReactNode } from "react";
import type { DataSourceMode, KillSwitchState } from "@/api/index.ts";
import type { NavSection } from "@/components/Layout.tsx";
import { cn } from "@/lib/utils";
import { SHELL_NAV } from "../navItems.ts";
import { BrandMark } from "./BrandMark.tsx";
import { DataSourceSwitch } from "./DataSourceSwitch.tsx";
import { KillSwitchStatus } from "./KillSwitchStatus.tsx";

interface SidebarProps {
  active: NavSection;
  onSelect: (section: NavSection) => void;
  mode: DataSourceMode;
  onModeChange: (mode: DataSourceMode) => void;
  killSwitch: KillSwitchState | null;
  onOpenKillSwitch: () => void;
  /** Who is signed in, and the sign-in / sign-out button. */
  session: ReactNode;
}

/** Left menu. On a phone it stacks above the page instead of sitting beside it. */
export function Sidebar(props: SidebarProps) {
  return (
    <nav
      aria-label="Primary"
      className="flex w-full flex-col gap-7 border-b border-sidebar-border bg-sidebar px-4 py-6 text-sidebar-foreground md:sticky md:top-0 md:h-screen md:w-60 md:flex-none md:border-r md:border-b-0"
    >
      <BrandMark />

      <ul className="flex flex-col gap-1">
        {SHELL_NAV.map(({ id, label, icon: Icon }) => {
          const active = id === props.active;
          return (
            <li key={id}>
              <button
                type="button"
                aria-current={active ? "page" : undefined}
                onClick={() => props.onSelect(id)}
                className={cn(
                  "flex min-h-11 w-full items-center gap-2.5 rounded-lg px-3 text-[15px] focus-visible:ring-3 focus-visible:ring-sidebar-ring/50 focus-visible:outline-none",
                  active
                    ? "bg-sidebar-accent font-semibold text-sidebar-accent-foreground ring-1 ring-sidebar-border"
                    : "text-muted-foreground hover:bg-sidebar-accent/60 hover:text-foreground",
                )}
              >
                <Icon className="size-4" aria-hidden />
                {label}
              </button>
            </li>
          );
        })}
      </ul>

      <div className="mt-auto flex flex-col gap-2.5">
        <DataSourceSwitch mode={props.mode} onChange={props.onModeChange} />
        <KillSwitchStatus killSwitch={props.killSwitch} onOpen={props.onOpenKillSwitch} />
        {props.session}
      </div>
    </nav>
  );
}
