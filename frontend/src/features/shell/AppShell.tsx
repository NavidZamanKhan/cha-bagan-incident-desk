import type { ReactNode } from "react";
import type { DataSourceMode, KillSwitchState } from "@/api/index.ts";
import type { NavSection } from "@/components/Layout.tsx";
import { Sidebar } from "./components/Sidebar.tsx";

interface AppShellProps {
  activeSection: NavSection;
  onSelectSection: (section: NavSection) => void;
  mode: DataSourceMode;
  onModeChange: (mode: DataSourceMode) => void;
  killSwitch: KillSwitchState | null;
  onManageKillSwitch: () => void;
  actorLabel: string;
  /** Messages shown above every page: backend errors, non-durable store, and so on. */
  banners?: ReactNode;
  children: ReactNode;
}

/** Page frame: sidebar on the left, page content on the right. */
export function AppShell(props: AppShellProps) {
  return (
    <div className="flex min-h-screen flex-col bg-background font-sans text-foreground md:flex-row">
      <Sidebar
        active={props.activeSection}
        onSelect={props.onSelectSection}
        mode={props.mode}
        onModeChange={props.onModeChange}
        killSwitch={props.killSwitch}
        onOpenKillSwitch={props.onManageKillSwitch}
        actorLabel={props.actorLabel}
      />
      <main className="min-w-0 flex-1 px-5 pt-7 pb-14 sm:px-10">
        {props.banners ? <div className="mx-auto mb-5 flex max-w-[1220px] flex-col gap-2">{props.banners}</div> : null}
        {props.children}
      </main>
    </div>
  );
}
