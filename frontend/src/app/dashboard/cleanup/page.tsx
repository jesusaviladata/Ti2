"use client";

import { useEffect, useRef, useState } from "react";
import { AlertTriangle, CheckCircle2, FolderLock, Loader2, Play, RotateCcw, Trash2 } from "lucide-react";
import { useQueryClient } from "@tanstack/react-query";
import { AgentCleanupHistory } from "@/components/cleanup/agent-cleanup-history";
import { CleanupRuleCard } from "@/components/cleanup/cleanup-rule-card";
import { AgentSelector } from "@/components/agents/agent-selector";
import { AGENT_KEYS, useAgentJob, useAgents, useSelectedAgentId } from "@/hooks/useAgents";
import { useCleanupExecutions, useExecuteAgentCleanup, useSimulateAgentCleanup } from "@/hooks/useAgentCleanup";
import { formatBytes } from "@/lib/utils";

const PHASES: Record<string, string> = {
  queued: "Esperando al agente",
  discovering_properties: "Buscando propiedades",
  simulating_cleanup: "Contando archivos",
  deleting_logs: "Eliminando archivos",
};

// La operación corre en el servidor; aquí solo se recuerda cuál seguir tras recargar.
type TrackedJobs = { simulation: string | null; execution: string | null };
const storageKey = (agentId: string) => `limpieza-en-curso:${agentId}`;

function readTracked(agentId: string | null): TrackedJobs {
  try {
    const saved = agentId ? JSON.parse(localStorage.getItem(storageKey(agentId)) ?? "null") : null;
    return { simulation: saved?.simulation ?? null, execution: saved?.execution ?? null };
  } catch {
    return { simulation: null, execution: null };
  }
}

const isGone = (error: unknown) => [403, 404, 422].includes((error as { response?: { status?: number } } | null)?.response?.status ?? 0);

function messageOf(error: unknown, fallback: string) {
  const value = error as { response?: { data?: { error?: { message?: string } } } };
  return value.response?.data?.error?.message ?? fallback;
}

export default function CleanupPage() {
  const agentsQuery = useAgents();
  const agents = agentsQuery.data?.items ?? [];
  const [agentId, setAgentId] = useSelectedAgentId(agents);
  const selected = agents.find((item) => item.id === agentId) ?? null;
  const simulate = useSimulateAgentCleanup();
  const execute = useExecuteAgentCleanup();
  const [simulationJobId, setSimulationJobId] = useState<string | null>(null);
  const [executionJobId, setExecutionJobId] = useState<string | null>(null);
  const [confirmed, setConfirmed] = useState(false);
  const [includeRecent, setIncludeRecent] = useState(false);
  const [requestError, setRequestError] = useState<string | null>(null);
  const queryClient = useQueryClient();
  const simulation = useAgentJob<Record<string, any>>(simulationJobId);
  const execution = useAgentJob<Record<string, any>>(executionJobId);

  const executions = useCleanupExecutions(agentId);
  const dismissed = useRef(new Set<string>());

  function track(simulationId: string | null, executionId: string | null) {
    if (!executionId && executionJobId) dismissed.current.add(executionJobId);
    setSimulationJobId(simulationId);
    setExecutionJobId(executionId);
    if (!agentId) return;
    try {
      if (simulationId || executionId) localStorage.setItem(storageKey(agentId), JSON.stringify({ simulation: simulationId, execution: executionId }));
      else localStorage.removeItem(storageKey(agentId));
    } catch {
      // Sin almacenamiento local, el avance se recupera del historial.
    }
  }

  useEffect(() => {
    const saved = readTracked(agentId);
    setSimulationJobId(saved.simulation);
    setExecutionJobId(saved.execution);
    setConfirmed(false);
    setIncludeRecent(false);
    setRequestError(null);
  }, [agentId]);

  // Una limpieza en curso manda, aunque se haya iniciado en otra pestaña, equipo o programada.
  const runningJobId = executions.data?.items.find((item) => item.status === "running" && item.job)?.job?.id ?? null;
  useEffect(() => {
    if (runningJobId && !executionJobId && !dismissed.current.has(runningJobId)) track(simulationJobId, runningJobId);
  }, [runningJobId, executionJobId, simulationJobId]);

  useEffect(() => {
    if (isGone(execution.error)) track(null, null);
    else if (isGone(simulation.error)) track(null, executionJobId);
  }, [execution.error, simulation.error]);

  const executionStatus = execution.data?.status;
  useEffect(() => {
    if (executionStatus !== "completed" && executionStatus !== "failed") return;
    // Actualiza las propiedades ya limpias y el historial.
    queryClient.invalidateQueries({ queryKey: AGENT_KEYS.all });
    queryClient.invalidateQueries({ queryKey: ["agent-cleanup-executions"] });
  }, [executionStatus, queryClient]);

  const result = simulation.data?.status === "completed" ? simulation.data.result : null;
  const completed = execution.data?.status === "completed";
  const phase = executionJobId ? 3 : result ? (confirmed ? 2 : 1) : 0;
  const batchOnly = Boolean(result?.batchLimited) && !result?.discoveryTruncated;
  const blocked = Boolean(result?.truncated) && !batchOnly;
  const summary = (result?.propertySummary ?? []) as { path: string; files: number; bytes: number }[];
  const cleanup = selected?.configuration?.cleanup;
  const done = execution.data?.result;
  const cleaned = (done?.byProperty ?? []) as { path: string; files: number; bytes: number; failed: number }[];
  const eligible = Number(result?.eligibleCount ?? 0);
  const error = requestError ?? (simulation.data?.status === "failed" ? simulation.data.error : execution.data?.status === "failed" ? execution.data.error : null);

  async function startSimulation() {
    if (!agentId) return;
    track(null, null);
    setConfirmed(false);
    setRequestError(null);
    try {
      track((await simulate.mutateAsync({ agentId, includeRecent })).jobId, null);
    } catch (reason) {
      setRequestError(messageOf(reason, "No fue posible iniciar la simulación."));
    }
  }

  async function startExecution() {
    if (!simulationJobId || !confirmed) return;
    setRequestError(null);
    try {
      track(simulationJobId, (await execute.mutateAsync(simulationJobId)).jobId);
    } catch (reason) {
      setRequestError(messageOf(reason, "No fue posible iniciar la limpieza."));
    }
  }

  const executionPanel = execution.data?.status === "failed" ? <button type="button" onClick={() => { track(null, null); setConfirmed(false); }} className="flex h-10 w-full items-center justify-center gap-2 rounded-[0.625rem] border border-musgo/25 text-xs text-crema/65"><RotateCcw size={13} /> Simular de nuevo</button> : completed ? <div className="rounded-[0.875rem] border border-green-500/25 bg-green-500/[0.05] p-4"><p className="flex items-center gap-2 text-sm text-green-300"><CheckCircle2 size={15} /> {done?.complete === false ? "Limpieza incompleta: aún quedan archivos" : "Limpieza terminada"}</p><p className="mt-2 text-xs text-crema/70">{Number(done?.deletedCount ?? 0).toLocaleString("es")} archivos eliminados · {formatBytes(Number(done?.bytesDeleted ?? 0))} liberados · {Number(done?.failedCount ?? 0).toLocaleString("es")} en uso o modificados, sin borrar.</p>{cleaned.some((item) => item.failed) ? <p className="mt-1 text-xs text-amber-300">Seguirán pendientes las propiedades con archivos sin borrar: {cleaned.filter((item) => item.failed).length}.</p> : null}<button type="button" onClick={() => { track(null, null); setConfirmed(false); }} className="mt-3 text-xs text-arcilla hover:underline">Volver al inicio</button></div> : <ProgressCard label={PHASES[execution.data?.phase ?? ""] ?? "Eliminando archivos"} current={execution.data?.processedUnits ?? 0} total={execution.data?.totalUnits ?? 0} />;

  return (
    <div className="space-y-6">
      <header className="flex flex-wrap items-start justify-between gap-4">
        <div><h1 className="page-title">Limpieza</h1><p className="page-subtitle">Una sola operación segura por agente: simular, revisar y vaciar los archivos autorizados. Las carpetas se conservan.</p></div>
        <AgentSelector agents={agents} value={agentId} onChange={setAgentId} />
      </header>

      <div className="grid grid-cols-4 gap-2" aria-label="Fases de limpieza">
        {["Simular", "Revisar", "Confirmar", "Resultado"].map((label, index) => <div key={label} className={index <= phase ? "rounded-[0.625rem] border border-arcilla/30 bg-arcilla/[0.08] px-3 py-2 text-center text-xs text-arcilla" : "rounded-[0.625rem] border border-musgo/20 px-3 py-2 text-center text-xs text-crema/25"}>{index < phase ? "✓ " : ""}{label}</div>)}
      </div>

      {!selected ? <EmptyState text="No hay agentes conectados. Los desconectados siguen visibles en Configuración, pero no pueden operar Limpieza." /> : !selected.configuration ? <EmptyState text="Este agente aún no tiene una raíz fija validada. Ve a Configuración → Agentes → Configurar raíz." /> : (
        <div className="grid gap-5 xl:grid-cols-[minmax(0,1fr)_340px]">
          <section className="rounded-[1.1rem] border border-musgo/20 bg-musgo/[0.06] p-5">
            <div className="flex items-start gap-3"><FolderLock size={18} className="mt-0.5 text-arcilla" /><div><p className="text-sm font-medium text-crema/75">Raíz autorizada e inmutable para esta operación</p><p className="mt-1 font-mono text-xs text-crema/45">{selected.configuration.root}</p></div></div>
            <div className="mt-5 rounded-[0.875rem] border border-musgo/20 bg-carbon/40 p-4"><p className="text-xs text-crema/55">Por cada propiedad encontrada bajo la raíz (hasta 8 niveles):</p><p className="mt-2 font-mono text-sm text-crema/75">…\Propiedad\core\</p><div className="mt-3 flex flex-wrap gap-2">{(cleanup?.targets ?? []).map((target) => <span key={target} className="rounded-[0.5rem] border border-musgo/25 bg-musgo/10 px-2.5 py-1 text-xs text-crema/70">{target}</span>)}</div><p className="mt-3 text-xs leading-relaxed text-crema/60">{cleanup?.minAgeDays ? `Se conservan los archivos de los últimos ${cleanup.minAgeDays} días.` : "Se eliminan también los archivos de hoy."} Las carpetas no se eliminan y no se siguen enlaces.</p></div>
            {cleanup && !cleanup.propertiesSaved ? <p className="mt-4 flex items-start gap-2 text-xs leading-relaxed text-amber-300"><AlertTriangle size={13} className="mt-px shrink-0" /> Vuelva a validar y guardar la raíz en Configuración → Agentes. Así se guarda la lista de propiedades, cada simulación es más rápida y se recuerda cuáles ya están limpias.</p> : null}
            {cleanup?.propertiesSaved && !cleanup.complete ? <p className="mt-4 flex items-start gap-2 text-xs leading-relaxed text-amber-300"><AlertTriangle size={13} className="mt-px shrink-0" /> La lista de propiedades está incompleta porque la búsqueda no terminó. Excluya carpetas y valide la raíz otra vez.</p> : null}
            {cleanup?.recentlyCleaned && !simulationJobId && !executionJobId ? (
              <div className="mt-4 rounded-[0.875rem] border border-green-500/20 bg-green-500/[0.04] p-4 text-xs leading-relaxed">
                <p className="flex items-center gap-2 text-green-300"><CheckCircle2 size={14} /> {cleanup.recentlyCleaned} de {cleanup.propertyCount} propiedades ya están limpias</p>
                <p className="mt-1 text-crema/60">No vuelven a aparecer durante {cleanup.recentDays} días.</p>
                <label className="mt-3 flex cursor-pointer items-center gap-2 text-crema/75"><input type="checkbox" checked={includeRecent} onChange={(event) => setIncludeRecent(event.target.checked)} /> Incluirlas de todos modos</label>
              </div>
            ) : null}

            {executionJobId && !result ? <div className="mt-5">{executionPanel}</div> : !simulationJobId ? <button type="button" onClick={startSimulation} disabled={simulate.isPending} className="mt-5 flex h-10 w-full items-center justify-center gap-2 rounded-[0.625rem] bg-arcilla text-xs font-medium text-carbon disabled:opacity-40">{simulate.isPending ? <Loader2 size={14} className="animate-spin" /> : <Play size={14} />} {cleanup?.recentlyCleaned && !includeRecent ? `Simular las ${cleanup.propertyCount - cleanup.recentlyCleaned} pendientes` : "Simular limpieza"}</button> : simulation.data?.status === "failed" ? <button type="button" onClick={() => track(null, null)} className="mt-5 flex h-10 w-full items-center justify-center gap-2 rounded-[0.625rem] border border-musgo/25 text-xs text-crema/65"><RotateCcw size={13} /> Volver a intentar</button> : simulation.isLoading || !result ? <ProgressCard label={PHASES[simulation.data?.phase ?? ""] ?? "Revisando propiedades"} current={simulation.data?.processedUnits ?? 0} total={simulation.data?.totalUnits ?? 0} /> : (
              <div className="mt-5 space-y-4">
                <div className="grid grid-cols-2 gap-3 sm:grid-cols-4"><Stat label="Por limpiar" value={Number(result.propertiesAffected ?? 0)} /><Stat label="Archivos" value={Number(result.eligibleCount ?? 0)} accent /><Stat label="Espacio" value={formatBytes(Number(result.bytesEligible ?? 0))} accent /><Stat label="Recientes, se conservan" value={Number(result.recentCount ?? 0).toLocaleString("es")} /></div>
                {batchOnly ? (
                  <p className="flex items-start gap-2 rounded-[0.7rem] border border-amber-400/25 bg-amber-400/[0.05] px-3 py-2 text-xs leading-relaxed text-amber-200">
                    <AlertTriangle size={13} className="mt-px shrink-0" />
                    <span>Hay más de {Number(result.safetyLimit ?? 0).toLocaleString("es")} archivos; los totales de arriba son solo del primer lote. Al confirmar, el agente continúa lote por lote hasta terminar, con las mismas propiedades, carpetas y fecha de corte.</span>
                  </p>
                ) : null}
                {blocked ? <p className="flex items-center gap-2 text-xs text-amber-300"><AlertTriangle size={13} /> La búsqueda de propiedades no terminó (límite de tiempo o de carpetas). Use una raíz más concreta antes de confirmar.</p> : null}
                {result.propertiesClean ? <p className="flex items-center gap-2 text-xs text-crema/60"><CheckCircle2 size={13} className="text-green-300" /> {batchOnly ? "El resto de las propiedades se revisa en los siguientes lotes." : `${result.propertiesClean} propiedades no tienen nada que limpiar.`}</p> : null}
                {result.missingCount ? <p className="flex items-start gap-2 text-xs leading-relaxed text-amber-300" title={((result.missingProperties ?? []) as string[]).join("\n")}><AlertTriangle size={13} className="mt-px shrink-0" /> Propiedades de la lista que ya no existen o cambiaron: {result.missingCount}. No se tocan; valide la raíz para actualizar la lista.</p> : null}
                {summary.length ? (
                  <details className="group rounded-[0.8rem] border border-crema/[0.08]" open={summary.length <= 8}>
                    <summary className="cursor-pointer select-none px-3 py-2 text-xs text-crema/70 hover:text-crema">Desglose por propiedad ({summary.length}{Number(result.propertiesAffected ?? 0) > summary.length ? ` de ${result.propertiesAffected}` : ""})</summary>
                    <div className="max-h-64 overflow-y-auto border-t border-crema/[0.06]">
                      <table className="w-full text-xs">
                        <thead className="sticky top-0 bg-carbon text-left text-crema/50"><tr><th className="px-3 py-1.5 font-medium">Propiedad</th><th className="px-3 py-1.5 text-right font-medium">Archivos</th><th className="px-3 py-1.5 text-right font-medium">Espacio</th></tr></thead>
                        <tbody className="divide-y divide-crema/[0.05]">
                          {summary.map((item) => (
                            <tr key={item.path}>
                              <td className="w-full max-w-0 truncate px-3 py-1.5 font-mono text-crema/80" title={item.path}>{item.path}</td>
                              <td className="px-3 py-1.5 text-right tabular-nums text-crema/70">{item.files.toLocaleString("es")}</td>
                              <td className="whitespace-nowrap px-3 py-1.5 text-right tabular-nums text-crema/70">{formatBytes(item.bytes)}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </details>
                ) : null}
                {!executionJobId && eligible > 0 ? <label className="flex cursor-pointer items-start gap-3 rounded-[0.875rem] border border-red-500/25 bg-red-500/[0.04] p-4"><input type="checkbox" className="mt-0.5" checked={confirmed} onChange={(event) => setConfirmed(event.target.checked)} /><span><span className="block text-sm text-red-300">Confirmo la eliminación definitiva</span><span className="mt-1 block text-xs leading-relaxed text-crema/40">{batchOnly ? "Se borrarán este lote y los siguientes hasta terminar." : "Se borran solo los archivos de esta simulación."} No se pueden recuperar. Un archivo que cambió después de simular se omite.</span></span></label> : null}
                {!executionJobId ? <div className="flex gap-3"><button type="button" onClick={() => track(null, null)} className="flex h-10 flex-1 items-center justify-center gap-2 rounded-[0.625rem] border border-musgo/25 text-xs text-crema/45"><RotateCcw size={13} /> Simular de nuevo</button><button type="button" onClick={startExecution} disabled={!confirmed || execute.isPending || blocked || !eligible} className="flex h-10 flex-1 items-center justify-center gap-2 rounded-[0.625rem] bg-red-500 text-xs font-medium text-white disabled:opacity-30"><Trash2 size={13} /> {batchOnly ? "Vaciar hasta terminar" : "Vaciar archivos"}</button></div> : executionPanel}
              </div>
            )}
            {error ? <p className="mt-4 rounded-[0.625rem] border border-red-500/25 bg-red-500/[0.05] px-3 py-2 text-xs text-red-400">{error}</p> : null}
          </section>
          <aside className="space-y-5">
            {cleanup && agentId ? <CleanupRuleCard key={agentId} agentId={agentId} settings={cleanup} locked={Boolean(simulationJobId || executionJobId)} /> : null}
            <AgentCleanupHistory agentId={agentId} />
          </aside>
        </div>
      )}
    </div>
  );
}

function EmptyState({ text }: { text: string }) { return <div className="rounded-[1.1rem] border border-musgo/20 bg-musgo/[0.05] p-12 text-center"><FolderLock size={22} className="mx-auto mb-3 text-crema/20" /><p className="text-sm text-crema/45">{text}</p></div>; }
function Stat({ label, value, accent }: { label: string; value: number | string; accent?: boolean }) { return <div className="rounded-[0.75rem] border border-musgo/20 bg-carbon/40 p-3"><p className={accent ? "text-xl font-semibold tabular-nums text-arcilla" : "text-xl font-semibold tabular-nums text-crema/80"}>{value}</p><p className="mt-1 text-[9px] uppercase tracking-wider text-crema/30">{label}</p></div>; }
function ProgressCard({ label, current, total }: { label: string; current: number; total: number }) { const percent = total ? Math.round(current / total * 100) : 8; return <div className="mt-5 rounded-[0.875rem] border border-musgo/20 p-4"><div className="flex items-center justify-between text-xs text-crema/45"><span className="flex items-center gap-2"><Loader2 size={13} className="animate-spin text-arcilla" /> {label}</span><span className="tabular-nums">{current}/{total || "?"}</span></div><div className="mt-3 h-2 overflow-hidden rounded-full bg-musgo/20"><div className="h-full bg-arcilla transition-[width]" style={{ width: `${percent}%` }} /></div></div>; }
