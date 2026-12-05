import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import "./index.css";
import "./styles/tokens.css";
import "./styles/utilities.css";
import "./styles/layout.css";
import "./styles/dashboard.css";
import "./styles/f4_sli.css";
import "./styles/f5_evidence.css";
import "./styles/f6_autonomy.css";
import "./styles/f7_recovery.css";
import "./styles/f8_review_health.css";
import "./styles/f9_command_center.css";
import "./styles/legacy-panel.css";
import App from "./App.tsx";

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
