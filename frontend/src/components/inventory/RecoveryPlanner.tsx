"use client";
import { useState } from "react";
import { API_BASE_URL, apiFetch } from "@/lib/api";
import { getHeaders } from "@/services/businessService";

type Recovery = {
  lines: { sku: string; name: string; stock: number; units: number; remaining_units: number;
    clearance_price: number | null; gross_proceeds: number | null; gross_contribution: number | null }[];
  unknown_history_count: number; note: string;
};
const display = (value: number | null) => value === null ? "Unknown" : value.toLocaleString(undefined, {maximumFractionDigits: 2});

export function RecoveryPlanner({ token }: { token: string }) {
  const [discount, setDiscount] = useState(20);
  const [sellthrough, setSellthrough] = useState(50);
  const [result, setResult] = useState<Recovery | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  async function calculate() {
    setBusy(true); setError(""); setResult(null);
    try {
      const response = await apiFetch(`${API_BASE_URL}/api/inventory/purchasing/recovery`, {
        method: "POST", headers: getHeaders(token, "application/json"),
        body: JSON.stringify({ discount_percent: discount, sellthrough_percent: sellthrough })
      });
      if (!response.ok) throw new Error("Could not calculate scenario. Manager access is required.");
      setResult(await response.json());
    } catch (err) { setError(err instanceof Error ? err.message : "Request failed"); }
    finally { setBusy(false); }
  }
  return <section className="border border-border rounded-xl bg-card p-4 m-4 space-y-3">
    <h2 className="font-semibold text-sm">Dead-stock recovery simulator</h2>
    <p className="text-xs text-muted-foreground">Test a clearance discount and assumed sell-through before reducing prices. Does not publish markdowns.</p>
    <div className="flex flex-wrap gap-3 items-end">
      <label className="text-xs">Discount (%)
        <input type="number" min="0" max="90" value={discount} onChange={e => {setDiscount(Number(e.target.value)); setResult(null);}} className="block rounded border border-border bg-background p-2 w-24"/>
      </label>
      <label className="text-xs">Assumed sell-through (%)
        <input type="number" min="0" max="100" value={sellthrough} onChange={e => {setSellthrough(Number(e.target.value)); setResult(null);}} className="block rounded border border-border bg-background p-2 w-24"/>
      </label>
      <button disabled={busy || !token || discount < 0 || discount > 90 || sellthrough < 0 || sellthrough > 100} onClick={() => void calculate()} className="bg-primary text-primary-foreground px-3 py-2 rounded text-xs disabled:opacity-50">Run scenario</button>
    </div>
    {error && <p role="alert" className="text-sm text-rose-500">{error}</p>}
    {result && <>
      <p className="text-xs text-muted-foreground">{result.unknown_history_count} SKUs excluded for insufficient observed history.</p>
      <div className="overflow-x-auto"><table className="w-full text-xs text-left">
        <thead><tr><th>SKU</th><th>Units sold / stock</th><th>Clearance price</th><th>Gross proceeds</th><th>Gross contribution</th></tr></thead>
        <tbody>{result.lines.map((line, index) => <tr key={`${line.sku}-${index}`} className="border-t border-border"><td className="py-2">{line.sku}</td><td>{line.units} / {line.stock}</td><td>{display(line.clearance_price)}</td><td>{display(line.gross_proceeds)}</td><td>{display(line.gross_contribution)}</td></tr>)}</tbody>
      </table></div>
      {!result.lines.length && <p className="text-xs">No eligible dead-stock SKUs found.</p>}
      <p className="text-xs text-muted-foreground">{result.note}</p>
    </>}
  </section>;
}
