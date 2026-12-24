import {
  LayoutDashboard,
  Package,
  Brain,
  Users,
  Briefcase,
  FileText,
  Activity,
  Settings,
  HelpCircle,
  CheckSquare,
  Sparkles,
  DollarSign,
  CreditCard,
  Plug,
} from "lucide-react";

export const NAV_ITEMS = [
  {
    label: "Inventory decisions",
    items: [
      { href: "/dashboard/inventory", label: "Inventory Intelligence", icon: Package },
      { href: "/dashboard/traceability", label: "Decision Traceability", icon: Sparkles },
      { href: "/dashboard/eve", label: "EVE AI", icon: Brain, isAI: true },
      { href: "/dashboard/finance", label: "Finance", icon: DollarSign },
      { href: "/dashboard/documents", label: "Document Hub", icon: FileText },
    ],
  },
  {
    label: "Workspace tools",
    items: [
      { href: "/dashboard", label: "Operations Dashboard", icon: LayoutDashboard, exact: true },
      { href: "/dashboard/clients", label: "Clients", icon: Users },
      { href: "/dashboard/projects", label: "Projects", icon: Briefcase },
      { href: "/dashboard/tasks", label: "Tasks", icon: CheckSquare },
      { href: "/dashboard/activity", label: "Business Activity Log", icon: Activity },
    ],
  },
  {
    label: "Platform",
    items: [
      { href: "/dashboard/integrations", label: "Integrations", icon: Plug },
      { href: "/dashboard/billing", label: "Billing & Plan", icon: CreditCard },
      { href: "/dashboard/settings", label: "Settings", icon: Settings },
      { href: "/dashboard/help", label: "Help", icon: HelpCircle },
    ],
  },
];
