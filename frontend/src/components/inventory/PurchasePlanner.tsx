"use client";

import { useEffect, useState } from "react";
import { API_BASE_URL, apiFetch } from "@/lib/api";
import { getHeaders } from "@/services/businessService";
import { Calculator, ClipboardList, RefreshCw } from "lucide-react";

type Line = {
  product_id: string; sku: string; name: string; supplier: string;
  quantity: number; net_need: number; inbound_qty: number;
  purchase_outlay: number; potential_gross_contribution: number; unfunded_qty: number;
};
type Plan = {
  budget: number; spent: number; remaining: number; lines: Line[];
  excluded: { sku: string; reason: string }[]; note: string;
};
type OrderLine = {
  product_id: string; sku: string; name: string; quantity: number; received_qty: number; purchase_outlay: number;
};
type Order = {
  id: string; supplier: string; status: string; expected_date: string | null; lines: OrderLine[];
};

const number = (n: number) => n.toLocaleString(undefined, { maximumFractionDigits: 2 });

export function PurchasePlanner({ token }: { token: string }) {
  const [budget, setBudget] = useState("");
  const [plan, setPlan] = useState<Plan | null>(null);
  const [orders, setOrders] = useState<Order[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const [requestId, setRequestId] = useState("");
  const [supplier, setSupplier] = useState<Record<string, string>>({});
  const [eta, setEta] = useState<Record<string, string>>({});
  const [receipts, setReceipts] = useState<Record<string, string>>({});

  async function request<T>(path: string, method = "GET", body?: unknown): Promise<T> {
    if (!token) throw new Error("Sign in first");
    const response = await apiFetch(`${API_BASE_URL}/api/inventory/purchasing${path}`, {
      method, headers: getHeaders(token, "application/json"),
      ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
    });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(typeof payload.detail === "string" ? payload.detail : "Purchasing request failed");
    return payload as T;
  }

  useEffect(() => {
    if (!token) return;
    let active = true;
    request<Order[]>("/orders").then(value => { if (active) setOrders(value); })
      .catch(err => { if (active) setError(err.message); });
    return () => { active = false; };
    // The parent remounts this component when its workspace changes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [token]);

  async function perform(fn: () => Promise<void>) {
    setBusy(true); setError(""); setMessage("");
    try { await fn(); } catch (err) { setError(err instanceof Error ? err.message : "Request failed"); }
    finally { setBusy(false); }
  }

  const amount = Number(budget);
  const valid = Number.isFinite(amount) && amount > 0 && amount <= 1_000_000_000;
  const canSave = plan && plan.budget === Math.floor(amount * 100) / 100 && plan.lines.some(line => line.quantity > 0);
  function preview() {
    if (!valid) return;
    void perform(async () => {
      setPlan(await request<Plan>("/plan", "POST", { budget: amount }));
      setRequestId(crypto.randomUUID());
    });
  }
  function save() {
    if (!canSave || !requestId) return;
    void perform(async () => {
      const created = await request<Order[]>("/orders", "POST", { budget: amount, request_id: requestId });
      setOrders(await request<Order[]>("/orders"));
      setPlan(null); setRequestId("");
      setMessage(created.length ? `${created.length} supplier draft(s) saved. Quantities were recalculated from current records.` : "No funded lines remain.");
    });
  }
  function update(order: Order, action: "ordered" | "receive" | "cancel") {
    void perform(async () => {
      const body: Record<string, unknown> = { action };
      if (action === "ordered") {
        if (!(supplier[order.id] ?? order.supplier).trim() || (supplier[order.id] ?? order.supplier) === "Unassigned" || !eta[order.id]) {
          throw new Error("Enter a real supplier and confirmed delivery date first.");
        }
        body.supplier = supplier[order.id] ?? order.supplier; body.expected_date = eta[order.id];
      }
      if (action === "receive") body.receipts = Object.fromEntries(order.lines.map(line => {
        const qty = Number(receipts[`${order.id}:${line.product_id}`] ?? line.received_qty);
        if (!Number.isInteger(qty) || qty < line.received_qty || qty > line.quantity) throw new Error("Enter valid cumulative receipt quantities.");
        return [line.product_id, qty];
      }));
      const updated = await request<Order>(`/orders/${order.id}`, "PATCH", body);
      setOrders(previous => previous.map(row => row.id === updated.id ? updated : row));
      setPlan(null); setRequestId("");
      setMessage(action === "receive" ? "Receipt recorded. Sync actual inventory before planning again." : "Purchase order updated.");
    });
  }

  return (
    <section className="rounded-xl border border-border bg-card p-4 mb-5 space-y-4">
      <div>
        <h2 className="text-base font-semibold flex items-center gap-2"><Calculator size={18}/> Capital planner</h2>
        <p className="text-xs text-muted-foreground mt-1">Allocate a purchasing budget to stocked-out or low-coverage SKUs using observed demand, cost and estimated gross contribution. All amounts use one workspace currency.</p>
      </div>
      <div className="flex flex-wrap items-end gap-2">
        <label className="text-xs font-medium">Available purchase budget
          <input className="block mt-1 rounded-lg border border-border bg-background px-3 py-2 w-48 text-sm" type="number" min="0.01" step="0.01" value={budget} onChange={e => { setBudget(e.target.value); setPlan(null); setRequestId(""); }} />
        </label>
        <button disabled={!valid || busy} onClick={preview} className="rounded-lg bg-primary text-primary-foreground px-4 py-2 text-sm disabled:opacity-50">Calculate plan</button>
        {plan && <button disabled={!canSave || busy} onClick={save} className="rounded-lg border border-border px-4 py-2 text-sm disabled:opacity-50">Save supplier drafts</button>}
      </div>
      {error && <p role="alert" className="text-sm text-rose-500">{error}</p>}
      {message && <p role="status" className="text-sm text-emerald-600">{message}</p>}
      {plan && <>
        <div className="grid grid-cols-3 gap-2 text-sm">
          {([["Budget", plan.budget], ["Allocated", plan.spent], ["Remaining", plan.remaining]] as const).map(([label, value]) => <div key={label} className="rounded-lg border border-border p-3"><p className="text-xs text-muted-foreground">{label}</p><p className="font-semibold">{number(value)}</p></div>)}
        </div>
        <div className="overflow-x-auto">
          <table className="text-xs w-full text-left">
            <thead className="text-muted-foreground"><tr><th>SKU / supplier</th><th>Reserved inbound</th><th>Funded / need</th><th>Outlay</th><th>Potential gross contribution</th></tr></thead>
            <tbody>{plan.lines.map(line => <tr key={line.product_id} className="border-t border-border"><td className="py-2"><strong>{line.sku}</strong><p className="text-muted-foreground">{line.supplier}</p></td><td>{line.inbound_qty}</td><td>{line.quantity} / {line.net_need}</td><td>{number(line.purchase_outlay)}</td><td>{number(line.potential_gross_contribution)}</td></tr>)}</tbody>
          </table>
          {!plan.lines.length && <p className="text-xs text-muted-foreground py-2">No eligible demand-based purchases.</p>}
        </div>
        {plan.excluded.length > 0 && <details className="text-xs"><summary>{plan.excluded.length} excluded due to missing data or nonpositive contribution</summary><ul>{plan.excluded.map((line, i) => <li key={i}>{line.sku}: {line.reason}</li>)}</ul></details>}
        <p className="text-xs text-muted-foreground">{plan.note} Contribution is conditional on units selling; not a profit or revenue guarantee.</p>
      </>}
      <div className="border-t border-border pt-4 flex items-center justify-between">
        <h3 className="text-sm font-semibold flex items-center gap-2"><ClipboardList size={16}/> Supplier purchase orders</h3>
        <button aria-label="Refresh orders" disabled={busy} onClick={() => void perform(async () => { setOrders(await request<Order[]>("/orders")); })}><RefreshCw size={16}/></button>
      </div>
      <p className="text-xs text-muted-foreground">Drafts reserve suggested inventory only. Mark ordered after placing an order with the supplier yourself. Receipts are cumulative and never change Shopify stock.</p>
      {!orders.length && <p className="text-xs text-muted-foreground">No purchase orders recorded yet.</p>}
      {orders.map(order => <div className="rounded-lg border border-border p-3 space-y-3" key={order.id}>
        <div className="flex flex-wrap justify-between gap-2"><strong className="text-sm">{order.supplier} · {order.id.slice(0, 8)}</strong><span className="text-xs uppercase font-medium text-muted-foreground">{order.status}{order.expected_date ? ` · ETA ${order.expected_date}` : ""}</span></div>
        {order.lines.map(line => <div key={line.product_id} className="flex flex-wrap items-center gap-3 text-xs">
          <span className="flex-1">{line.sku} · {line.received_qty}/{line.quantity} received · outlay {number(line.purchase_outlay)}</span>
          {["ordered", "partial"].includes(order.status) && <label>Cumulative receipt <input className="border border-border rounded px-2 py-1 w-20 ml-1 bg-background" type="number" min={line.received_qty} max={line.quantity} step="1" value={receipts[`${order.id}:${line.product_id}`] ?? line.received_qty} onChange={e => setReceipts(previous => ({ ...previous, [`${order.id}:${line.product_id}`]: e.target.value }))}/></label>}
        </div>)}
        {order.status === "draft" && <div className="flex flex-wrap items-end gap-2 text-xs">
          <label>Supplier<input className="block border border-border rounded p-1.5 bg-background" value={supplier[order.id] ?? (order.supplier === "Unassigned" ? "" : order.supplier)} onChange={e => setSupplier(prev => ({ ...prev, [order.id]: e.target.value }))}/></label>
          <label>Confirmed ETA<input type="date" className="block border border-border rounded p-1.5 bg-background" value={eta[order.id] ?? ""} onChange={e => setEta(prev => ({ ...prev, [order.id]: e.target.value }))}/></label>
          <button disabled={busy} onClick={() => update(order, "ordered")} className="rounded bg-primary text-primary-foreground px-3 py-2">Mark ordered</button>
        </div>}
        <div className="flex gap-2">
          {["ordered", "partial"].includes(order.status) && <button disabled={busy} onClick={() => update(order, "receive")} className="rounded border border-border px-3 py-1.5 text-xs">Record receipt</button>}
          {["draft", "ordered"].includes(order.status) && <button disabled={busy} onClick={() => update(order, "cancel")} className="rounded border border-border px-3 py-1.5 text-xs">Cancel record</button>}
        </div>
      </div>)}
    </section>
  );
}
