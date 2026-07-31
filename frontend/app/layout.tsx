import "./globals.css";
import "reactflow/dist/style.css";

export const metadata = { title: "SRE Copilot", description: "NL-driven SRE assistant" };

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}
