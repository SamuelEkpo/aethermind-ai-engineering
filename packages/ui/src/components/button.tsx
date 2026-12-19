/* AetherMind UI Button — Locked Identity */
import { cn } from "@/lib/utils";

export interface ButtonProps extends React.ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: "default" | "primary" | "secondary" | "destructive";
  size?: "default" | "sm" | "lg";
  asChild?: boolean;
}

export const Button = React.forwardRef<HTMLButtonElement, ButtonProps>(
  ({ className, variant = "default", size = "default", asChild = false, ...props }, ref) => {
    const Component = asChild ? React.forwardRef((props, ref) => <button ref={ref} {...props} />) : "button";

    let variants = "";
    let sizeClass = "";

    switch (variant) {
      case "primary":
        variants = "bg-blue text-white hover:bg-blue/90";
        break;
      case "secondary":
        variants = "border border-blue text-blue hover:bg-blue/5";
        break;
      case "destructive":
        variants = "bg-red-600 text-white hover:bg-red-700";
        break;
      default:
        variants = "bg-background text-text-primary hover:bg-gray-50";
    }

    switch (size) {
      case "sm":
        sizeClass = "text-sm py-2";
        break;
      case "lg":
        sizeClass = "text-lg py-4";
        break;
    }

    return (
      <Component
        ref={ref}
        className={cn(
          "inline-flex items-center justify-center rounded-lg text-sm font-medium",
          variants,
          sizeClass,
          "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-cyan focus-visible:ring-offset-2",
          className,
        )}
        {...props}
      />
    );
  },
);
Button.displayName = "Button";