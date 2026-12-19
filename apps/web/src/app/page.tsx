/* AetherMind Dark Showcase Landing Page */
import {
  Inter,
  SpaceGrotesk,
  JetBrainsMono,
} from "@/lib/fonts";

import { MONACO_THEMES } from "@/lib/monaco-themes";

export default function HomePage() {
  return (
    <main className="min-h-screen bg-background text-foreground">
      {/* Hero Section */}
      <section className="py-24 px-4 md:py-32 md:px-8">
        <div className="max-w-7xl mx-auto">
          <div className="grid lg:grid-cols-12 gap-8 items-center">

            {/* Cyan accent strip */}
            <div className="col-span-12 lg:col-span-4 bg-cyan/10 rounded-lg p-4 mb-8">
              <h1 className="text-xs uppercase tracking-wider text-cyan mb-2">
                Available — Dark Showcase Landing
              </h1>
              <p className="text-sm text-text-secondary">
                Light + dark themes • Navy #101B32 • Blue #2563EB • Cyan #06B6D4
              </p>
            </div>

            {/* Intro card */}
            <div className="col-span-12 lg:col-span-8 bg-white dark:bg-navy rounded-xl overflow-shadow p-8 lg:p-10">
              <h2 className="text-4xl lg:text-5xl font-bold space-grotesk tracking-tighter mb-4">
                AetherMind
              </h2>
              <p className="text-lg text-text-secondary mb-6 max-w-2xl">
                Modular monorepo with Next.js + Monaco frontend and Python FastAPI
                backend · PostgreSQL · Controlled autonomy (Plan → Approve →
                Execute → Verify)
              </p>

              <div className="flex flex-wrap gap-4">
                <button
                  className="bg-blue text-white px-6 py-3 rounded-lg font-medium hover:bg-blue/90 transition-colors"
                >
                  Get Started
                </button>
                <button
                  className="border border-blue text-blue px-6 py-3 rounded-lg font-medium hover:bg-blue/5 transition-colors"
                >
                  Learn More
                </button>
              </div>
            </div>

            {/* Monaco code display */}
            <div className="col-span-12 lg:col-span-4 bg-dark-navy rounded-xl p-6">
              <h3 className="text-sm uppercase tracking-wider text-cyan mb-4 font-medium">
                Sample Code
              </h3>
              <div
                className="flex flex-col h-64 rounded-lg border border-border bg-background dark:bg-navy overflow-hidden"
              >
                <code
                  className="font-jetbrains-mono text-sm p-4 text-text-primary"
                >
import fastapi\nfrom fastapi import FastAPI\n\napp = FastAPI(\n    title="AetherMind API",\n    version="0.1.0",\n)\n\n@app.get("/")\nasync def root():\n    return {"message": "AetherMind API is running"}\n\n@app.get("/health")\nasync def health():\n    return {"status": "healthy"}
                </code>
              </div>
            </div>

          </div>
        </div>
      </section>

      {/* Features Section */}
      <section className="py-16 px-4 md:py-24 md:px-8 bg-background dark:bg-navy">
        <div className="max-w-7xl mx-auto">
          <div className="grid md:grid-cols-3 gap-6">
            <div className="p-4 rounded-lg border border-border transition-colors hover:border-cyan/50">
              <div className="text-3xl text-cyan mb-3">🔐</div>
              <h4 className="font-medium text-lg space-grotesk">Locked Identity</h4>
              <p className="text-sm text-text-secondary">
                Navy, blue, cyan palette — never altered
              </p>
            </div>
            <div className="p-4 rounded-lg border border-border transition-colors hover:border-cyan/50">
              <div className="text-3xl text-cyan mb-3">📐</div>
              <h4 className="font-medium text-lg space-grotesk">Design First</h4>
              <p className="text-sm text-text-secondary">
                Figma-ready specs before implementation
              </p>
            </div>
            <div className="p-4 rounded-lg border border-border transition-colors hover:border-cyan/50">
              <div className="text-3xl text-cyan mb-3">✅</div>
              <h4 className="font-medium text-lg space-grotesk">Controlled Autonomy</h4>
              <p className="text-sm text-text-secondary">
                Plan → Approve → Execute → Verify
              </p>
            </div>
          </div>
        </div>
      </section>
    </main>
  );
}