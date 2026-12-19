import "./globals.css";

export const metadata = {
  title: "AetherMind",
  description: "AI-powered platform — light + dark themes, locked identity",
};

export default function RootLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  return (
    <html lang="en" class="h-full bg-background text-foreground">
      <body className="h-full">
        {children}
      </body>
    </html>
  );
}