import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import LoginPage from "@/app/login/page";
import { LOGIN } from "@/lib/strings";

const replaceMock = vi.fn();

const routerReplaceMock = vi.fn();

vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: routerReplaceMock }),
}));

// Mock @base-ui/react/button to render a simple <button> for testing
vi.mock("@base-ui/react/button", () => ({
  Button: ({
    children,
    className,
    disabled,
    ...props
  }: {
    children: React.ReactNode;
    className?: string;
    disabled?: boolean;
    [key: string]: unknown;
  }) => (
    <button className={className} disabled={disabled} {...props}>
      {children}
    </button>
  ),
}));

describe("LoginPage", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    replaceMock.mockReset();
    routerReplaceMock.mockReset();
    vi.stubGlobal("location", { replace: replaceMock });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("renders login form", () => {
    render(<LoginPage />);
    expect(screen.getByText("Nuri-Quant")).toBeInTheDocument();
    expect(screen.getByText(LOGIN.SUBTITLE)).toBeInTheDocument();
    expect(screen.getByPlaceholderText(LOGIN.PASSWORD_PLACEHOLDER)).toBeInTheDocument();
    expect(screen.getByText(LOGIN.SUBMIT)).toBeInTheDocument();
  });

  it("renders password input with type=password", () => {
    render(<LoginPage />);
    const input = screen.getByPlaceholderText(LOGIN.PASSWORD_PLACEHOLDER);
    expect(input).toHaveAttribute("type", "password");
  });

  it("disables submit button when password is empty", () => {
    render(<LoginPage />);
    const button = screen.getByText(LOGIN.SUBMIT);
    expect(button).toBeDisabled();
  });

  it("enables submit button when password is entered", () => {
    render(<LoginPage />);
    const input = screen.getByPlaceholderText(LOGIN.PASSWORD_PLACEHOLDER);
    fireEvent.change(input, { target: { value: "secretpass" } });
    const button = screen.getByText(LOGIN.SUBMIT);
    expect(button).not.toBeDisabled();
  });

  it("shows error message on failed login", async () => {
    global.fetch = vi.fn().mockResolvedValue({ ok: false, status: 401 });

    render(<LoginPage />);
    const input = screen.getByPlaceholderText(LOGIN.PASSWORD_PLACEHOLDER);
    fireEvent.change(input, { target: { value: "wrongpass" } });
    fireEvent.submit(input.closest("form")!);

    await waitFor(() => {
      expect(screen.getByText(LOGIN.ERROR_INVALID_PASSWORD)).toBeInTheDocument();
    });
  });

  it("says login is temporarily blocked on 429 instead of blaming the password", async () => {
    global.fetch = vi.fn().mockResolvedValue({ ok: false, status: 429 });

    render(<LoginPage />);
    const input = screen.getByPlaceholderText(LOGIN.PASSWORD_PLACEHOLDER);
    fireEvent.change(input, { target: { value: "correctpass" } });
    fireEvent.submit(input.closest("form")!);

    expect(await screen.findByText(LOGIN.ERROR_RATE_LIMITED)).toBeInTheDocument();
    expect(screen.queryByText(LOGIN.ERROR_INVALID_PASSWORD)).not.toBeInTheDocument();
  });

  it.each([400, 500, 503])("shows a generic error on %i", async (status) => {
    global.fetch = vi.fn().mockResolvedValue({ ok: false, status });

    render(<LoginPage />);
    const input = screen.getByPlaceholderText(LOGIN.PASSWORD_PLACEHOLDER);
    fireEvent.change(input, { target: { value: "correctpass" } });
    fireEvent.submit(input.closest("form")!);

    expect(await screen.findByText(LOGIN.ERROR_FAILED)).toBeInTheDocument();
    expect(screen.queryByText(LOGIN.ERROR_INVALID_PASSWORD)).not.toBeInTheDocument();
  });

  it("opens / as a new document on successful login, not through the client router cache", async () => {
    global.fetch = vi.fn().mockResolvedValue({ ok: true });

    render(<LoginPage />);
    const input = screen.getByPlaceholderText(LOGIN.PASSWORD_PLACEHOLDER);
    fireEvent.change(input, { target: { value: "correctpass" } });
    fireEvent.submit(input.closest("form")!);

    await waitFor(() => {
      expect(replaceMock).toHaveBeenCalledWith("/");
    });
    expect(routerReplaceMock).not.toHaveBeenCalled();
  });

  it("sends POST to /api/auth with password", async () => {
    global.fetch = vi.fn().mockResolvedValue({ ok: true });

    render(<LoginPage />);
    const input = screen.getByPlaceholderText(LOGIN.PASSWORD_PLACEHOLDER);
    fireEvent.change(input, { target: { value: "mypassword" } });
    fireEvent.submit(input.closest("form")!);

    await waitFor(() => {
      expect(fetch).toHaveBeenCalledWith("/api/auth", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ password: "mypassword" }),
      });
    });
  });

  it("shows loading state during submission", async () => {
    // Use a never-resolving promise to keep the loading state active
    let resolvePromise: (value: { ok: boolean }) => void;

    const pendingPromise = new Promise<{ ok: boolean }>((resolve) => {
      resolvePromise = resolve;
    });

    global.fetch = vi.fn().mockReturnValue(pendingPromise);

    render(<LoginPage />);
    const input = screen.getByPlaceholderText(LOGIN.PASSWORD_PLACEHOLDER);
    fireEvent.change(input, { target: { value: "pass" } });
    fireEvent.submit(input.closest("form")!);

    await waitFor(() => {
      expect(screen.getByText(LOGIN.SUBMITTING)).toBeInTheDocument();
    });

    // Clean up
    resolvePromise!({ ok: true });
  });

  it("re-enables button after failed login", async () => {
    global.fetch = vi.fn().mockResolvedValue({ ok: false, status: 401 });

    render(<LoginPage />);
    const input = screen.getByPlaceholderText(LOGIN.PASSWORD_PLACEHOLDER);
    fireEvent.change(input, { target: { value: "wrongpass" } });
    fireEvent.submit(input.closest("form")!);

    await waitFor(() => {
      expect(screen.getByText(LOGIN.ERROR_INVALID_PASSWORD)).toBeInTheDocument();
    });

    // 로딩 문구가 아니라 제출 문구로 돌아와야 한다
    expect(screen.getByText(LOGIN.SUBMIT)).toBeInTheDocument();
  });

  it("clears error when resubmitting", async () => {
    let callCount = 0;
    global.fetch = vi.fn().mockImplementation(() => {
      callCount++;

      if (callCount === 1) return Promise.resolve({ ok: false, status: 401 });

      return Promise.resolve({ ok: true });
    });

    render(<LoginPage />);
    const input = screen.getByPlaceholderText(LOGIN.PASSWORD_PLACEHOLDER);

    // First attempt: fails
    fireEvent.change(input, { target: { value: "wrong" } });
    fireEvent.submit(input.closest("form")!);
    await waitFor(() => {
      expect(screen.getByText(LOGIN.ERROR_INVALID_PASSWORD)).toBeInTheDocument();
    });

    // Second attempt: error should clear during submission
    fireEvent.change(input, { target: { value: "correct" } });
    fireEvent.submit(input.closest("form")!);
    await waitFor(() => {
      expect(screen.queryByText(LOGIN.ERROR_INVALID_PASSWORD)).not.toBeInTheDocument();
    });
  });

  it("password input is focused by default", () => {
    render(<LoginPage />);
    const input = screen.getByPlaceholderText(LOGIN.PASSWORD_PLACEHOLDER);
    // React autoFocus prop triggers focus in jsdom
    expect(input).toHaveFocus();
  });

  it("resets loading and shows error on network failure", async () => {
    global.fetch = vi.fn().mockRejectedValue(new Error("Network error"));

    render(<LoginPage />);
    const input = screen.getByPlaceholderText(LOGIN.PASSWORD_PLACEHOLDER);
    fireEvent.change(input, { target: { value: "pass" } });
    fireEvent.submit(input.closest("form")!);

    await waitFor(() => {
      expect(screen.getByText(LOGIN.ERROR_NETWORK)).toBeInTheDocument();
    });

    const button = screen.getByText(LOGIN.SUBMIT);
    expect(button).not.toBeDisabled();
  });

  // 제품명만 영문으로 남긴다. 상수 값이 영어로 바뀌어도 잡히도록 렌더 결과를 본다.
  describe("has no English copy besides the product name", () => {
    function englishCopy(container: HTMLElement): string[] {
      const attributes = ["placeholder", "aria-label", "title", "alt"];

      const copy = [...container.querySelectorAll("*")].flatMap((el) => [
        ...[...el.childNodes].flatMap((n) => (n instanceof Text ? [n.data] : [])),
        ...attributes.map((name) => el.getAttribute(name) ?? ""),
      ]);

      return copy.filter((text) => /[A-Za-z]/.test(text.replace("Nuri-Quant", "")));
    }

    function submit() {
      const { container } = render(<LoginPage />);
      const input = container.querySelector("input")!;
      fireEvent.change(input, { target: { value: "pass" } });
      fireEvent.submit(input.closest("form")!);

      return container;
    }

    it("in the initial state", () => {
      const { container } = render(<LoginPage />);
      expect(container).toHaveTextContent("Nuri-Quant");
      expect(englishCopy(container)).toEqual([]);
    });

    it("while submitting", () => {
      global.fetch = vi.fn().mockReturnValue(new Promise(() => {}));
      const container = submit();
      expect(container.querySelector("button")).toHaveTextContent(/[가-힣]/);
      expect(englishCopy(container)).toEqual([]);
    });

    it.each([
      ["401", () => Promise.resolve({ ok: false, status: 401 })],
      ["429", () => Promise.resolve({ ok: false, status: 429 })],
      ["500", () => Promise.resolve({ ok: false, status: 500 })],
      ["network", () => Promise.reject(new Error("Network error"))],
    ])("after a %s error", async (_name, respond) => {
      global.fetch = vi.fn().mockImplementation(respond);
      const container = submit();
      await waitFor(() => expect(container.querySelector("form p")).toHaveTextContent(/\S/));
      expect(englishCopy(container)).toEqual([]);
    });
  });
});
