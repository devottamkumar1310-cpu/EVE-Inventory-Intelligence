"use client";

import { useEffect, useState, useMemo, useRef } from "react";
import { useRouter } from "next/navigation";
import { createClient } from "@/lib/supabase/client";
import { API_BASE_URL, apiFetch } from "@/lib/api";
import {
  fetchInventoryDashboard,
  uploadMasterCSVAPI,
  getHeaders,
  fetchWorkspaces,
  createWorkspace,
  type MasterImportMode,
} from "@/services/businessService";
import { track } from "@/lib/analytics";
import { useTrackOnce } from "@/lib/useTrackOnce";

import {
  Package,
  DollarSign,
  AlertTriangle,
  Upload,
  Loader2,
  TrendingUp,
  TrendingDown,
  Layers,
  ArrowLeft,
  ArrowRight,
  Plus,
  Search,
  ChevronUp,
  ChevronDown,
  Filter,
  Brain,
} from "lucide-react";
import { toast } from "sonner";
import Link from "next/link";
import { AddProductModal } from "@/components/inventory/AddProductModal";
import { ReorderCenter } from "@/components/inventory/ReorderCenter";
import { PurchasePlanner } from "@/components/inventory/PurchasePlanner";
import { RecoveryPlanner } from "@/components/inventory/RecoveryPlanner";
import { AIDisclaimer } from "@/components/ui/AIDisclaimer";
import {
  DemoImportGuardDialog,
  type DemoImportChoice,
} from "@/components/inventory/DemoImportGuardDialog";


interface ProductMetric {
  sku: string;
  name: string;
  category: string;
  stock_on_hand: number;
  unit_cost: number;
  qty_sold: number;
  revenue: number;
  profit: number;
  margin_percent: number;
  gmroi?: number;
  sell_through_rate?: number;
  inventory_turnover?: number;
}

interface InventoryDashboardData {
  total_inventory_value: number;
  total_items_count: number;
  low_stock_count: number;
  best_sellers: ProductMetric[];
  worst_sellers: ProductMetric[];
  product_metrics: ProductMetric[];
}

interface AlertData {
  low_stock: Array<{
    sku: string;
    name: string;
    category: string;
    stock_on_hand: number;
    reorder_point: number;
    shortage: number;
    avg_daily_sales?: number;
    days_of_supply?: number | null;
    lead_time_days?: number | null;
    revenue_at_risk?: number | null;
    unit_cost?: number;
    supplier_name?: string | null;
    recommended_order_qty?: number;
  }>;
  dead_stock: Array<{
    sku: string;
    name: string;
    category: string;
    stock_on_hand: number;
    estimated_value: number;
    monthly_carrying_cost?: number;
    days_since_last_sale?: number | null;
  }>;
  low_stock_count: number;
  dead_stock_count: number;
  total_revenue_at_risk?: number;
  total_capital_locked?: number;
  total_recommended_order_units?: number;
}

interface RecommendationTraceSummary {
  id: string;
  recommendation_type: string;
  confidence_score: number;
  related_skus?: string[] | null;
  status?: string;
}

type SortField = "stock_on_hand" | "qty_sold" | "revenue" | "margin_percent" | "profit";
type SortDir = "asc" | "desc";
type TabId = "reorder_center" | "all" | "reorder" | "dead";

export default function InventoryDashboardPage() {
  const [data, setData] = useState<InventoryDashboardData | null>(null);
  const [alerts, setAlerts] = useState<AlertData | null>(null);
  const [traces, setTraces] = useState<RecommendationTraceSummary[]>([]);
  const [sessionSkuStatus, setSessionSkuStatus] = useState<Record<string, "ORDERED" | "IGNORED">>({});
  const [loading, setLoading] = useState(true);
  const [sessionToken, setSessionToken] = useState<string>("");
  const [uploadingMaster, setUploadingMaster] = useState(false);
  // Demo-import guard: the chosen file is held here until the merchant decides
  // where it should land, so they never have to re-select it.
  const [showDemoGuard, setShowDemoGuard] = useState(false);
  const [checkingWorkspace, setCheckingWorkspace] = useState(false);
  /** Synchronous re-entry lock — see handleFileUpload for why state won't do. */
  const importInFlightRef = useRef(false);
  const [pendingFile, setPendingFile] = useState<File | null>(null);
  const [demoWorkspaceName, setDemoWorkspaceName] = useState("");
  const [guardBusy, setGuardBusy] = useState<DemoImportChoice | null>(null);
  const [guardError, setGuardError] = useState<string | null>(null);
  const [search, setSearch] = useState("");
  const [categoryFilter, setCategoryFilter] = useState("All");
  const [sortField, setSortField] = useState<SortField>("revenue");
  const [sortDir, setSortDir] = useState<SortDir>("desc");
  const [activeTab, setActiveTab] = useState<TabId>("reorder_center");
  const [isAddModalOpen, setIsAddModalOpen] = useState(false);
  const [showImportSummary, setShowImportSummary] = useState(false);
  const [importSummary, setImportSummary] = useState<{
    status: "success" | "error";
    type: "inventory" | "sales" | "costs" | "master";
    total_rows: number;
    valid_rows: number;
    invalid_rows: number;
    duplicate_rows: number;
    processed_count?: number;
    missing_columns: string[];
    errors: Array<{ row: number; column: string; value: any; message: string }>;
  } | null>(null);
  const router = useRouter();

  const loadData = async (token: string) => {
    try {
      const [dbData, alertRes, tracesRes] = await Promise.all([
        fetchInventoryDashboard(token),
        apiFetch(`${API_BASE_URL}/api/inventory/alerts`, {
          headers: getHeaders(token),
        }),
        apiFetch(`${API_BASE_URL}/api/recommendations?limit=100`, {
          headers: getHeaders(token),
        }),
      ]);
      setData(dbData);
      if (alertRes.ok) {
        const alertData = await alertRes.json();
        setAlerts(alertData);
      }
      if (tracesRes.ok) {
        const traceData = await tracesRes.json();
        setTraces(Array.isArray(traceData) ? traceData : []);
      }
    } catch {
      toast.error("Inventory synchronization in progress. Please wait.");
    }
  };

  useEffect(() => {
    async function init() {
      const supabase = createClient();
      const { data: { session } } = await supabase.auth.getSession();
      if (!session) { router.push("/login"); return; }
      setSessionToken(session.access_token);
      const activeWorkspace = localStorage.getItem("active_workspace_id");
      if (activeWorkspace) await loadData(session.access_token);
      setLoading(false);
    }
    init();
  }, [router]);

  /**
   * Entry point for both upload controls.
   *
   * A workspace still holding seeded demo data is intercepted here: importing a
   * real catalogue into it would upsert the merchant's SKUs alongside the demo
   * brand's and silently corrupt every metric on the page. The file is held and
   * the merchant chooses a destination first.
   */
  const handleFileUpload = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    // Reset the input immediately: without this, re-picking the same file after
    // cancelling the dialog fires no change event and the control looks dead.
    e.target.value = "";
    if (!file) return;
    if (!file.name.endsWith(".csv")) { toast.error("Only CSV files are supported."); return; }

    // A ref, not state: setState is async, so two clicks landing in the same
    // tick would both pass a state-based check and start two concurrent
    // imports. The importer appends sales rows rather than upserting them, so
    // a double import silently doubles sales velocity — and with it every
    // days-of-cover, stockout date and reorder quantity on the page.
    if (importInFlightRef.current || showDemoGuard) return;
    importInFlightRef.current = true;
    setCheckingWorkspace(true);

    try {
      const activeId = localStorage.getItem("active_workspace_id");
      let demo: { id: string; name: string } | null = null;
      try {
        const workspaces = await fetchWorkspaces(sessionToken);
        const active = workspaces.find((w) => w.id === activeId);
        if (active?.is_demo) demo = { id: active.id, name: active.name };
      } catch {
        // A workspace lookup failure must not block the import. Falling through
        // to a normal merge matches the behaviour before this guard existed.
      }

      if (demo) {
        setPendingFile(file);
        setDemoWorkspaceName(demo.name);
        setGuardError(null);
        setGuardBusy(null);
        setShowDemoGuard(true);
        // The dialog owns the file now; its own buttons gate re-entry.
        return;
      }

      await performUpload(file, "merge");
    } finally {
      importInFlightRef.current = false;
      setCheckingWorkspace(false);
    }
  };

  /** Resolves the merchant's choice from the demo guard dialog. */
  const handleDemoImportChoice = async (choice: DemoImportChoice, brandName: string) => {
    const file = pendingFile;
    if (!file) return;
    if (importInFlightRef.current) return;
    importInFlightRef.current = true;
    setGuardError(null);
    setGuardBusy(choice);

    // Only meaningful on the create path: tells the failure handler that a
    // workspace now exists and the merchant has been moved into it.
    let createdWorkspace = false;

    try {
      if (choice === "create_workspace") {
        const newId = await createWorkspace(sessionToken, brandName);
        // getHeaders() reads this on every call, so the import below — and the
        // dashboard reload after it — target the new workspace, not the demo.
        localStorage.setItem("active_workspace_id", newId);
        createdWorkspace = true;
        track("workspace_created", { source: "demo_import_guard", workspace_id: newId });
      }

      setShowDemoGuard(false);
      setPendingFile(null);
      setGuardBusy(null);
      // A brand-new workspace is empty, so a merge into it is already clean.
      const ok = await performUpload(file, choice === "replace_demo" ? "replace" : "merge");

      // Either way the merchant has been moved to a different workspace, so say
      // so. Without this they are silently relocated and left to work out on
      // their own where the demo brand they were just looking at went.
      if (createdWorkspace) {
        if (ok) {
          toast.success(`You're now in "${brandName}"`, {
            description: "Your catalogue was imported here. The demo brand is still available in the workspace switcher.",
            duration: 8000,
          });
        } else {
          toast.info(`Workspace "${brandName}" is ready but empty`, {
            description: "Your import didn't go through. Upload your CSV again to fill it — your demo workspace is untouched in the workspace switcher.",
            duration: 12000,
          });
        }
      }
    } catch (err: any) {
      // createWorkspace failed, so nothing has moved. The dialog stays open with
      // the file still held and the merchant can retry or pick the other route.
      setGuardBusy(null);
      setGuardError(err?.message || "Something went wrong. Please try again.");
    } finally {
      importInFlightRef.current = false;
    }
  };

  /**
   * Covers the whole import span — the workspace check as well as the request —
   * so the control cannot be re-triggered during the lookup that precedes it.
   */
  const importBusy = uploadingMaster || checkingWorkspace;

  const cancelDemoImport = () => {
    setShowDemoGuard(false);
    setPendingFile(null);
    setGuardBusy(null);
    setGuardError(null);
  };

  /** Returns true if the catalogue actually landed, so callers can recover. */
  const performUpload = async (file: File, mode: MasterImportMode): Promise<boolean> => {
    // The workspace this import is going to, captured BEFORE the request. The
    // active workspace can change mid-upload (another tab, or the switcher), and
    // re-reading it afterwards would stamp the analysis run with the wrong org.
    const targetOrgId = localStorage.getItem("active_workspace_id");

    const toastId = toast.loading(`Uploading Master CSV...`);
    setUploadingMaster(true);
    // Only file SIZE is measured — never the contents.
    const fileSizeKb = Math.round(file.size / 1024);
    const uploadStartedAt = Date.now();
    track("csv_upload_started", { file_size_kb: fileSizeKb, mode });
    try {
      const result = await uploadMasterCSVAPI(sessionToken, file, mode);
      track("csv_upload_completed", {
        row_count: result?.total_rows ?? null,
        valid_row_count: result?.valid_rows ?? null,
        invalid_row_count: result?.invalid_rows ?? null,
        file_size_kb: fileSizeKb,
        upload_duration_ms: Date.now() - uploadStartedAt,
        success: true,
      });
      toast.success(`Master file processed!`, { id: toastId });
      setImportSummary({ ...result, type: "master" });
      setShowImportSummary(true);
      // Trigger proactive analysis banner, pinned to the org we just imported
      // into rather than whatever is active by the time this resolves.
      if (targetOrgId) {
        localStorage.setItem("eve_analysis_pending", "1");
        localStorage.setItem("eve_analysis_org_id", targetOrgId);
        // Force layout to re-read localStorage by dispatching a storage event
        window.dispatchEvent(new Event("eve_analysis_started"));
      }
      await loadData(sessionToken);
      return true;
    } catch (err: any) {
      let parsedSummary = null;
      try {
        parsedSummary = JSON.parse(err.message);
      } catch {}
      
      // Upload failures are the single biggest activation drop-off, so the
      // reason is captured explicitly rather than inferred from a funnel gap.
      // missing_columns are CSV *header* names, not row data.
      track("csv_upload_failed", {
        missing_columns: parsedSummary?.missing_columns ?? null,
        error_type: parsedSummary?.missing_columns?.length ? "missing_columns" : "parse_or_server_error",
        file_size_kb: fileSizeKb,
        upload_duration_ms: Date.now() - uploadStartedAt,
        success: false,
      });

      if (parsedSummary && parsedSummary.status === "error") {
        setImportSummary({ ...parsedSummary, type: "master" });
        setShowImportSummary(true);
        toast.dismiss(toastId);
      } else {
        toast.error("Data synchronization failed. Please review your CSV structure.", { id: toastId });
      }
      return false;
    } finally {
      setUploadingMaster(false);
      // The file input is cleared in handleFileUpload, before the guard runs.
    }
  };

  const downloadTemplate = () => {
    // Real newlines. These were escaped as "\\n", which emitted a single line
    // containing the literal characters backslash-n — every downloaded template
    // was an unusable one-row file that failed on import.
    const headers = [
      "sku,name,category,stock_on_hand,lead_time_days,unit_cost,selling_price,date,sales_quantity",
      "SKU-001,Premium Top,Tops,80,10,15.50,45.00,2026-06-01,2",
      "",
    ].join("\n");
    const filename = "master_template.csv";
    const blob = new Blob([headers], { type: "text/csv;charset=utf-8;" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.setAttribute("href", url);
    link.setAttribute("download", filename);
    link.style.visibility = "hidden";
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
  };

  const categories = useMemo(() => {
    const cats = new Set((data?.product_metrics || []).map((p) => p.category));
    return ["All", ...Array.from(cats).sort()];
  }, [data]);

  const filteredAndSorted = useMemo(() => {
    let products = data?.product_metrics || [];
    if (search) {
      const q = search.toLowerCase();
      products = products.filter(
        (p) => p.sku.toLowerCase().includes(q) || p.name.toLowerCase().includes(q)
      );
    }
    if (categoryFilter !== "All") {
      products = products.filter((p) => p.category === categoryFilter);
    }
    return [...products].sort((a, b) => {
      const dir = sortDir === "desc" ? -1 : 1;
      return (a[sortField] - b[sortField]) * dir;
    });
  }, [data, search, categoryFilter, sortField, sortDir]);

  // Page view fires once per mount (StrictMode-safe).
  useTrackOnce("inventory_page_viewed");

  // Activation moment: the first time a user sees real risk or dead-stock
  // numbers, not merely a rendered page. This is the denominator for
  // "activated user". Counts only — no SKU names, no capital values.
  const deadStockCount = alerts?.dead_stock?.length ?? 0;
  const lowStockCount = alerts?.low_stock?.length ?? 0;
  useTrackOnce(
    "recommendations_viewed",
    { dead_stock_count: deadStockCount, low_stock_count: lowStockCount },
    Boolean(alerts) && (deadStockCount > 0 || lowStockCount > 0)
  );

  // Declared unconditionally (before the loading/empty-state early returns below) so
  // this hook always runs in the same order on every render — placing it after those
  // early returns caused a "rendered more hooks than previous render" crash.
  const confidenceBySku = useMemo(() => {
    const map: Record<string, { score: number; traceId: string }> = {};
    for (const t of traces) {
      if (!["reorder", "low_stock"].includes((t.recommendation_type || "").toLowerCase())) continue;
      for (const sku of t.related_skus || []) {
        const existing = map[sku];
        if (!existing) {
          map[sku] = { score: Math.round(t.confidence_score * (t.confidence_score <= 1 ? 100 : 1)), traceId: t.id };
        }
      }
    }
    return map;
  }, [traces]);

  // Hydrate session status from what's actually persisted (RecommendationTrace.status),
  // so a page refresh reflects real backend state instead of resetting every SKU to
  // "pending" — without clobbering an action just taken this session.
  useEffect(() => {
    if (traces.length === 0) return;
    setSessionSkuStatus((prev) => {
      const next = { ...prev };
      for (const t of traces) {
        const mapped = t.status === "Completed" ? "ORDERED" : t.status === "Dismissed" ? "IGNORED" : null;
        if (!mapped) continue;
        for (const sku of t.related_skus || []) {
          if (!next[sku]) next[sku] = mapped;
        }
      }
      return next;
    });
  }, [traces]);

  const toggleSort = (field: SortField) => {
    if (sortField === field) setSortDir((d) => (d === "desc" ? "asc" : "desc"));
    else { setSortField(field); setSortDir("desc"); }
  };

  const SortIcon = ({ field }: { field: SortField }) => {
    if (sortField !== field) return <ChevronDown size={12} className="text-muted-foreground opacity-40" />;
    return sortDir === "desc"
      ? <ChevronDown size={12} className="text-indigo-500" />
      : <ChevronUp size={12} className="text-indigo-500" />;
  };

  const activeWorkspace = typeof window !== "undefined" ? localStorage.getItem("active_workspace_id") : null;

  if (loading) {
    return (
      <main className="p-6 max-w-[1600px] mx-auto w-full space-y-6 animate-pulse">
        {/* Header Skeleton */}
        <div className="flex flex-col md:flex-row md:items-center md:justify-between gap-4">
          <div className="space-y-2 w-full md:w-1/3">
            <div className="h-7 bg-slate-200 rounded w-3/4" />
            <div className="h-4 bg-secondary rounded w-1/2" />
          </div>
          <div className="h-10 bg-secondary rounded-lg w-32" />
        </div>

        {/* CSV Import Grid Skeleton */}
        <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
          {[1, 2, 3].map((i) => (
            <div key={i} className="bg-card p-4 rounded-xl border border-border shadow-sm h-36 flex flex-col justify-between">
              <div className="h-8 w-8 bg-secondary rounded-lg" />
              <div className="h-4 bg-secondary rounded w-3/4" />
              <div className="h-8 bg-secondary border border-border rounded-lg w-full" />
            </div>
          ))}
        </div>

        {/* KPI Cards Skeleton */}
        <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
          {[1, 2, 3].map((i) => (
            <div key={i} className="bg-card p-5 rounded-xl border border-border shadow-sm h-28 flex items-center justify-between">
              <div className="space-y-3 w-1/2">
                <div className="h-3 bg-secondary rounded w-3/4" />
                <div className="h-8 bg-slate-300 rounded w-full" />
              </div>
              <div className="h-12 w-12 bg-secondary rounded-full" />
            </div>
          ))}
        </div>

        {/* Best & Worst Sellers Tables Skeleton */}
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
          <div className="h-60 bg-card rounded-xl border border-border shadow-sm" />
          <div className="h-60 bg-card rounded-xl border border-border shadow-sm" />
        </div>

        {/* Main Product Table Skeleton */}
        <div className="h-96 bg-card rounded-xl border border-border shadow-sm" />
      </main>
    );
  }

  if (!activeWorkspace) {
    return (
      <div className="p-6 max-w-2xl mx-auto text-center space-y-6 mt-12 bg-card rounded-xl border border-border shadow-md">
        <div className="h-12 w-12 bg-amber-50 text-amber-600 rounded-full flex items-center justify-center mx-auto">
          <AlertTriangle size={24} />
        </div>
        <h2 className="text-xl font-bold text-foreground">No Active Workspace</h2>
        <p className="text-muted-foreground text-sm">Please select or create a workspace first.</p>
      </div>
    );
  }

  const noData = !data || !data.product_metrics || data.product_metrics.length === 0;

  if (noData) {
    return (
      <main className="p-6 max-w-[1600px] mx-auto w-full space-y-8 transition-colors duration-200">
        {/* Header */}
        <div className="flex flex-col md:flex-row md:items-center md:justify-between gap-4">
          <div className="space-y-1">
            <h1 className="text-3xl font-black tracking-tight text-foreground">Inventory Intelligence</h1>
            <p className="text-muted-foreground text-sm">Optimize safety stock, predict run-out periods, and protect margins.</p>
          </div>
        </div>

        {/* Empty Onboarding State */}
        <div className="bg-card/40 backdrop-blur-md rounded-3xl border border-border shadow-xl p-8 md:p-12 text-center max-w-4xl mx-auto space-y-8 relative overflow-hidden">
          <div className="absolute -top-24 -left-24 w-48 h-48 bg-indigo-500/10 rounded-full blur-3xl pointer-events-none" />
          <div className="absolute -bottom-24 -right-24 w-48 h-48 bg-purple-500/10 rounded-full blur-3xl pointer-events-none" />

          <div className="flex justify-center">
            <div className="h-16 w-16 bg-indigo-600/15 text-indigo-500 rounded-2xl flex items-center justify-center">
              <Package size={32} />
            </div>
          </div>

          <div className="space-y-3 max-w-xl mx-auto">
            <h2 className="text-2xl font-bold text-foreground">Set Up Your Inventory Dashboard</h2>
            <p className="text-muted-foreground text-sm leading-relaxed">
              We need inventory data to track stock levels, calculate dead stock, and suggest safety reorders. Start by uploading a master CSV or explore with a preloaded demo workspace.
            </p>
          </div>

          {/* Three-step visual onboarding guide */}
          <div className="grid md:grid-cols-3 gap-6 max-w-3xl mx-auto pt-4 text-left">
            <div className="p-5 bg-card border border-border rounded-2xl space-y-2">
              <div className="h-8 w-8 bg-indigo-500/10 text-indigo-700 dark:text-indigo-300 rounded-lg flex items-center justify-center font-bold text-sm">1</div>
              <h4 className="font-bold text-foreground text-sm">Upload your Shopify export</h4>
              {/* One path, not two. Offering "Shopify export OR our template"
                  presented two incompatible schemas as equivalent choices and
                  stalled users at the single most important step. The template
                  remains available as a fallback below. */}
              <p className="text-muted-foreground text-xs leading-relaxed">
                Shopify admin &rarr; Products &rarr; Export. Upload the file exactly as it
                downloads — no editing, no renaming columns.
              </p>
            </div>
            <div className="p-5 bg-card border border-border rounded-2xl space-y-2">
              <div className="h-8 w-8 bg-violet-500/10 text-violet-700 dark:text-violet-300 rounded-lg flex items-center justify-center font-bold text-sm">2</div>
              <h4 className="font-bold text-foreground text-sm">Get Live Insights</h4>
              <p className="text-muted-foreground text-xs leading-relaxed">
                See stockout risks, capital tied up in dead stock, best sellers, and gross margins instantly.
              </p>
            </div>
            <div className="p-5 bg-card border border-border rounded-2xl space-y-2">
              <div className="h-8 w-8 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300 rounded-lg flex items-center justify-center font-bold text-sm">3</div>
              <h4 className="font-bold text-foreground text-sm">Take Smart Action</h4>
              <p className="text-muted-foreground text-xs leading-relaxed">
                Let EVE generate restocking purchase orders, price adjustments, and supplier requests.
              </p>
            </div>
          </div>

          {/* Call to Actions */}
          <div className="flex flex-col sm:flex-row items-center justify-center gap-4 pt-4 max-w-md mx-auto">
            <label className="w-full inline-flex items-center justify-center gap-2 py-3 px-4 border border-dashed border-indigo-500/40 hover:border-indigo-500 bg-indigo-500/10 hover:bg-indigo-500/20 text-indigo-700 dark:text-indigo-300 rounded-xl text-sm font-semibold cursor-pointer transition-all text-center">
              {importBusy ? <Loader2 className="animate-spin h-4 w-4" /> : <Upload size={16} />}
              <span>{importBusy ? "Uploading..." : "Upload Master CSV"}</span>
              <input
                type="file"
                accept=".csv"
                className="hidden"
                disabled={importBusy}
                onChange={(e) => handleFileUpload(e)}
              />
            </label>
            <button
              onClick={downloadTemplate}
              className="w-full py-3 px-4 border border-border hover:bg-secondary rounded-xl text-sm font-semibold transition-colors text-muted-foreground hover:text-foreground"
            >
              Download Template
            </button>
          </div>
        </div>

        <DemoImportGuardDialog
          open={showDemoGuard}
          fileName={pendingFile?.name ?? null}
          demoWorkspaceName={demoWorkspaceName}
          busy={guardBusy}
          error={guardError}
          onChoose={handleDemoImportChoice}
          onCancel={cancelDemoImport}
        />
      </main>
    );
  }

  const lowStockProductsAll = alerts?.low_stock || [];
  // SKUs marked "Ordered" this session are excluded from outstanding-risk tiles so the
  // KPI strip reflects the action just taken instead of staying frozen at pre-action values.
  const lowStockProducts = lowStockProductsAll.filter((item) => sessionSkuStatus[item.sku] !== "ORDERED");
  const deadStockProducts = alerts?.dead_stock || [];
  const recommendedOrderUnits = alerts?.total_recommended_order_units ??
    lowStockProducts.reduce((sum, item) => sum + (item.recommended_order_qty ?? Math.max(0, item.shortage)), 0);
  const deadStockCapital = deadStockProducts.reduce((sum, item) => sum + item.estimated_value, 0);
  const topLowStockSkus = lowStockProducts.slice(0, 2).map((item) => item.sku).join(" and ");
  const topDeadStockSkus = deadStockProducts.slice(0, 3).map((item) => item.sku).join(", ");
  const totalRevenueAtRisk = lowStockProducts.reduce((s, i) => s + (i.revenue_at_risk ?? 0), 0);
  const criticalStockouts = lowStockProducts.filter((i) => i.days_of_supply !== null && i.days_of_supply !== undefined && i.days_of_supply < (i.lead_time_days ?? 14));
  const outOfStock = lowStockProducts.filter((i) => i.stock_on_hand === 0);

  const tabs: { id: TabId; label: string; count?: number }[] = [
    { id: "reorder_center", label: "Reorder Center", count: lowStockProducts.length },
    { id: "all", label: "All Products", count: data?.product_metrics?.length },
    { id: "reorder", label: "Reorder Alerts", count: lowStockProducts.length },
    { id: "dead", label: "Dead Stock", count: alerts?.dead_stock_count },
  ];

  const stockoutInsight = lowStockProducts.length > 0
    ? (() => {
        const parts: string[] = [];
        if (outOfStock.length > 0) {
          parts.push(`${outOfStock.length} SKU${outOfStock.length > 1 ? "s are" : " is"} already out of stock and generating zero revenue right now.`);
        }
        if (criticalStockouts.length > 0) {
          parts.push(`${criticalStockouts.length} product${criticalStockouts.length > 1 ? "s" : ""} will run out before replenishment can arrive based on current lead times.`);
        }
        if (totalRevenueAtRisk > 0) {
          parts.push(`Projected revenue at risk: $${totalRevenueAtRisk.toLocaleString(undefined, { maximumFractionDigits: 0 })}.`);
        }
        parts.push(`Prioritize immediate purchase orders for ${topLowStockSkus || "the highest-risk SKUs"}.`);
        return parts.join(" ");
      })()
    : "Stock coverage is healthy. No products are below reorder point. Maintain current replenishment cadence.";

  const deadStockInsight = deadStockProducts.length > 0
    ? (() => {
        const monthlyCost = deadStockProducts.reduce((s, i) => s + (i.monthly_carrying_cost ?? 0), 0);
        const oldest = deadStockProducts.find((i) => i.days_since_last_sale != null);
        let insight = `${deadStockProducts.length} SKU${deadStockProducts.length > 1 ? "s have" : " has"} had no sales in the last 30 days, tying up $${deadStockCapital.toLocaleString(undefined, { maximumFractionDigits: 0 })} in capital.`;
        if (monthlyCost > 0) insight += ` Carrying cost is approximately $${monthlyCost.toLocaleString(undefined, { maximumFractionDigits: 0 })}/month.`;
        if (oldest) insight += ` ${oldest.name} has been unsold for ${oldest.days_since_last_sale}+ days.`;
        insight += ` Initiate markdown, bundle, or liquidation for ${topDeadStockSkus || "the oldest SKUs"} to recover cash and free warehouse capacity.`;
        return insight;
      })()
    : "No dead stock detected. All products have recent sales activity — capital is not trapped in non-moving inventory.";

  return (
    <main className="min-h-screen bg-background p-6 md:p-8 max-w-[1600px] mx-auto w-full space-y-8 transition-colors duration-200">
      
      {/* Executive Header */}
      <div className="flex flex-col md:flex-row md:items-center md:justify-between gap-4 border-b border-border pb-6">
        <div className="space-y-1">
          <div className="flex items-center gap-2">
            <Link href="/dashboard" className="text-xs font-semibold text-muted-foreground hover:text-foreground transition-colors flex items-center gap-1">
              <ArrowLeft size={14} /> Operational Dashboard
            </Link>
            <span className="text-muted-foreground/40">•</span>
            <span className="text-xs font-medium text-muted-foreground">Inventory Intelligence</span>
          </div>
          <h1 className="text-3xl font-bold tracking-tight text-foreground">Inventory Intelligence</h1>
          <p className="text-xs md:text-sm text-muted-foreground">
            Monitor stock levels, profitability metrics, demand velocity, and capital lockup risks in real time.
          </p>
        </div>

        <div className="flex items-center gap-3">
          <button
            onClick={() => setIsAddModalOpen(true)}
            className="inline-flex items-center gap-2 px-4 py-2 bg-primary text-primary-foreground rounded-xl text-xs font-semibold shadow-xs hover:bg-primary/90 transition-all cursor-pointer add-product-btn"
          >
            <Plus size={16} /> Add Product
          </button>
        </div>
      </div>

      {/* Executive Summary KPI Strip */}
      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-5">
        {/* Card 1: Inventory Value */}
        <div className="bg-card p-5 rounded-xl border border-border shadow-xs hover:border-primary/30 transition-all flex items-center justify-between">
          <div>
            <p className="text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">Inventory Value (COGS)</p>
            <p className="text-3xl font-bold tracking-tight text-foreground mt-2">
              ${(data?.total_inventory_value || 0).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
            </p>
            <p className="text-[11px] text-muted-foreground mt-1">Total cost of stock on hand</p>
          </div>
          <div className="p-2.5 bg-emerald-500/10 text-emerald-600 dark:text-emerald-400 rounded-xl">
            <DollarSign size={20} />
          </div>
        </div>

        {/* Card 2: Low Stock SKUs */}
        <div className="bg-card p-5 rounded-xl border border-border shadow-xs hover:border-primary/30 transition-all flex items-center justify-between">
          <div>
            <p className="text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">Low Stock SKUs</p>
            <p className="text-3xl font-bold tracking-tight text-foreground mt-2">
              {lowStockProducts.length || 0}
            </p>
            <p className="text-[11px] text-muted-foreground mt-1">
              {(lowStockProducts.length || 0) > 0
                ? outOfStock.length > 0
                  ? `${outOfStock.length} SKU${outOfStock.length > 1 ? "s" : ""} out of stock`
                  : `${criticalStockouts.length} stockout risk SKUs`
                : "All stock levels healthy"}
            </p>
          </div>
          <div className={`p-2.5 rounded-xl ${(lowStockProducts.length || 0) > 0 ? "bg-amber-500/10 text-amber-600 dark:text-amber-400" : "bg-muted text-muted-foreground"}`}>
            <AlertTriangle size={20} />
          </div>
        </div>

        {/* Card 3: Revenue at Risk */}
        <div className="bg-card p-5 rounded-xl border border-border shadow-xs hover:border-primary/30 transition-all flex items-center justify-between">
          <div>
            <p className="text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">Revenue at Risk</p>
            <p className="text-3xl font-bold tracking-tight text-rose-600 dark:text-rose-400 mt-2">
              {totalRevenueAtRisk > 0
                ? `$${totalRevenueAtRisk.toLocaleString(undefined, { maximumFractionDigits: 0 })}`
                : alerts?.dead_stock_count && alerts.dead_stock_count > 0
                  ? `$${deadStockCapital.toLocaleString(undefined, { maximumFractionDigits: 0 })}`
                  : "$0"}
            </p>
            <p className="text-[11px] text-muted-foreground mt-1">
              {totalRevenueAtRisk > 0
                ? "Projected gap vs lead times"
                : "Capital locked in dead stock"}
            </p>
          </div>
          <div className={`p-2.5 rounded-xl ${totalRevenueAtRisk > 0 ? "bg-rose-500/10 text-rose-600 dark:text-rose-400" : "bg-muted text-muted-foreground"}`}>
            <Package size={20} />
          </div>
        </div>

        {/* Card 4: Reorder Recommendations */}
        <div className="bg-card p-5 rounded-xl border border-border shadow-xs hover:border-primary/30 transition-all flex items-center justify-between">
          <div>
            <p className="text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">Reorder Action Plan</p>
            <p className="text-3xl font-bold tracking-tight text-foreground mt-2">
              {lowStockProducts.length}
            </p>
            <p className="text-[11px] text-muted-foreground mt-1">
              {recommendedOrderUnits.toLocaleString() || 0} units to reorder — matches Reorder Center below
            </p>
          </div>
          <div className="p-2.5 bg-indigo-500/10 text-indigo-600 dark:text-indigo-400 rounded-xl">
            <TrendingUp size={20} />
          </div>
        </div>
      </div>

      {/* Executive Summary Cards & Data Ingestion Section */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
        {/* Left: Summary Insights */}
        <div className="lg:col-span-2 bg-card p-6 rounded-xl border border-border shadow-xs flex flex-col justify-between">
          <div className="space-y-4">
            <div className="flex items-center justify-between">
              <h3 className="text-xs font-semibold uppercase tracking-wider text-muted-foreground flex items-center gap-2">
                <Brain size={16} className="text-primary" /> EVE Inventory Intelligence Brief
              </h3>
            </div>
            <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
              <div className="p-4 bg-muted/40 rounded-xl border border-border space-y-2 flex flex-col justify-between">
                <div>
                  <span className="text-xs font-semibold text-foreground flex items-center gap-1.5">
                    ⚠️ Stockout Vulnerability
                  </span>
                  <p className="text-xs text-muted-foreground leading-relaxed mt-1.5">
                    {stockoutInsight}
                  </p>
                </div>
                {(lowStockProducts.length || 0) > 0 && (
                  <Link href="/dashboard/traceability?type=low_stock" className="text-xs font-semibold text-primary hover:underline flex items-center gap-1 mt-3">
                    Audit Decision Reasoning <ArrowRight size={12} />
                  </Link>
                )}
              </div>
              <div className="p-4 bg-muted/40 rounded-xl border border-border space-y-2 flex flex-col justify-between">
                <div>
                  <span className="text-xs font-semibold text-foreground flex items-center gap-1.5">
                    ❄️ Non-Moving Capital
                  </span>
                  <p className="text-xs text-muted-foreground leading-relaxed mt-1.5">
                    {deadStockInsight}
                  </p>
                </div>
                {(alerts?.dead_stock_count || 0) > 0 && (
                  <Link href="/dashboard/traceability?type=dead_stock" className="text-xs font-semibold text-primary hover:underline flex items-center gap-1 mt-3">
                    Audit Decision Reasoning <ArrowRight size={12} />
                  </Link>
                )}
              </div>
            </div>
            {/* AI Product Governance Disclaimer */}
            <AIDisclaimer className="mt-4" />
          </div>
          <div className="pt-4 border-t border-border flex flex-wrap items-center justify-between text-xs mt-4 gap-2">
            <div className="flex items-center gap-3">
              <Link href="/dashboard/eve" className="font-semibold text-primary hover:underline flex items-center gap-1 transition-colors">
                Consult EVE AI →
              </Link>
              <span className="text-muted-foreground/40">•</span>
              <Link href="/dashboard/finance" className="font-semibold text-emerald-600 dark:text-emerald-400 hover:underline flex items-center gap-1 transition-colors">
                View Inventory Carrying Cost →
              </Link>
            </div>
          </div>
        </div>

        {/* Right: Spreadsheet Ingestion Dropzone */}
        <div className="bg-card p-6 rounded-xl border border-border shadow-xs flex flex-col justify-between">
          <div className="space-y-2">
            <div className="flex items-center justify-between">
              <h3 className="text-xs font-semibold uppercase tracking-wider text-muted-foreground flex items-center gap-2">
                <Upload size={16} className="text-primary" /> Master CSV Ingestion
              </h3>
              <Link href="/dashboard/documents" className="text-[11px] text-primary hover:underline font-semibold">
                Document Hub →
              </Link>
            </div>
            <p className="text-xs text-muted-foreground leading-relaxed">
              Upload your inventory ledger or Shopify export CSV. EVE automatically parses columns, reconciles quantities, and updates metrics.
            </p>
          </div>
          <div className="space-y-3 pt-4">
            <div className="flex items-center justify-between text-xs">
              <span className="text-muted-foreground">Standard Master CSV format:</span>
              <button
                type="button"
                onClick={downloadTemplate}
                className="text-primary font-semibold hover:underline cursor-pointer outline-none"
              >
                Download Template
              </button>
            </div>
            <label className="flex items-center justify-center gap-2 w-full py-2.5 px-3 border border-dashed border-border hover:border-primary/40 bg-muted/30 hover:bg-muted/60 rounded-xl text-xs font-semibold text-muted-foreground hover:text-foreground cursor-pointer transition-all">
              {importBusy
                ? <Loader2 className="animate-spin h-4 w-4 text-primary" />
                : <Upload size={14} className="text-muted-foreground" />}
              <span>{importBusy ? "Processing spreadsheet..." : "Upload Master CSV"}</span>
              <input
                type="file"
                accept=".csv"
                className="hidden"
                disabled={importBusy}
                onChange={(e) => handleFileUpload(e)}
              />
            </label>
          </div>
        </div>
      </div>

      {/* Best & Worst Sellers */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        {/* Best Sellers */}
        <div className="bg-card rounded-xl border border-border shadow-sm overflow-hidden">
          <div className="bg-background px-4 py-3 border-b border-border flex items-center justify-between">
            <span className="flex items-center gap-1.5 text-emerald-700 text-sm font-semibold">
              <TrendingUp size={15} /> Best Sellers
            </span>
            <span className="text-[10px] text-muted-foreground uppercase tracking-wider font-semibold">By Units Sold</span>
          </div>
          <div className="overflow-x-auto w-full scrollbar-thin">
            <table className="w-full text-sm">
              <thead className="bg-card border-b border-border text-muted-foreground text-xs uppercase font-semibold">
                <tr>
                  <th className="px-4 py-2 text-left">SKU</th>
                  <th className="px-4 py-2 text-left">Name</th>
                  <th className="px-4 py-2 text-right">Sold</th>
                  <th className="px-4 py-2 text-right">Revenue</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border">
                {data?.best_sellers?.map((p) => (
                  <tr key={p.sku} className="hover:bg-secondary/40">
                    <td className="px-4 py-2.5 font-mono text-xs text-muted-foreground">{p.sku}</td>
                    <td className="px-4 py-2.5 font-medium text-foreground">{p.name}</td>
                    <td className="px-4 py-2.5 text-right font-bold text-foreground">{p.qty_sold.toLocaleString()}</td>
                    <td className="px-4 py-2.5 text-right font-medium text-emerald-600">${p.revenue.toLocaleString()}</td>
                  </tr>
                ))}
                {!data?.best_sellers?.length && (
                  <tr><td colSpan={4} className="px-4 py-8 text-center text-muted-foreground italic">No sales data yet.</td></tr>
                )}
              </tbody>
            </table>
          </div>
        </div>

        {/* Worst Sellers */}
        <div className="bg-card rounded-xl border border-border shadow-sm overflow-hidden">
          <div className="bg-background px-4 py-3 border-b border-border flex items-center justify-between">
            <span className="flex items-center gap-1.5 text-red-700 text-sm font-semibold">
              <TrendingDown size={15} /> Lowest Sellers
            </span>
            <span className="text-[10px] text-muted-foreground uppercase tracking-wider font-semibold">By Units Sold</span>
          </div>
          <div className="overflow-x-auto w-full scrollbar-thin">
            <table className="w-full text-sm">
              <thead className="bg-card border-b border-border text-muted-foreground text-xs uppercase font-semibold">
                <tr>
                  <th className="px-4 py-2 text-left">SKU</th>
                  <th className="px-4 py-2 text-left">Name</th>
                  <th className="px-4 py-2 text-right">Sold</th>
                  <th className="px-4 py-2 text-right">Stock</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border">
                {data?.worst_sellers?.map((p) => (
                  <tr key={p.sku} className="hover:bg-secondary/40">
                    <td className="px-4 py-2.5 font-mono text-xs text-muted-foreground">{p.sku}</td>
                    <td className="px-4 py-2.5 font-medium text-foreground">{p.name}</td>
                    <td className="px-4 py-2.5 text-right font-semibold text-foreground">{p.qty_sold}</td>
                    <td className="px-4 py-2.5 text-right font-medium text-foreground">{p.stock_on_hand.toLocaleString()}</td>
                  </tr>
                ))}
                {!data?.worst_sellers?.length && (
                  <tr><td colSpan={4} className="px-4 py-8 text-center text-muted-foreground italic">No products yet.</td></tr>
                )}
              </tbody>
            </table>
          </div>
        </div>
      </div>

      {/* Tabbed Product Table */}
      <div className="bg-card rounded-xl border border-border shadow-sm overflow-hidden">
        {/* Tab Bar + Search */}
        <div className="border-b border-border px-4 pt-3">
          <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3 mb-3">
            {/* Tabs */}
            <div className="flex gap-1.5">
              {tabs.map((tab) => (
                <button
                  key={tab.id}
                  onClick={() => setActiveTab(tab.id)}
                  className={`flex items-center gap-2 px-3.5 py-2 rounded-t-xl text-xs font-semibold tracking-wide transition-all border-b-2 cursor-pointer ${
                    activeTab === tab.id
                      ? "border-primary text-foreground bg-muted/60"
                      : "border-transparent text-muted-foreground hover:text-foreground hover:bg-muted/30"
                  }`}
                >
                  {tab.label}
                  {tab.count !== undefined && (
                    <span className={`text-[10px] font-semibold px-2 py-0.5 rounded-full border ${
                      activeTab === tab.id
                        ? "bg-primary/10 text-primary border-primary/20"
                        : tab.id === "reorder" && (tab.count || 0) > 0
                        ? "bg-amber-500/10 text-amber-600 dark:text-amber-400 border-amber-500/20"
                        : tab.id === "dead" && (tab.count || 0) > 0
                        ? "bg-rose-500/10 text-rose-600 dark:text-rose-400 border-rose-500/20"
                        : "bg-muted text-muted-foreground border-border"
                    }`}>
                      {tab.count ?? 0}
                    </span>
                  )}
                </button>
              ))}
            </div>

            {/* Search & Filter (only for All tab) */}
            {activeTab === "all" && (
              <div className="flex items-center gap-2">
                <div className="relative">
                  <Search size={14} className="absolute left-3 top-1/2 -translate-y-1/2 text-muted-foreground" />
                  <input
                    type="text"
                    placeholder="Search SKU or name..."
                    value={search}
                    onChange={(e) => setSearch(e.target.value)}
                    className="pl-8 pr-3 py-1.5 border border-border bg-card rounded-lg text-sm text-foreground focus:outline-none focus:border-indigo-400 w-48"
                  />
                </div>
                <div className="flex items-center gap-1.5">
                  <Filter size={13} className="text-muted-foreground flex-shrink-0" />
                  <select
                    value={categoryFilter}
                    onChange={(e) => setCategoryFilter(e.target.value)}
                    className="pl-2 pr-6 py-1.5 border border-border bg-card rounded-lg text-sm text-foreground focus:outline-none focus:border-indigo-400"
                  >
                    {categories.map((c) => <option key={c} value={c}>{c}</option>)}
                  </select>
                </div>
              </div>
            )}
          </div>
        </div>

        {/* Tab: Reorder Center */}
        {activeTab === "reorder_center" && (
          <div className="p-4">
            <PurchasePlanner key={activeWorkspace} token={sessionToken} />
            <ReorderCenter
              lowStockItems={lowStockProductsAll}
              confidenceBySku={confidenceBySku}
              statusBySku={sessionSkuStatus}
              onStatusChange={(sku, status) => setSessionSkuStatus((prev) => ({ ...prev, [sku]: status }))}
              token={sessionToken}
            />
          </div>
        )}

        {/* Tab: All Products */}
        {activeTab === "all" && (
          <div className="overflow-x-auto scrollbar-thin">
            <table className="w-full text-sm">
              <thead className="bg-background border-b border-border text-muted-foreground text-xs font-semibold uppercase tracking-wider">
                <tr>
                  <th className="px-5 py-3 text-left">SKU</th>
                  <th className="px-5 py-3 text-left">Product</th>
                  <th className="px-5 py-3 text-left">Category</th>
                  <th
                    className="px-5 py-3 text-right cursor-pointer hover:text-indigo-500 select-none"
                    onClick={() => toggleSort("stock_on_hand")}
                  >
                    <span className="flex items-center justify-end gap-1">Stock <SortIcon field="stock_on_hand" /></span>
                  </th>
                  <th className="px-5 py-3 text-right">Cost</th>
                  <th
                    className="px-5 py-3 text-right cursor-pointer hover:text-indigo-500 select-none"
                    onClick={() => toggleSort("qty_sold")}
                  >
                    <span className="flex items-center justify-end gap-1">Sold <SortIcon field="qty_sold" /></span>
                  </th>
                  <th
                    className="px-5 py-3 text-right cursor-pointer hover:text-indigo-500 select-none"
                    onClick={() => toggleSort("revenue")}
                  >
                    <span className="flex items-center justify-end gap-1">Revenue <SortIcon field="revenue" /></span>
                  </th>
                  <th
                    className="px-5 py-3 text-right cursor-pointer hover:text-indigo-500 select-none"
                    onClick={() => toggleSort("profit")}
                  >
                    <span className="flex items-center justify-end gap-1">Profit <SortIcon field="profit" /></span>
                  </th>
                  <th
                    className="px-5 py-3 text-right cursor-pointer hover:text-indigo-500 select-none"
                    onClick={() => toggleSort("margin_percent")}
                  >
                    <span className="flex items-center justify-end gap-1">Margin <SortIcon field="margin_percent" /></span>
                  </th>
                  <th className="px-5 py-3 text-right">STR</th>
                  <th className="px-5 py-3 text-right">GMROI</th>
                  <th className="px-5 py-3 text-right">Turnover</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border">
                {filteredAndSorted.map((p) => (
                  <tr key={p.sku} className="hover:bg-secondary/40 transition-colors">
                    <td className="px-5 py-3 font-mono text-xs text-muted-foreground">{p.sku}</td>
                    <td className="px-5 py-3 font-semibold text-foreground">{p.name}</td>
                    <td className="px-5 py-3">
                      <span className="px-2 py-0.5 rounded-md text-[10px] font-semibold bg-muted text-muted-foreground uppercase">
                        {p.category}
                      </span>
                    </td>
                    <td className="px-5 py-3 text-right font-bold text-foreground">{p.stock_on_hand.toLocaleString()}</td>
                    <td className="px-5 py-3 text-right text-muted-foreground">${p.unit_cost.toFixed(2)}</td>
                    <td className="px-5 py-3 text-right text-muted-foreground">{p.qty_sold.toLocaleString()}</td>
                    <td className="px-5 py-3 text-right font-bold text-foreground">
                      ${p.revenue.toLocaleString(undefined, { minimumFractionDigits: 2 })}
                    </td>
                    <td className="px-5 py-3 text-right font-bold text-emerald-600">
                      ${p.profit.toLocaleString(undefined, { minimumFractionDigits: 2 })}
                    </td>
                    <td className="px-5 py-3">
                      <div className="flex items-center gap-2 justify-end">
                        <div className="w-16 bg-secondary rounded-full h-1.5 overflow-hidden">
                          <div
                            className={`h-full rounded-full ${
 p.margin_percent >= 50 ? "bg-emerald-500"
 : p.margin_percent >= 25 ? "bg-blue-500"
 : p.margin_percent > 0 ? "bg-amber-500"
 : "bg-red-500"
 }`}
                            style={{ width: `${Math.min(100, Math.max(0, p.margin_percent))}%` }}
                          />
                        </div>
                        <span className={`text-xs font-bold ${
 p.margin_percent >= 50 ? "text-emerald-700"
 : p.margin_percent >= 25 ? "text-blue-700"
 : p.margin_percent > 0 ? "text-amber-700"
 : "text-red-700"
 }`}>
                          {p.margin_percent.toFixed(1)}%
                        </span>
                      </div>
                    </td>
                    <td className="px-5 py-3 text-right font-medium text-foreground">
                      {p.sell_through_rate !== undefined ? `${p.sell_through_rate.toFixed(1)}%` : "-"}
                    </td>
                    <td className={`px-5 py-3 text-right font-bold ${p.gmroi !== undefined && p.gmroi >= 1.5 ? "text-emerald-600" : "text-amber-600"}`}>
                      {p.gmroi !== undefined ? `${p.gmroi.toFixed(2)}x` : "-"}
                    </td>
                    <td className="px-5 py-3 text-right font-medium text-muted-foreground">
                      {p.inventory_turnover !== undefined ? `${p.inventory_turnover.toFixed(1)}x` : "-"}
                    </td>
                  </tr>
                ))}
                {filteredAndSorted.length === 0 && (
                  <tr>
                    <td colSpan={12} className="px-5 py-12 text-center text-muted-foreground italic">
                      No products match your filters.
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        )}

        {/* Tab: Reorder Alerts */}
        {activeTab === "reorder" && (
          <div className="overflow-x-auto scrollbar-thin">
            <table className="w-full text-sm">
              <thead className="bg-amber-50 dark:bg-amber-950/30 border-b border-amber-100 dark:border-amber-900/40 text-amber-800 dark:text-amber-400 text-xs font-semibold uppercase tracking-wider">
                <tr>
                  <th className="px-5 py-3 text-left">SKU</th>
                  <th className="px-5 py-3 text-left">Product</th>
                  <th className="px-5 py-3 text-left">Category</th>
                  <th className="px-5 py-3 text-right">On Hand</th>
                  <th className="px-5 py-3 text-right">Days Left</th>
                  <th className="px-5 py-3 text-right">Lead Time</th>
                  <th className="px-5 py-3 text-right">Revenue Risk</th>
                  <th className="px-5 py-3 text-right">Shortage</th>
                  <th className="px-5 py-3 text-center">Trace</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border">
                {alerts?.low_stock?.map((p) => {
                  const isCritical = p.days_of_supply !== null && p.days_of_supply !== undefined && p.days_of_supply < (p.lead_time_days ?? 14);
                  return (
                  <tr key={p.sku} className={`transition-colors ${isCritical ? "bg-red-50/40 dark:bg-red-950/10" : "hover:bg-secondary/40"}`}>
                    <td className="px-5 py-3 font-mono text-xs text-muted-foreground">{p.sku}</td>
                    <td className="px-5 py-3 font-semibold text-foreground">{p.name}</td>
                    <td className="px-5 py-3">
                      <span className="px-2 py-0.5 rounded-md text-[10px] font-semibold bg-secondary text-muted-foreground uppercase">
                        {p.category}
                      </span>
                    </td>
                    <td className="px-5 py-3 text-right font-bold text-amber-600">{p.stock_on_hand.toLocaleString()}</td>
                    <td className="px-5 py-3 text-right">
                      {p.stock_on_hand === 0
                        ? <span className="text-xs font-bold text-red-600">OUT</span>
                        : p.days_of_supply != null
                          ? <span className={`text-xs font-bold ${isCritical ? "text-red-600" : "text-amber-600"}`}>{p.days_of_supply}d</span>
                          : <span className="text-muted-foreground text-xs">—</span>}
                    </td>
                    <td className="px-5 py-3 text-right text-muted-foreground text-xs">{p.lead_time_days != null ? `${p.lead_time_days}d` : "—"}</td>
                    <td className="px-5 py-3 text-right">
                      {p.revenue_at_risk != null && p.revenue_at_risk > 0
                        ? <span className="text-xs font-bold text-red-600">${p.revenue_at_risk.toLocaleString(undefined, { maximumFractionDigits: 0 })}</span>
                        : <span className="text-muted-foreground text-xs">—</span>}
                    </td>
                    <td className="px-5 py-3 text-right">
                      <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs font-bold bg-red-100 dark:bg-red-950/40 text-red-700 dark:text-red-400">
                        <AlertTriangle size={10} /> -{p.shortage}
                      </span>
                    </td>
                    <td className="px-5 py-3 text-center">
                      <Link href="/dashboard/traceability?type=low_stock" className="inline-flex items-center gap-1 text-[10px] font-bold text-indigo-500 hover:text-indigo-400 uppercase tracking-wider transition-colors">
                        Trace <ArrowRight size={10} />
                      </Link>
                    </td>
                  </tr>
                  );
                })}
                {!alerts?.low_stock?.length && (
                  <tr>
                    <td colSpan={6} className="px-5 py-12 text-center text-muted-foreground italic">
                      No reorder alerts. All stock levels are healthy. ✓
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        )}

        {/* Tab: Dead Stock */}
        {activeTab === "dead" && (
          <div className="overflow-x-auto scrollbar-thin">
            <RecoveryPlanner key={activeWorkspace} token={sessionToken} />
            <table className="w-full text-sm">
              <thead className="bg-red-50 dark:bg-red-950/30 border-b border-red-100 dark:border-red-900/40 text-red-800 dark:text-red-400 text-xs font-semibold uppercase tracking-wider">
                <tr>
                  <th className="px-5 py-3 text-left">SKU</th>
                  <th className="px-5 py-3 text-left">Product</th>
                  <th className="px-5 py-3 text-left">Category</th>
                  <th className="px-5 py-3 text-right">On Hand</th>
                  <th className="px-5 py-3 text-right">Days Unsold</th>
                  <th className="px-5 py-3 text-right">Capital Locked</th>
                  <th className="px-5 py-3 text-right">Carrying Cost/mo</th>
                  <th className="px-5 py-3 text-center">Trace</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border">
                {alerts?.dead_stock?.map((p) => (
                  <tr key={p.sku} className="hover:bg-secondary/40 transition-colors">
                    <td className="px-5 py-3 font-mono text-xs text-muted-foreground">{p.sku}</td>
                    <td className="px-5 py-3 font-semibold text-foreground">{p.name}</td>
                    <td className="px-5 py-3">
                      <span className="px-2 py-0.5 rounded-md text-[10px] font-semibold bg-secondary text-muted-foreground uppercase">
                        {p.category}
                      </span>
                    </td>
                    <td className="px-5 py-3 text-right font-bold text-red-600">{p.stock_on_hand.toLocaleString()}</td>
                    <td className="px-5 py-3 text-right">
                      {p.days_since_last_sale != null
                        ? <span className={`text-xs font-bold ${p.days_since_last_sale > 60 ? "text-red-600" : "text-amber-600"}`}>{p.days_since_last_sale}d</span>
                        : <span className="text-muted-foreground text-xs">30+d</span>}
                    </td>
                    <td className="px-5 py-3 text-right font-semibold text-foreground">
                      ${p.estimated_value.toLocaleString(undefined, { maximumFractionDigits: 0 })}
                    </td>
                    <td className="px-5 py-3 text-right">
                      {p.monthly_carrying_cost != null && p.monthly_carrying_cost > 0
                        ? <span className="text-xs font-medium text-orange-600">${p.monthly_carrying_cost.toLocaleString(undefined, { maximumFractionDigits: 0 })}</span>
                        : <span className="text-muted-foreground text-xs">—</span>}
                    </td>
                    <td className="px-5 py-3 text-center">
                      <Link href="/dashboard/traceability?type=dead_stock" className="inline-flex items-center gap-1 text-[10px] font-bold text-indigo-500 hover:text-indigo-400 uppercase tracking-wider transition-colors">
                        Trace <ArrowRight size={10} />
                      </Link>
                    </td>
                  </tr>
                ))}
                {!alerts?.dead_stock?.length && (
                  <tr>
                    <td colSpan={8} className="px-5 py-12 text-center text-muted-foreground italic">
                      No dead stock detected. All products have recent sales activity. ✓
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {/* CSV Import Validation Summary Modal */}
      {showImportSummary && importSummary && (
        <div className="fixed inset-0 bg-background/80 backdrop-blur-sm flex items-center justify-center p-4 z-50">
          <div className="bg-card rounded-2xl border border-border shadow-2xl w-full max-w-2xl max-h-[85vh] overflow-hidden flex flex-col">
            {/* Modal Header */}
            <div className={`px-6 py-4 border-b flex items-center justify-between ${
 importSummary.status === "success" ? "bg-emerald-50/50 border-emerald-100" : "bg-rose-50/50 border-rose-100"
 }`}>
              <div className="flex items-center gap-2.5">
                <div className={`p-2 rounded-lg ${
 importSummary.status === "success" ? "bg-emerald-100 text-emerald-700" : "bg-rose-100 text-rose-700"
 }`}>
                  <Layers size={18} />
                </div>
                <div>
                  <h3 className="font-bold text-foreground text-sm">
                    CSV Import Summary: {importSummary.type.toUpperCase()}
                  </h3>
                  <p className="text-[10px] text-muted-foreground mt-0.5">
                    Data validation and Ingestion audit log report
                  </p>
                </div>
              </div>
              <span className={`px-2.5 py-0.5 rounded-full text-[10px] font-bold border uppercase tracking-wider ${
 importSummary.status === "success"
 ? "bg-emerald-100 text-emerald-800 border-emerald-200"
 : "bg-rose-100 text-rose-800 border-rose-200"
 }`}>
                {importSummary.status === "success" ? "Success" : "Failed"}
              </span>
            </div>

            {/* Modal Body */}
            <div className="p-6 overflow-y-auto space-y-5 flex-1 text-foreground">
              {/* Counters Grid */}
              <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
                <div className="p-3 bg-secondary border border-border rounded-xl text-center">
                  <span className="block text-[9px] uppercase font-bold text-muted-foreground">Total Rows</span>
                  <span className="block text-lg font-black text-foreground mt-0.5">{importSummary.total_rows}</span>
                </div>
                <div className="p-3 bg-emerald-50/50 border border-emerald-100/55 rounded-xl text-center">
                  <span className="block text-[9px] uppercase font-bold text-emerald-600">Valid Rows</span>
                  <span className="block text-lg font-black text-emerald-700 mt-0.5">{importSummary.valid_rows}</span>
                </div>
                <div className="p-3 bg-rose-50/50 border border-rose-100/55 rounded-xl text-center">
                  <span className="block text-[9px] uppercase font-bold text-rose-600">Errors</span>
                  <span className="block text-lg font-black text-rose-700 mt-0.5">{importSummary.invalid_rows}</span>
                </div>
                <div className="p-3 bg-amber-50/50 border border-amber-100/55 rounded-xl text-center">
                  <span className="block text-[9px] uppercase font-bold text-amber-600">Duplicates</span>
                  <span className="block text-lg font-black text-amber-700 mt-0.5">{importSummary.duplicate_rows}</span>
                </div>
              </div>

              {/* Missing Columns warning */}
              {importSummary.missing_columns && importSummary.missing_columns.length > 0 && (
                <div className="p-4 bg-amber-50 border border-amber-200 rounded-xl flex gap-2.5 items-start">
                  <AlertTriangle className="text-amber-600 flex-shrink-0 mt-0.5" size={15} />
                  <div>
                    <span className="text-xs font-bold text-amber-800">Missing Required Columns</span>
                    <p className="text-[11px] text-amber-700 leading-relaxed mt-0.5">
                      The uploaded file is missing columns: <strong className="font-semibold">{importSummary.missing_columns.join(", ")}</strong>. Please update your CSV headers.
                    </p>
                  </div>
                </div>
              )}

              {/* Errors Breakdown table */}
              {importSummary.errors && importSummary.errors.length > 0 && (
                <div className="space-y-2">
                  <h4 className="text-[10px] font-bold text-slate-400 uppercase tracking-wider">
                    Validation Violations Log
                  </h4>
                  <div className="border border-border rounded-xl overflow-hidden max-h-52 overflow-y-auto">
                    <table className="w-full text-left border-collapse text-xs">
                      <thead className="bg-secondary border-b border-border font-semibold text-muted-foreground">
                        <tr>
                          <th className="px-4 py-2 text-center w-12">Row</th>
                          <th className="px-4 py-2 w-28">Column</th>
                          <th className="px-4 py-2 w-24">Value</th>
                          <th className="px-4 py-2">Failure Reason</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-border text-muted-foreground">
                        {importSummary.errors.map((err, idx) => (
                          <tr key={idx} className="hover:bg-secondary font-normal">
                            <td className="px-4 py-2 font-mono text-muted-foreground text-center">{err.row || "-"}</td>
                            <td className="px-4 py-2 font-semibold text-foreground">{err.column || "-"}</td>
                            <td className="px-4 py-2 font-mono text-[11px] text-muted-foreground truncate max-w-[95px]">{err.value !== null ? String(err.value) : <span className="text-slate-300 italic">null</span>}</td>
                            <td className="px-4 py-2 text-rose-600">{err.message}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}

              {/* Success message */}
              {importSummary.status === "success" && (
                <div className="p-4 bg-emerald-50 border border-emerald-100 rounded-xl text-center space-y-1">
                  <p className="text-xs font-bold text-emerald-800">
                    Import completed successfully!
                  </p>
                  <p className="text-[11px] text-emerald-600 font-normal">
                    All {importSummary.processed_count} records have been written to the database.
                  </p>
                </div>
              )}
            </div>

            {/* Modal Footer */}
            <div className="px-6 py-4 border-t bg-secondary flex justify-end">
              <button
                type="button"
                onClick={() => {
                  setShowImportSummary(false);
                  setImportSummary(null);
                }}
                className="px-4 py-2 bg-card hover:bg-secondary text-foreground rounded-lg text-xs font-semibold cursor-pointer transition-colors shadow-sm"
              >
                Close Summary
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Add Product Modal */}
      <AddProductModal
        isOpen={isAddModalOpen}
        onClose={() => setIsAddModalOpen(false)}
        token={sessionToken}
        onSuccess={() => loadData(sessionToken)}
      />

      {/* Stops a real catalogue being merged into seeded demo data. */}
      <DemoImportGuardDialog
        open={showDemoGuard}
        fileName={pendingFile?.name ?? null}
        demoWorkspaceName={demoWorkspaceName}
        busy={guardBusy}
        error={guardError}
        onChoose={handleDemoImportChoice}
        onCancel={cancelDemoImport}
      />
    </main>
  );
}
