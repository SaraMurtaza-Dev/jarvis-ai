import type { Metadata } from "next";
import type { ReactNode } from "react";

import { DashboardShell } from "@/components/DashboardShell";
import "./globals.css";

export const metadata: Metadata = {
  title: "JARVIS AI — Local Supervision Dashboard",
  description: "Local-first, human-supervised AI desktop assistant control plane.",
};

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en">
      <body>
        <DashboardShell>{children}</DashboardShell>
      </body>
    </html>
  );
}
