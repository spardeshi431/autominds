import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { vi } from "vitest";

vi.mock("../api", async (orig) => ({
  ...(await orig<typeof import("../api")>()),
  githubDeviceStart: vi.fn(), githubDevicePoll: vi.fn(), githubConnectToken: vi.fn(),
}));
import * as api from "../api";
import GitHubConnect from "./GitHubConnect";

const START = { user_code: "ABCD-1234", verification_uri: "https://github.com/login/device", expires_in: 900, interval: 5 };

beforeEach(() => {
  vi.resetAllMocks();
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.mocked(api.githubDeviceStart).mockResolvedValue(START);
});
afterEach(() => vi.useRealTimers());

function open(props: Partial<Parameters<typeof GitHubConnect>[0]> = {}) {
  const onClose = vi.fn();
  const onConnected = vi.fn();
  const view = render(<GitHubConnect clientIdSet onClose={onClose} onConnected={onConnected} {...props} />);
  return { onClose, onConnected, ...view };
}
const tick = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });

test("shows the code and link, polls at the server interval, and connects", async () => {
  vi.mocked(api.githubDevicePoll).mockResolvedValueOnce({ status: "pending", interval: 5 })
    .mockResolvedValueOnce({ status: "connected", login: "octo" });
  const { onConnected } = open();
  expect(await screen.findByText("ABCD-1234")).toBeInTheDocument();
  expect(screen.getByRole("link", { name: START.verification_uri })).toHaveAttribute("target", "_blank");
  expect(screen.getByText("Waiting for approval…")).toBeInTheDocument();
  await tick(4000);
  expect(api.githubDevicePoll).not.toHaveBeenCalled();
  await tick(1500);
  expect(api.githubDevicePoll).toHaveBeenCalledTimes(1);
  await tick(5000);
  expect(api.githubDevicePoll).toHaveBeenCalledTimes(2);
  expect(onConnected).toHaveBeenCalled();
  await tick(20000);
  expect(api.githubDevicePoll).toHaveBeenCalledTimes(2);
});

test("slow_down changes the interval", async () => {
  vi.mocked(api.githubDevicePoll).mockResolvedValue({ status: "slow_down", interval: 10 });
  open();
  await screen.findByText("ABCD-1234");
  await tick(5500);
  expect(api.githubDevicePoll).toHaveBeenCalledTimes(1);
  await tick(6000);
  expect(api.githubDevicePoll).toHaveBeenCalledTimes(1);
  await tick(5000);
  expect(api.githubDevicePoll).toHaveBeenCalledTimes(2);
});

test("stops polling when closed (unmounted)", async () => {
  vi.mocked(api.githubDevicePoll).mockResolvedValue({ status: "pending", interval: 5 });
  const { unmount } = open();
  await screen.findByText("ABCD-1234");
  await tick(5500);
  expect(api.githubDevicePoll).toHaveBeenCalledTimes(1);
  unmount();
  await tick(30000);
  expect(api.githubDevicePoll).toHaveBeenCalledTimes(1);
});

test("expired and denied stop polling and say so", async () => {
  vi.mocked(api.githubDevicePoll).mockResolvedValueOnce({ status: "expired" });
  open();
  await screen.findByText("ABCD-1234");
  await tick(5500);
  expect(screen.getByRole("alert")).toHaveTextContent("Code expired — try again");
  await tick(20000);
  expect(api.githubDevicePoll).toHaveBeenCalledTimes(1);
});

test("denied message", async () => {
  vi.mocked(api.githubDevicePoll).mockResolvedValueOnce({ status: "denied" });
  open();
  await screen.findByText("ABCD-1234");
  await tick(5500);
  expect(screen.getByRole("alert")).toHaveTextContent("Access denied");
});

test("token fallback: success", async () => {
  vi.mocked(api.githubConnectToken).mockResolvedValue({ connected: true, login: "octo", avatar_url: null, source: "token", client_id_set: true });
  const { onConnected } = open();
  await userEvent.click(await screen.findByRole("button", { name: "Use a token instead" }));
  expect(screen.getByText("Fine-grained: Contents and Pull requests read/write, Metadata read · Classic: repo")).toBeInTheDocument();
  const field = screen.getByLabelText("GitHub token");
  expect(field).toHaveAttribute("type", "password");
  await userEvent.type(field, "t0k");
  await userEvent.click(screen.getByRole("button", { name: "Connect" }));
  expect(api.githubConnectToken).toHaveBeenCalledWith("t0k");
  await vi.waitFor(() => expect(onConnected).toHaveBeenCalled());
});

test("token fallback: 422 shows the message in an alert", async () => {
  vi.mocked(api.githubConnectToken).mockRejectedValue(new api.ApiError(422, "GitHub rejected this token"));
  const { onConnected } = open();
  await userEvent.click(await screen.findByRole("button", { name: "Use a token instead" }));
  await userEvent.type(screen.getByLabelText("GitHub token"), "bad");
  await userEvent.click(screen.getByRole("button", { name: "Connect" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("GitHub rejected this token");
  expect(onConnected).not.toHaveBeenCalled();
});

test("without a client id only the token form and the hint show", () => {
  open({ clientIdSet: false });
  expect(api.githubDeviceStart).not.toHaveBeenCalled();
  expect(screen.getByText("Set GITHUB_CLIENT_ID to enable Sign in with GitHub")).toBeInTheDocument();
  expect(screen.getByLabelText("GitHub token")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Use a token instead" })).not.toBeInTheDocument();
});

test("focus moves into the dialog and Tab wraps inside it", async () => {
  open();
  const dialog = await screen.findByRole("dialog");
  await screen.findByText("ABCD-1234");
  expect(dialog).toContainElement(document.activeElement as HTMLElement);
  const focusable = Array.from(dialog.querySelectorAll<HTMLElement>("a[href], button, input"));
  focusable[focusable.length - 1].focus();
  await userEvent.tab();
  expect(focusable[0]).toHaveFocus();
  await userEvent.tab({ shift: true });
  expect(focusable[focusable.length - 1]).toHaveFocus();
});

test("with no client id the token field gets focus; Escape closes", async () => {
  const { onClose } = open({ clientIdSet: false });
  expect(screen.getByLabelText("GitHub token")).toHaveFocus();
  await userEvent.keyboard("{Escape}");
  expect(onClose).toHaveBeenCalled();
});

test("transient poll errors are retried, then Try again restarts the flow", async () => {
  vi.mocked(api.githubDevicePoll).mockRejectedValue(new TypeError("network"));
  open();
  await screen.findByText("ABCD-1234");
  await tick(5500);
  await tick(5000);
  await tick(5000);
  expect(api.githubDevicePoll).toHaveBeenCalledTimes(3);
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  await tick(5000);
  expect(api.githubDevicePoll).toHaveBeenCalledTimes(4);
  expect(screen.getByRole("alert")).toHaveTextContent("Couldn't reach the server");
  await tick(20000);
  expect(api.githubDevicePoll).toHaveBeenCalledTimes(4);
  await userEvent.click(screen.getByRole("button", { name: "Try again" }));
  await vi.waitFor(() => expect(api.githubDeviceStart).toHaveBeenCalledTimes(2));
});

test("a successful poll resets the failure count", async () => {
  vi.mocked(api.githubDevicePoll)
    .mockRejectedValueOnce(new TypeError("x")).mockRejectedValueOnce(new TypeError("x"))
    .mockResolvedValueOnce({ status: "pending", interval: 5 })
    .mockRejectedValue(new TypeError("x"));
  open();
  await screen.findByText("ABCD-1234");
  for (let i = 0; i < 6; i++) await tick(5000);
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});
