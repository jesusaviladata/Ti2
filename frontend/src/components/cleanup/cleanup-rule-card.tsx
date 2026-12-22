"use client";

import { useState } from "react";
import { Loader2 } from "lucide-react";
import { useSaveCleanupSettings } from "@/hooks/useAgentCleanup";
import type { AgentCleanupSettings } from "@/types/agent";

const TARGETS = ["Log", "LogSec", "LogsRadian", "BD_log.txt", "Respuesta"];
const DAYS = ["Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom"];
const ZONES = [
  ["America/Mexico_City", "Ciudad de México"],
  ["America/Santo_Domingo", "Santo Domingo"],
  ["America/Bogota", "Bogotá"],
  ["America/Lima", "Lima"],
  ["UTC", "UTC"],
];
const MIN_SCHEDULED_DAYS = 7;

export function CleanupRuleCard({ agentId, settings, locked }: { agentId: string; settings: AgentCleanupSettings; locked: boolean }) {
  const [days, setDays] = useState(String(settings.minAgeDays));
  const [targets, setTargets] = useState(settings.targets);
  const [schedule, setSchedule] = useState(settings.schedule);
  const [message, setMessage] = useState<{ text: string; error: boolean } | null>(null);
  const save = useSaveCleanupSettings();

  const parsed = days.trim() === "" ? Number.NaN : Number(days);
  const validDays = Number.isInteger(parsed) && parsed >= 0 && parsed <= 3650;
  const problem = !validDays
    ? "Escriba un número de días entre 0 y 3650."
    : !targets.length
      ? "Seleccione al menos un objetivo."
      : schedule.enabled && parsed < MIN_SCHEDULED_DAYS
        ? `La limpieza programada conserva al menos ${MIN_SCHEDULED_DAYS} días.`
        : schedule.enabled && !schedule.weekdays.length
          ? "Seleccione al menos un día de la semana."
          : null;
  const zones = ZONES.some(([value]) => value === schedule.timezone) ? ZONES : [...ZONES, [schedule.timezone, schedule.timezone]];

  function toggle<T>(list: T[], value: T) {
    return list.includes(value) ? list.filter((item) => item !== value) : [...list, value];
  }

  async function submit() {
    setMessage(null);
    try {
      await save.mutateAsync({ agentId, minAgeDays: parsed, targets, schedule });
      setMessage({ text: "Regla guardada.", error: false });
    } catch (reason) {
      const value = reason as { response?: { data?: { error?: { message?: string } } } };
      setMessage({ text: value.response?.data?.error?.message ?? "No fue posible guardar la regla.", error: true });
    }
  }

  const field = "h-9 rounded-[0.625rem] border border-musgo/25 bg-musgo/10 px-3 text-xs text-crema/80 outline-none focus:border-arcilla/45";
  return (
    <section className="rounded-[1.1rem] border border-musgo/20 bg-musgo/[0.05] p-5">
      <h2 className="text-sm font-medium text-crema/80">Regla de limpieza</h2>
      <fieldset disabled={locked || save.isPending} className="mt-4 space-y-5 disabled:opacity-50">
        <label className="flex items-center justify-between gap-3 text-xs text-crema/70">
          Conservar los últimos
          <span className="flex items-center gap-2"><input type="number" min={0} max={3650} value={days} onChange={(event) => setDays(event.target.value)} className={`${field} w-20 text-right tabular-nums`} /> días</span>
        </label>

        <div>
          <p className="text-xs text-crema/70">Qué se limpia</p>
          <div className="mt-2 space-y-2">
            {TARGETS.map((target) => (
              <label key={target} className="flex cursor-pointer items-center gap-2 font-mono text-xs text-crema/80">
                <input type="checkbox" checked={targets.includes(target)} onChange={() => setTargets(toggle(targets, target))} /> {target}
              </label>
            ))}
          </div>
          <p className={targets.includes("Respuesta") ? "mt-2 text-xs leading-relaxed text-amber-300" : "mt-2 text-xs leading-relaxed text-crema/55"}>
            Respuesta puede guardar acuses fiscales. Actívela solo si confirmó que no se necesitan.
          </p>
        </div>

        <div className="border-t border-musgo/20 pt-4">
          <label className="flex cursor-pointer items-center gap-2 text-xs text-crema/80">
            <input type="checkbox" checked={schedule.enabled} disabled={!settings.propertiesSaved && !schedule.enabled} onChange={(event) => setSchedule({ ...schedule, enabled: event.target.checked })} /> Limpiar automáticamente
          </label>
          {!settings.propertiesSaved ? <p className="mt-2 text-xs leading-relaxed text-crema/55">Disponible después de validar y guardar la raíz.</p> : null}
          {schedule.enabled ? (
            <div className="mt-3 space-y-3">
              <div className="grid grid-cols-7 gap-1" role="group" aria-label="Días de la semana">
                {DAYS.map((label, index) => {
                  const active = schedule.weekdays.includes(index);
                  return <button key={label} type="button" aria-pressed={active} onClick={() => setSchedule({ ...schedule, weekdays: toggle(schedule.weekdays, index) })} className={active ? "h-8 rounded-[0.5rem] bg-arcilla text-xs font-medium text-carbon" : "h-8 rounded-[0.5rem] border border-musgo/25 text-xs text-crema/60"}>{label}</button>;
                })}
              </div>
              <div className="flex gap-2">
                <input type="time" aria-label="Hora" value={schedule.localTime} onChange={(event) => setSchedule({ ...schedule, localTime: event.target.value })} className={`${field} w-28`} />
                <select aria-label="Zona horaria" value={schedule.timezone} onChange={(event) => setSchedule({ ...schedule, timezone: event.target.value })} className={`${field} min-w-0 flex-1`}>
                  {zones.map(([value, label]) => <option key={value} value={value} className="bg-carbon">{label}</option>)}
                </select>
              </div>
              <p className="text-xs leading-relaxed text-crema/60">Borra sin pedir confirmación en todas las propiedades guardadas. El resultado queda en el historial y en las notificaciones.</p>
            </div>
          ) : null}
          {settings.nextRunAt ? <p className="mt-3 text-xs text-crema/70">Próxima: {new Date(settings.nextRunAt).toLocaleString("es", { dateStyle: "medium", timeStyle: "short" })}</p> : null}
        </div>

        <button type="button" onClick={submit} disabled={Boolean(problem)} className="flex h-9 w-full items-center justify-center gap-2 rounded-[0.625rem] border border-arcilla/30 bg-arcilla/10 text-xs text-arcilla disabled:opacity-40">
          {save.isPending ? <Loader2 size={13} className="animate-spin" /> : null} Guardar regla
        </button>
      </fieldset>
      {problem ? <p className="mt-3 text-xs text-amber-300">{problem}</p> : null}
      {message ? <p role="status" className={message.error ? "mt-3 text-xs text-red-400" : "mt-3 text-xs text-green-300"}>{message.text}</p> : null}
      {locked ? <p className="mt-3 text-xs text-crema/55">Para cambiar la regla, termine o descarte la simulación actual.</p> : null}
    </section>
  );
}
