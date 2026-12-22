"use client";

import { useMemo, useState } from "react";
import { Check, Search } from "lucide-react";
import { cn, formatBytes } from "@/lib/utils";
import type { DatabaseInfo } from "@/types/backup";

const GB = 1024 ** 3;

const SIZE_FILTERS = [
  { id: "all", label: "Todas", min: 0, max: Infinity },
  { id: "s", label: "Menos de 1 GB", min: 0, max: GB },
  { id: "m", label: "1 a 10 GB", min: GB, max: 10 * GB },
  { id: "l", label: "10 a 50 GB", min: 10 * GB, max: 50 * GB },
  { id: "xl", label: "Más de 50 GB", min: 50 * GB, max: Infinity },
] as const;

export type DatabaseOrder = "small" | "large" | "name";

export function sortDatabases(databases: DatabaseInfo[], order: DatabaseOrder): DatabaseInfo[] {
  const byName = (a: DatabaseInfo, b: DatabaseInfo) => a.name.localeCompare(b.name, "es", { numeric: true });
  if (order === "name") return [...databases].sort(byName);
  // Las bases sin tamaño conocido van al final en ambos sentidos.
  const missing = order === "small" ? Infinity : -Infinity;
  const direction = order === "small" ? 1 : -1;
  return [...databases].sort((a, b) => {
    const left = a.sizeBytes ?? missing;
    const right = b.sizeBytes ?? missing;
    return left === right ? byName(a, b) : (left < right ? -1 : 1) * direction;
  });
}

/**
 * Selector de bases con filtro por tamaño. `selected` se entrega siempre en el orden
 * elegido, porque el agente respalda las bases en el orden en que las recibe.
 */
export function DatabasePicker({
  databases,
  selected,
  onChange,
  order,
  onOrderChange,
}: {
  databases: DatabaseInfo[];
  selected: string[];
  onChange: (names: string[]) => void;
  order: DatabaseOrder;
  onOrderChange: (order: DatabaseOrder) => void;
}) {
  const [search, setSearch] = useState("");
  const [sizeId, setSizeId] = useState<(typeof SIZE_FILTERS)[number]["id"]>("all");
  const hasSizes = databases.some((item) => item.sizeBytes != null);
  const chosen = useMemo(() => new Set(selected), [selected]);
  const sorted = useMemo(() => sortDatabases(databases, order), [databases, order]);
  const range = SIZE_FILTERS.find((item) => item.id === sizeId)!;
  const inRange = (item: DatabaseInfo, filter: { id: string; min: number; max: number }) =>
    filter.id === "all" || (item.sizeBytes != null && item.sizeBytes >= filter.min && item.sizeBytes < filter.max);
  const visible = sorted.filter(
    (item) => item.name.toLowerCase().includes(search.trim().toLowerCase()) && inRange(item, range),
  );
  const visibleChosen = visible.filter((item) => chosen.has(item.name)).length;
  const picked = databases.filter((item) => chosen.has(item.name));
  const total = picked.reduce((sum, item) => sum + (item.sizeBytes ?? 0), 0);
  const largest = Math.max(0, ...picked.map((item) => item.sizeBytes ?? 0));

  function emit(names: Set<string>, nextOrder = order) {
    onChange(sortDatabases(databases, nextOrder).filter((item) => names.has(item.name)).map((item) => item.name));
  }

  function toggle(name: string) {
    const next = new Set(chosen);
    if (!next.delete(name)) next.add(name);
    emit(next);
  }

  function toggleVisible() {
    const next = new Set(chosen);
    const remove = visibleChosen === visible.length;
    visible.forEach((item) => (remove ? next.delete(item.name) : next.add(item.name)));
    emit(next);
  }

  return (
    <div className="overflow-hidden rounded-[0.75rem] border border-crema/[0.1]">
      <div className="flex flex-wrap items-center gap-2 border-b border-crema/[0.07] px-3 py-2">
        <div className="flex min-w-[9rem] flex-1 items-center gap-2">
          <Search size={13} className="shrink-0 text-crema/50" aria-hidden="true" />
          <input
            value={search}
            onChange={(event) => setSearch(event.target.value)}
            placeholder="Buscar por nombre"
            aria-label="Buscar base por nombre"
            className="h-8 w-full min-w-0 bg-transparent text-xs text-crema placeholder:text-crema/45 focus:outline-none"
          />
        </div>
        <select
          value={order}
          onChange={(event) => {
            const next = event.target.value as DatabaseOrder;
            onOrderChange(next);
            emit(chosen, next);
          }}
          aria-label="Orden en que se respaldan"
          className="h-8 rounded-[0.5rem] border border-crema/[0.1] bg-carbon px-2 text-xs text-crema/80"
        >
          <option value="small" disabled={!hasSizes}>Primero las pequeñas</option>
          <option value="large" disabled={!hasSizes}>Primero las grandes</option>
          <option value="name">Por nombre</option>
        </select>
      </div>

      {hasSizes ? (
        <div className="flex flex-wrap gap-1.5 border-b border-crema/[0.07] px-3 py-2" role="group" aria-label="Filtrar por tamaño">
          {SIZE_FILTERS.map((filter) => {
            const count = databases.filter((item) => inRange(item, filter)).length;
            return (
              <button
                key={filter.id}
                type="button"
                aria-pressed={sizeId === filter.id}
                disabled={!count}
                onClick={() => setSizeId(filter.id)}
                className={cn(
                  "rounded-[0.5rem] border px-2 py-1 text-xs tabular-nums transition-colors disabled:opacity-35",
                  sizeId === filter.id
                    ? "border-arcilla/40 bg-arcilla/10 text-arcilla"
                    : "border-crema/[0.1] text-crema/65 hover:text-crema",
                )}
              >
                {filter.label} ({count})
              </button>
            );
          })}
        </div>
      ) : (
        <p className="border-b border-crema/[0.07] px-3 py-2 text-xs text-crema/55">
          Para ver y filtrar por tamaño, actualiza el agente de este servidor a la versión 0.5.4 y revisa sus permisos en SQL Server.
        </p>
      )}

      <button
        type="button"
        onClick={toggleVisible}
        disabled={!visible.length}
        className="flex w-full items-center gap-2 border-b border-crema/[0.07] px-3 py-2 text-left text-xs text-crema/75 transition-colors hover:bg-crema/[0.04] disabled:opacity-40"
      >
        <Box checked={visible.length > 0 && visibleChosen === visible.length} partial={visibleChosen > 0} />
        {visible.length && visibleChosen === visible.length ? "Quitar" : "Seleccionar"} las {visible.length} mostradas
      </button>

      <ul className="max-h-56 overflow-y-auto p-1">
        {visible.map((item) => (
          <li key={item.name}>
            <button
              type="button"
              role="checkbox"
              aria-checked={chosen.has(item.name)}
              onClick={() => toggle(item.name)}
              className="flex w-full items-center gap-2 rounded-[0.5rem] px-2 py-1.5 text-left text-xs text-crema/80 transition-colors hover:bg-crema/[0.04]"
            >
              <Box checked={chosen.has(item.name)} />
              <span className="min-w-0 flex-1 truncate font-mono" title={item.name}>{item.name}</span>
              <span className="shrink-0 tabular-nums text-crema/60">{item.sizeBytes != null ? formatBytes(item.sizeBytes, 1) : "—"}</span>
            </button>
          </li>
        ))}
        {!visible.length ? <li className="px-3 py-4 text-center text-xs text-crema/55">Ninguna base coincide con el filtro.</li> : null}
      </ul>

      <p className="border-t border-crema/[0.07] px-3 py-2 text-xs tabular-nums text-crema/65" role="status">
        {picked.length} de {databases.length} seleccionadas
        {hasSizes && picked.length ? ` · ${formatBytes(total, 1)} en total · la mayor, ${formatBytes(largest, 1)}` : ""}
      </p>
    </div>
  );
}

function Box({ checked, partial = false }: { checked: boolean; partial?: boolean }) {
  return (
    <span
      aria-hidden="true"
      className={cn(
        "grid h-3.5 w-3.5 shrink-0 place-items-center rounded-sm",
        checked ? "bg-arcilla text-tinta" : "border border-crema/30",
      )}
    >
      {checked ? <Check size={9} /> : partial ? <span className="h-0.5 w-1.5 bg-arcilla" /> : null}
    </span>
  );
}
