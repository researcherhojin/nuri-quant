"use client";

import { useRef, useState, type FormEvent } from "react";
import { z } from "zod";
import { PIPELINE } from "@/lib/strings";

const copy = PIPELINE.DELIVERY;

const channels = z.enum(["brief", "ops", "incidents", "rollout", "agent_control", "agent_dev_log"]);

const statuses = z.enum(["pending", "claimed", "sending", "sent", "failed", "dropped", "expired", "delivery_unknown"]);

const stamp = z.iso.datetime({ offset: true }).nullable();

const attemptSchema = z.object({
  attempt: z.number().int(), outcome: z.union([statuses, z.literal("released")]),
  claimed_at: stamp, started_at: stamp, finished_at: stamp,
});

const deliverySchema = z.object({
  id: z.number().int(), channel: channels, status: statuses,
  created_at: stamp, scheduled_for: stamp, expires_at: stamp, sent_at: stamp,
  attempt_count: z.number().int(), attempts: z.array(attemptSchema),
});

const historySchema = z.object({ deliveries: z.array(deliverySchema) });

type Delivery = z.infer<typeof deliverySchema>;

type Result = Delivery[] | "idle" | "loading" | "error";

function time(value: string | null) {
  return value?.slice(0, 19).replace("T", " ") ?? "—";
}

function DeliveryRow({ row }: { row: Delivery }) {
  return (
    <details className="border-t border-border py-2.5">
      <summary className="cursor-pointer text-sm">
        <span className="font-medium">#{row.id} · {row.channel}</span>
        <span className="mx-2">{copy.STATUS_LABEL[row.status]}</span>
        <span className="text-xs text-muted-foreground">{copy.ISSUED} {time(row.created_at)}</span>
      </summary>
      <div className="mt-2 space-y-2 pl-4 text-xs">
        <p className="flex flex-wrap gap-x-4 gap-y-1 text-muted-foreground">
          <span>{copy.SCHEDULED} {time(row.scheduled_for)}</span>
          <span>{copy.EXPIRES} {time(row.expires_at)}</span>
          <span>{copy.SENT} {time(row.sent_at)}</span>
        </p>
        {row.attempt_count > row.attempts.length && <p className="text-amber-400">{copy.PARTIAL}</p>}
        {!row.attempts.length && <p>{copy.NO_ATTEMPTS}</p>}
        <ol className="space-y-2">
          {row.attempts.map((attempt) => (
            <li key={attempt.attempt}>
              <span className="font-medium">{copy.ATTEMPT} {attempt.attempt} · {attempt.outcome === "released" ? copy.RELEASED : copy.STATUS_LABEL[attempt.outcome]}</span>
              <div className="flex flex-wrap gap-x-4 gap-y-1 text-muted-foreground">
                <span>{copy.CLAIMED} {time(attempt.claimed_at)}</span>
                <span>{copy.STARTED} {time(attempt.started_at)}</span>
                <span>{copy.FINISHED} {time(attempt.finished_at)}</span>
              </div>
            </li>
          ))}
        </ol>
      </div>
    </details>
  );
}

const control = "block w-full rounded-md border border-input bg-background px-2 py-1.5 text-sm text-foreground";

export function DeliveryHistory() {
  const [result, setResult] = useState<Result>("idle");
  const keyInput = useRef<HTMLInputElement>(null);

  async function search(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const fields = new FormData(event.currentTarget);
    const query = new URLSearchParams();

    for (const name of ["outbox_id", "channel", "status"]) {
      const value = fields.get(name)?.toString();

      if (value) query.set(name, value);
    }

    const key = keyInput.current?.value.trim();
    setResult("loading");

    try {
      const response = await fetch(`/api/pipeline/deliveries?${query}`, {
        cache: "no-store", headers: key ? { "X-Outbox-Key": encodeURIComponent(key) } : {},
      });

      if (!response.ok) throw new Error("unavailable");
      setResult(historySchema.parse(await response.json()).deliveries);
    } catch {
      setResult("error");
    }
  }

  return (
    <section aria-labelledby="delivery-history-title" className="rounded-xl border border-border bg-card p-4">
      <h2 id="delivery-history-title" className="font-medium">{copy.TITLE}</h2>
      <p className="mt-1 text-xs text-muted-foreground">{copy.HELP}</p>
      <form className="my-3" onSubmit={search} onChange={() => setResult("idle")}>
        <fieldset disabled={result === "loading"} className="flex flex-wrap items-end gap-2 text-xs">
          <label>{copy.ID}<input className={control} name="outbox_id" type="number" min="1" step="1" /></label>
          <label>{copy.KEY}<input className={control} ref={keyInput} maxLength={400} autoComplete="off" /></label>
          <label>{copy.CHANNEL}
            <select className={control} name="channel">
              <option value="">{copy.ALL}</option>
              {channels.options.map((channel) => <option key={channel}>{channel}</option>)}
            </select>
          </label>
          <label>{copy.STATUS}
            <select className={control} name="status">
              <option value="">{copy.ALL}</option>
              {statuses.options.map((status) => <option key={status} value={status}>{copy.STATUS_LABEL[status]}</option>)}
            </select>
          </label>
          <button className="rounded-md border border-input px-3 py-1.5 text-sm hover:bg-muted disabled:opacity-50" type="submit">{copy.SEARCH}</button>
        </fieldset>
      </form>
      <div aria-live="polite">
        {result === "loading" && <p className="text-sm">{copy.LOADING}</p>}
        {result === "error" && <p className="text-sm text-amber-400">{copy.ERROR}</p>}
        {Array.isArray(result) && (result.length ? (
          <>
            <p className="mb-2 text-xs text-muted-foreground">{copy.TIMEZONE}</p>
            {result.map((row) => <DeliveryRow key={row.id} row={row} />)}
          </>
        ) : <p className="text-sm">{copy.EMPTY}</p>)}
      </div>
    </section>
  );
}
