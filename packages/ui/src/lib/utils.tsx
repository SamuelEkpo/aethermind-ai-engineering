/* AetherMind Utility Functions */
import { type clsx } from "clsx";

export type { clsx };

export function cn(...inputs: Parameters<typeof clsx>): ReturnType<typeof clsx> {
  return clsx(...inputs);
}