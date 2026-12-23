"use client";

import { useCleanupExecutions } from "@/hooks/useAgentCleanup";
import { formatBytes } from "@/lib/utils";
import type { AgentCleanupExecution } from "@/types/agent";

function statusOf(item: AgentCleanupExecution): [string, string] {
  if (item.status === "failed") return ["Fallida", "text-red-400"];
  if (item.status === "expired") return ["El agente no la recogió", "text-amber-300"];
  if (!item.status.startsWith("completed")) return ["En curso", "text-arcilla"];
  return item.complete === false ? ["Incompleta", "text-amber-300"] : ["Terminada", "text-green-300"];
}

export function AgentCleanupHistory({ agentId }: { agentId: string | null }) {
  const query = useCleanupExecutions(agentId);
  const items = query.data?.items ?? [];
  return (
    <section className="rounded-[1.1rem] border border-musgo/20 bg-musgo/[0.05] p-5">
      <h2 className="text-sm font-medium text-crema/80">Últimas limpiezas</h2>
      {query.isError ? <p className="mt-3 text-xs text-red-400">No fue posible cargar el historial.</p> : query.isLoading ? <p className="mt-3 text-xs text-crema/55">Cargando…</p> : !items.length ? <p className="mt-3 text-xs text-crema/55">Aún no hay limpiezas en este servidor.</p> : (
        <ul className="mt-3 divide-y divide-musgo/20">
          {items.map((item) => {
            const [label, color] = statusOf(item);
            return (
              <li key={item.id} className="py-3 text-xs last:pb-0">
                <div className="flex items-center justify-between gap-3">
                  <span className="text-crema/80">{new Date(item.startedAt).toLocaleString("es", { dateStyle: "medium", timeStyle: "short" })}</span>
                  <span className={color}>{label}</span>
                </div>
                <p className="mt-1 leading-relaxed text-crema/60">
                  {item.kind === "scheduled" ? "Programada" : "Manual"} · {item.status === "running" ? "el total liberado aparece al terminar" : `${item.deletedCount.toLocaleString("es")} archivos · ${formatBytes(item.bytesDeleted)}`}{item.failedCount ? ` · ${item.failedCount.toLocaleString("es")} sin borrar` : ""}
                </p>
                {item.status === "running" && item.job && item.job.totalUnits > 0 ? (
                  <p className="mt-1 tabular-nums leading-relaxed text-crema/60">
                    {item.job.phase === "deleting_logs" ? "Revisados para eliminar" : "Propiedades contadas"}: {item.job.processedUnits.toLocaleString("es")} de {item.job.totalUnits.toLocaleString("es")}
                  </p>
                ) : null}
                {item.error ? <p className="mt-1 leading-relaxed text-red-400">{item.error}</p> : null}
                {item.byProperty.length ? (
                  <details className="mt-1">
                    <summary className="cursor-pointer select-none text-arcilla">Ver por propiedad</summary>
                    <ul className="mt-2 max-h-48 space-y-1 overflow-y-auto">
                      {item.byProperty.map((row) => (
                        <li key={row.path} className="flex justify-between gap-3">
                          <span className="min-w-0 truncate font-mono text-crema/75" title={row.path}>{row.path}</span>
                          <span className="shrink-0 tabular-nums text-crema/55">{row.files.toLocaleString("es")} · {formatBytes(row.bytes)}{row.failed ? ` · ${row.failed} sin borrar` : ""}</span>
                        </li>
                      ))}
                    </ul>
                  </details>
                ) : null}
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
