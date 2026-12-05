import type { ReactNode } from "react";
import { Leaf } from "lucide-react";
import { StatusBadge } from "./StatusStates.tsx";

export type NavSection = "desk" | "scenarios" | "review" | "platform" | "architecture";

export interface NavItem {
  id: NavSection;
  label: string;
}

export const NAV_ITEMS: readonly NavItem[] = [
  { id: "desk", label: "Command Desk" },
  { id: "scenarios", label: "Scenarios" },
  { id: "review", label: "Review & Learning" },
  { id: "platform", label: "Platform Health" },
];

export interface LayoutProps {
  activeSection: NavSection;
  onSelectSection: (section: NavSection) => void;
  actorLabel?: string;
  dataModeLabel?: string;
  killSwitchEnabled: boolean | null;
  onManageKillSwitch: () => void;
  killSwitchBanner?: ReactNode;
  children: ReactNode;
}

export function Layout({
  activeSection,
  onSelectSection,
  actorLabel = "Session: Not connected",
  dataModeLabel = "Mode: UI Shell",
  killSwitchEnabled,
  onManageKillSwitch,
  killSwitchBanner,
  children,
}: LayoutProps) {
  return (
    <div className="app-shell">
      <header className="topbar">
        <div className="topbar-brand">
          <span className="brand-mark" aria-hidden="true"><Leaf size={17} strokeWidth={1.75} /></span>
          <span>Cha-Bagan Incident Desk</span>
          <span className="topbar-brand-subtitle">Kolapata Pay Ops AI</span>
        </div>

        <div className="topbar-meta">
          <button type="button" className="btn-secondary topbar-safety" onClick={onManageKillSwitch}>
            <StatusBadge
              prefix="Kill switch"
              label={killSwitchEnabled === null ? "Unknown" : killSwitchEnabled ? "Active · L0" : "Inactive"}
              tone={killSwitchEnabled === null ? "neutral" : killSwitchEnabled ? "critical" : "success"}
            />
          </button>
          <StatusBadge label={dataModeLabel} tone="info" />
          <StatusBadge label={actorLabel} tone="neutral" />
        </div>
      </header>

      <aside className="sidebar">
        <nav aria-label="Primary navigation">
          <ul className="nav-list">
            {NAV_ITEMS.map((item) => {
              const isActive = item.id === activeSection;
              return (
                <li key={item.id}>
                  <button
                    type="button"
                    className="nav-item"
                    aria-current={isActive ? "page" : undefined}
                    onClick={() => onSelectSection(item.id)}
                  >
                    {item.label}
                  </button>
                </li>
              );
            })}
          </ul>
        </nav>
      </aside>

      <div className="main-area">
        {killSwitchBanner ? (
          <div className="kill-switch-banner" role="alert">
            {killSwitchBanner}
          </div>
        ) : null}

        <main className="main-content">{children}</main>
      </div>
    </div>
  );
}
