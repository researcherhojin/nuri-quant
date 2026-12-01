import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { PIPELINE } from "@/lib/strings";
import { DeliveryHistory } from "./delivery-history";

const copy = PIPELINE.DELIVERY;

const claimed = "2026-12-01T07:02:00+09:00";

const row = {
  id: 17, channel: "brief", status: "delivery_unknown", created_at: claimed,
  scheduled_for: claimed, sent_at: null, expires_at: null, attempt_count: 2,
  attempts: [
    { attempt: 1, outcome: "released", claimed_at: claimed, started_at: null, finished_at: claimed },
    { attempt: 2, outcome: "delivery_unknown", claimed_at: claimed, started_at: claimed, finished_at: claimed },
  ],
};

const clickSearch = () => fireEvent.click(screen.getByRole("button", { name: copy.SEARCH }));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("DeliveryHistory", () => {
  it("looks up an exact private key outside the URL and displays each attempt", async () => {
    const request = vi.fn().mockResolvedValue(Response.json({ deliveries: [row] }));
    vi.stubGlobal("fetch", request);
    render(<DeliveryHistory />);
    expect(request).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText(copy.ID), { target: { value: "17" } });
    fireEvent.change(screen.getByLabelText(copy.KEY), { target: { value: "decision:합성" } });
    expect(screen.getByLabelText(copy.KEY)).not.toHaveAttribute("name");
    fireEvent.change(screen.getByLabelText(copy.CHANNEL), { target: { value: "brief" } });
    fireEvent.change(screen.getByLabelText(copy.STATUS), { target: { value: "delivery_unknown" } });
    clickSearch();
    expect(await screen.findByText("#17 · brief")).toBeVisible();
    expect(request).toHaveBeenCalledWith("/api/pipeline/deliveries?outbox_id=17&channel=brief&status=delivery_unknown", {
      cache: "no-store", headers: { "X-Outbox-Key": encodeURIComponent("decision:합성") },
    });
    fireEvent.click(screen.getByText("#17 · brief"));
    expect(screen.getByText(`${copy.ATTEMPT} 1 · ${copy.RELEASED}`)).toBeVisible();
    expect(screen.getByText(`${copy.ATTEMPT} 2 · ${copy.STATUS_LABEL.delivery_unknown}`)).toBeVisible();
    expect(screen.getByText(`${copy.STARTED} 2026-12-01 07:02:00`)).toBeVisible();
    expect(screen.queryByText(copy.PARTIAL)).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(copy.ID), { target: { value: "18" } });
    expect(screen.queryByText("#17 · brief")).not.toBeInTheDocument();
  });

  it("distinguishes legacy gaps, zero matches, failed reads and malformed history", async () => {
    const request = vi.fn()
      .mockResolvedValueOnce(Response.json({ deliveries: [{ ...row, status: "dropped", attempts: [] }] }))
      .mockResolvedValueOnce(Response.json({ deliveries: [] }))
      .mockResolvedValueOnce(new Response(null, { status: 503 }))
      .mockResolvedValueOnce(Response.json({ count: 0 }));

    vi.stubGlobal("fetch", request);
    render(<DeliveryHistory />);
    clickSearch();
    expect(screen.getByText(copy.LOADING)).toBeVisible();
    fireEvent.click(await screen.findByText("#17 · brief"));
    expect(screen.getByText(copy.PARTIAL)).toBeVisible();
    expect(screen.getByText(copy.NO_ATTEMPTS)).toBeVisible();
    clickSearch();
    expect(await screen.findByText(copy.EMPTY)).toBeVisible();
    clickSearch();
    expect(await screen.findByText(copy.ERROR)).toBeVisible();
    clickSearch();
    expect(await screen.findByText(copy.ERROR)).toBeVisible();
    expect(screen.queryByText(copy.EMPTY)).not.toBeInTheDocument();
  });
});
