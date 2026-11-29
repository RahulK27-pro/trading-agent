import type { Metadata, Viewport } from "next";
import "./globals.css";
import { HealthProvider } from "@/components/HealthProvider";
import { Navbar } from "@/components/Navbar";

export const metadata: Metadata = {
  title: "TradePulse AI — NSE Trading Terminal",
  description:
    "Human-in-the-loop multi-agent NSE trading dashboard powered by Upstox, Gemini AI, and Groww.",
  manifest: "/manifest.json",
  icons: {
    icon: "/icon.svg",
    apple: "/icon.svg",
  },
  appleWebApp: {
    capable: true,
    statusBarStyle: "black-translucent",
    title: "TradePulse",
  },
};

export const viewport: Viewport = {
  themeColor: "#070b14",
  width: "device-width",
  initialScale: 1,
  maximumScale: 1,
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html lang="en" className="dark">
      <body className="min-h-screen bg-[#070b14] text-slate-200 antialiased">
        <HealthProvider>
          <Navbar />
          <main className="mx-auto max-w-7xl px-4 pb-24 pt-5 sm:px-6 md:pb-10">
            {children}
          </main>
        </HealthProvider>
      </body>
    </html>
  );
}
