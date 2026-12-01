import type { Metadata } from "next";
import type { ReactNode } from "react";

import { SessionProvider } from "@/lib/session-context";

import "./globals.css";

export const metadata: Metadata = {
  title: "Notula — Platform Dokumen Formal",
  description:
    "Platform penyusunan notulen rapat dan dokumen formal berbasis sumber dengan peninjauan dan persetujuan manusia.",
};

export default function RootLayout({ children }: Readonly<{ children: ReactNode }>) {
  return (
    <html lang="id">
      <body className="min-h-screen antialiased">
        <SessionProvider>{children}</SessionProvider>
      </body>
    </html>
  );
}
