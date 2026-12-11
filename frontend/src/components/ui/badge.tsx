import * as React from "react"
import { cva, type VariantProps } from "class-variance-authority"
import { cn } from "@/lib/utils"

const badgeVariants = cva(
  "inline-flex items-center rounded-[var(--radius-badge)] border px-2 py-0.5 text-xs font-medium leading-4 transition-colors focus:outline-none focus:ring-2 focus:ring-ring focus:ring-offset-2",
  {
    variants: {
      variant: {
        default:
          "border-[hsl(var(--primary)/var(--badge-border-alpha))] bg-[hsl(var(--primary)/var(--badge-bg-alpha))] text-primary hover:bg-[hsl(var(--primary)/0.16)]",
        secondary:
          "border-border/75 bg-secondary text-secondary-foreground hover:bg-secondary/80",
        destructive:
          "border-[hsl(var(--destructive)/var(--badge-border-alpha))] bg-[hsl(var(--destructive)/var(--badge-bg-alpha))] text-destructive-text hover:bg-[hsl(var(--destructive)/0.16)]",
        outline: "border-border bg-transparent text-foreground",
        success:
          "border-[hsl(var(--success)/var(--badge-border-alpha))] bg-[hsl(var(--success)/var(--badge-bg-alpha))] text-success-text hover:bg-[hsl(var(--success)/0.16)]",
        warning:
          "border-[hsl(var(--warning)/var(--badge-border-alpha))] bg-[hsl(var(--warning)/var(--badge-bg-alpha))] text-warning-text hover:bg-[hsl(var(--warning)/0.16)]",
        info:
          "border-[hsl(var(--info)/var(--badge-border-alpha))] bg-[hsl(var(--info)/var(--badge-bg-alpha))] text-info-text hover:bg-[hsl(var(--info)/0.16)]",
      },
    },
    defaultVariants: {
      variant: "default",
    },
  }
)

export interface BadgeProps
  extends React.HTMLAttributes<HTMLDivElement>,
    VariantProps<typeof badgeVariants> {}

function Badge({ className, variant, ...props }: BadgeProps) {
  return (
    <div className={cn(badgeVariants({ variant }), className)} {...props} />
  )
}

export { Badge, badgeVariants }
