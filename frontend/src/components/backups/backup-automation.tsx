"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { CalendarClock, Check, Database, Power, Trash2, X } from "lucide-react";
import { DatabasePicker, sortDatabases, type DatabaseOrder } from "@/components/backups/database-picker";
import { Button } from "@/components/ui/button";
import { SURFACE } from "@/components/ui/page-header";
import { cn, isAgentModuleDisabled } from "@/lib/utils";
import {
  useAgentBackupPlans,
  useAgentDatabases,
  useBackupAgents,
  useCreateAgentBackupPlan,
  useDeleteAgentBackupPlan,
  useUpdateAgentBackupPlan,
} from "@/hooks/useBackups";

const INPUT = "w-full rounded-xl border border-musgo/25 bg-musgo/10 px-3 py-2.5 text-sm text-crema outline-none focus:border-arcilla/50";
const DAY_LABELS = ["L", "Ma", "Mi", "J", "V", "S", "D"];

function scheduleSummary(fullDays: number[], differentialDays: number[]) {
  const full = fullDays.map((day) => DAY_LABELS[day]).join("/");
  const differential = differentialDays.map((day) => DAY_LABELS[day]).join("/");
  return differential ? `Full ${full} · Diferencial ${differential}` : `Full ${full}`;
}

function displayDate(value?: string | null) {
  if (!value) return "Pendiente";
  return new Intl.DateTimeFormat("es-MX", {
    dateStyle: "medium",
    timeStyle: "short",
    timeZone: "America/Mexico_City",
  }).format(new Date(value));
}

export function BackupAutomationList({ onNew }: { onNew: () => void }) {
  const { data, isLoading, error } = useAgentBackupPlans();
  const moduleOff = isAgentModuleDisabled(error);
  const update = useUpdateAgentBackupPlan();
  const remove = useDeleteAgentBackupPlan();
  const plans = data?.items ?? [];

  return (
    <section className={cn(SURFACE, "space-y-4 p-5")}>
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div>
          <h2 className="text-[15px] font-semibold text-crema">Planes automáticos</h2>
          <p className="mt-1 text-sm text-crema/60">Full lunes, miércoles y viernes · diferencial martes y jueves. Cada agente procesa sus bases en lotes de hasta 100.</p>
        </div>
        <Button onClick={onNew} variant="outline" size="sm" className="shrink-0 gap-2 self-start" disabled={moduleOff}>
          <CalendarClock size={14} /> Programar
        </Button>
      </div>

      {isLoading && <p className="text-sm text-crema/55" role="status">Cargando planes…</p>}
      {moduleOff && (
        <p className="rounded-[0.7rem] border border-crema/[0.08] px-4 py-3 text-sm text-crema/65">
          Los planes automáticos usan el agente Windows, y ese módulo está desactivado en este servidor.
        </p>
      )}
      {!isLoading && !moduleOff && error && (
        <p className="rounded-[0.7rem] border border-red-400/25 px-4 py-3 text-sm text-red-300" role="alert">
          No se pudieron cargar los planes. Vuelve a intentarlo en unos segundos.
        </p>
      )}
      {!isLoading && !error && plans.length === 0 && (
        <div className="rounded-[0.7rem] border border-dashed border-crema/[0.1] px-4 py-5 text-center text-sm text-crema/55">
          Todavía no hay planes automáticos.
        </div>
      )}
      {plans.map((plan) => (
        <div key={plan.id} className="flex flex-col gap-3 rounded-[0.7rem] border border-crema/[0.08] p-4 lg:flex-row lg:items-center">
          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-2">
              <span className={`h-2 w-2 rounded-full ${plan.enabled ? "bg-green-400" : "bg-crema/25"}`} />
              <p className="truncate text-sm font-medium text-crema">{plan.name}</p>
            </div>
            <p className="mt-1 text-xs tabular-nums text-crema/55">
              {scheduleSummary(plan.fullDays, plan.differentialDays)} · {plan.databaseNames.length} bases · {plan.localTime} CDMX · Próximo: {displayDate(plan.nextRunAt)}
            </p>
          </div>
          <button
            type="button"
            onClick={() => update.mutate({ planId: plan.id, payload: { enabled: !plan.enabled } })}
            className="inline-flex items-center justify-center gap-2 rounded-lg border border-musgo/25 px-3 py-2 text-xs text-crema/60 hover:text-crema"
          >
            <Power size={13} /> {plan.enabled ? "Pausar" : "Activar"}
          </button>
          <button
            type="button"
            onClick={() => {
              if (window.confirm(`¿Eliminar el plan ${plan.name}?`)) remove.mutate(plan.id);
            }}
            className="inline-flex items-center justify-center rounded-lg border border-red-500/20 p-2 text-red-400/70 hover:text-red-400"
            aria-label={`Eliminar ${plan.name}`}
          >
            <Trash2 size={14} />
          </button>
        </div>
      ))}
    </section>
  );
}

export function BackupAutomationModal({ open, onClose }: { open: boolean; onClose: () => void }) {
  const { data: agentsData } = useBackupAgents(open);
  const agents = agentsData?.items ?? [];
  const [agentId, setAgentId] = useState("");
  const [profileId, setProfileId] = useState("");
  const [destinationId, setDestinationId] = useState("");
  const [localTime, setLocalTime] = useState("02:00");
  const [fullDays, setFullDays] = useState<number[]>([0, 2, 4]);
  const [differentialDays, setDifferentialDays] = useState<number[]>([1, 3]);
  const [name, setName] = useState("Respaldos automáticos");
  const selectedAgent = useMemo(() => agents.find((item) => item.id === agentId), [agents, agentId]);
  const databases = useAgentDatabases(agentId, profileId, open && !!agentId && !!profileId);
  const create = useCreateAgentBackupPlan();
  const [databaseNames, setDatabaseNames] = useState<string[]>([]);
  const [order, setOrder] = useState<DatabaseOrder>("small");
  const details = databases.data?.databaseDetails;

  // Un plan nuevo empieza con todas las bases, como hasta ahora; se pueden quitar.
  // Solo se reinicia al abrir o cambiar de instancia, no cuando se refresca la lista.
  const loadedFor = useRef("");
  useEffect(() => {
    const key = `${agentId}|${profileId}`;
    if (!open) loadedFor.current = "";
    if (!open || !details || loadedFor.current === key) return;
    loadedFor.current = key;
    setDatabaseNames(sortDatabases(details, "small").map((item) => item.name));
    setOrder("small");
  }, [open, agentId, profileId, details]);

  useEffect(() => {
    if (open && !agentId && agents[0]) setAgentId(agents[0].id);
  }, [open, agents, agentId]);

  useEffect(() => {
    const firstProfile = selectedAgent?.sqlInstances[0]?.id ?? "";
    if (!selectedAgent?.sqlInstances.some((item) => item.id === profileId)) setProfileId(firstProfile);
    const firstDestination = selectedAgent?.backupDestinations[0]?.id ?? "";
    if (!selectedAgent?.backupDestinations.some((item) => item.id === destinationId)) setDestinationId(firstDestination);
  }, [selectedAgent, profileId, destinationId]);

  useEffect(() => {
    if (selectedAgent && profileId) {
      const label = selectedAgent.sqlInstances.find((item) => item.id === profileId)?.label ?? profileId;
      setName(`Automático - ${selectedAgent.hostname} - ${label}`);
    }
  }, [selectedAgent, profileId]);

  if (!open) return null;
  const error = (create.error as any)?.response?.data?.error?.message ?? (create.error ? "No se pudo guardar el plan" : "");

  function toggleDay(kind: "full" | "differential", day: number) {
    if (kind === "full") {
      setFullDays((current) => current.includes(day) ? current.filter((item) => item !== day) : [...current, day].sort());
      setDifferentialDays((current) => current.filter((item) => item !== day));
    } else {
      setDifferentialDays((current) => current.includes(day) ? current.filter((item) => item !== day) : [...current, day].sort());
      setFullDays((current) => current.filter((item) => item !== day));
    }
  }

  return (
    <div className="fixed inset-0 z-[80] flex items-center justify-center bg-black/65 p-4 backdrop-blur-sm">
      <div className="max-h-[92vh] w-full max-w-2xl overflow-y-auto rounded-[1.5rem] border border-musgo/40 bg-carbon shadow-2xl shadow-black/60">
        <div className="flex items-start justify-between border-b border-musgo/20 px-6 py-5">
          <div>
            <p className="font-mono text-[10px] uppercase tracking-[0.18em] text-arcilla">Programación automática</p>
            <h2 className="mt-1 text-2xl font-semibold text-crema">Full y diferenciales</h2>
          </div>
          <button onClick={onClose} className="p-2 text-crema/40 hover:text-crema" aria-label="Cerrar"><X size={18} /></button>
        </div>

        <div className="space-y-5 p-6">
          <div className="grid gap-4 sm:grid-cols-2">
            <label className="space-y-2 text-xs text-crema/45">
              Servidor / agente
              <select className={INPUT} value={agentId} onChange={(event) => setAgentId(event.target.value)}>
                {agents.map((agent) => <option key={agent.id} value={agent.id}>{agent.hostname} — {agent.status}</option>)}
              </select>
            </label>
            <label className="space-y-2 text-xs text-crema/45">
              Instancia SQL
              <select className={INPUT} value={profileId} onChange={(event) => setProfileId(event.target.value)}>
                {selectedAgent?.sqlInstances.map((profile) => <option key={profile.id} value={profile.id}>{profile.label}</option>)}
              </select>
            </label>
            <label className="space-y-2 text-xs text-crema/45">
              Destino
              <select className={INPUT} value={destinationId} onChange={(event) => setDestinationId(event.target.value)}>
                <option value="">Solo ZIP local</option>
                {selectedAgent?.backupDestinations.map((profile) => <option key={profile.id} value={profile.id}>{profile.label}</option>)}
              </select>
            </label>
            <label className="space-y-2 text-xs text-crema/45">
              Hora de inicio (Ciudad de México)
              <input className={INPUT} type="time" value={localTime} onChange={(event) => setLocalTime(event.target.value)} />
            </label>
          </div>

          <label className="block space-y-2 text-xs text-crema/45">
            Nombre del plan
            <input className={INPUT} value={name} onChange={(event) => setName(event.target.value)} maxLength={255} />
          </label>

          <div className="rounded-xl border border-musgo/20 bg-musgo/10 p-4">
            <div className="flex items-center gap-2 text-sm text-crema"><Database size={15} className="text-arcilla" /> Bases incluidas</div>
            {databases.isLoading && <p className="mt-2 font-mono text-xs text-crema/35">Consultando al agente…</p>}
            {details?.length ? (
              <div className="mt-3 space-y-2">
                <DatabasePicker databases={details} selected={databaseNames} onChange={setDatabaseNames} order={order} onOrderChange={setOrder} />
                <p className="text-xs text-crema/55">Se respaldan de una en una, en el orden elegido. Puedes crear otro plan para las bases grandes, a otra hora.</p>
              </div>
            ) : null}
            {databases.data?.error && <p className="mt-2 text-xs text-red-400">{databases.data.error}</p>}
          </div>

          <div className="overflow-x-auto rounded-xl border border-musgo/20 p-4">
            <div className="grid min-w-[520px] grid-cols-[120px_repeat(7,1fr)] gap-2 text-center">
              <span />
              {DAY_LABELS.map((day) => <span key={day} className="text-xs text-crema/40">{day}</span>)}
              <span className="self-center text-left text-xs text-crema/65">Full</span>
              {DAY_LABELS.map((_, day) => <DayButton key={`full-${day}`} selected={fullDays.includes(day)} onClick={() => toggleDay("full", day)} />)}
              <span className="self-center text-left text-xs text-crema/65">Diferencial</span>
              {DAY_LABELS.map((_, day) => <DayButton key={`differential-${day}`} selected={differentialDays.includes(day)} onClick={() => toggleDay("differential", day)} />)}
            </div>
          </div>
          <p className="text-xs text-crema/45">{fullDays.length ? scheduleSummary(fullDays, differentialDays) : "Seleccione al menos un día Full."}</p>
          <p className="font-mono text-[10px] leading-relaxed text-crema/35">
            La primera ejecución será Full para establecer una base válida, aunque corresponda a martes o jueves.
          </p>

          {error && <p className="rounded-lg border border-red-500/25 bg-red-500/5 px-3 py-2 text-xs text-red-400">{error}</p>}
        </div>

        <div className="flex justify-end gap-3 border-t border-musgo/20 px-6 py-4">
          <Button variant="outline" onClick={onClose}>Cancelar</Button>
          <Button
            disabled={!agentId || !profileId || !name.trim() || databaseNames.length === 0 || fullDays.length === 0 || create.isPending}
            onClick={() => create.mutate({
              name: name.trim(),
              agentId,
              sqlProfileId: profileId,
              destinationProfileId: destinationId || undefined,
              databaseNames,
              fullDays,
              differentialDays,
              localTime,
              timezone: "America/Mexico_City",
              enabled: true,
            }, { onSuccess: onClose })}
          >
            {create.isPending ? "Guardando…" : `Programar ${databaseNames.length} bases`}
          </Button>
        </div>
      </div>
    </div>
  );
}

function DayButton({ selected, onClick }: { selected: boolean; onClick: () => void }) {
  return (
    <button
      type="button"
      aria-pressed={selected}
      onClick={onClick}
      className={selected ? "mx-auto grid h-8 w-8 place-items-center rounded-lg border border-arcilla/40 bg-arcilla/15 text-arcilla" : "mx-auto grid h-8 w-8 place-items-center rounded-lg border border-musgo/25 text-crema/25 hover:border-arcilla/25"}
    >
      {selected ? <Check size={12} /> : null}
    </button>
  );
}
