import type { StepTimings as Timings } from "@/types/backup";

const STEPS = [
  ["backup", "crear .bak"],
  ["validate", "validar"],
  ["hash", "huella"],
  ["wait", "en espera"],
  ["send", "enviar"],
  ["verify", "comprobar"],
] as const;

const VERIFY_LABEL = { destination: "comprobar en el destino", network: "comprobar por la red" };

export function formatSeconds(seconds: number): string {
  if (seconds < 60) return `${Math.max(1, Math.round(seconds))} s`;
  const minutes = Math.round(seconds / 60);
  return minutes < 60 ? `${minutes} min` : `${Math.floor(minutes / 60)} h ${minutes % 60} min`;
}

function speed(bytes: number | null | undefined, seconds: number | undefined) {
  return bytes && seconds && seconds >= 1 ? ` (${Math.round(bytes / 1024 ** 2 / seconds)} MB/s)` : "";
}

/** Cuánto tardó cada paso, para saber si el freno es SQL, el disco o la red. */
export function StepTimings({ timings, archiveBytes, fileBytes }: { timings?: Timings | null; archiveBytes?: number | null; fileBytes?: number | null }) {
  if (!timings) return null;
  const steps = STEPS.filter(([key]) => (timings[key] ?? 0) >= 1);
  if (!steps.length) return null;
  const slowest = steps.reduce((a, b) => ((timings[a[0]] ?? 0) >= (timings[b[0]] ?? 0) ? a : b))[0];
  return (
    <p className="mt-1 text-[11px] leading-relaxed tabular-nums text-crema/55">
      {steps.map(([key, label], index) => (
        <span key={key} className={key === slowest ? "font-medium text-crema/85" : undefined}>
          {index ? " · " : ""}
          {key === "verify" ? VERIFY_LABEL[timings.verifiedAt ?? "network"] : label} {formatSeconds(timings[key]!)}
          {key === "send" ? speed(archiveBytes, timings.send) : key === "backup" ? speed(fileBytes, timings.backup) : ""}
        </span>
      ))}
    </p>
  );
}
