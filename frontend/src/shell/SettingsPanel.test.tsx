// @vitest-environment jsdom

import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { type SandboxSettings, worldApi } from "../api/client";
import { useWorldStore } from "../state/worldStore";
import { SettingsPanel } from "./SettingsPanel";
import * as hostedAuth from '../auth/hostedSession';
import { useAppearance } from '../state/appearance';

const savedCatalog = () => ({ revision: 1, default_model: null, connections: [{
  id: "work", name: "Work account", adapter: "openai" as const, base_url: "https://example.test/v1",
  enabled: true, auth_mode: "api_key" as const, api_key_configured: true,
  models: [{ id: "assistant", name: "Assistant", model_id: "test-model", enabled: true }],
}] });

describe("Application settings", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    useWorldStore.setState({ settingsOpen: true });
    vi.spyOn(worldApi, "getModelConnections").mockResolvedValue(savedCatalog());
    vi.spyOn(worldApi, "getSandboxSettings").mockResolvedValue({ workspace_root: "D:\\Workspaces", runtime: "auto" });
    vi.spyOn(worldApi, "getSandboxRuntimes").mockResolvedValue({ default_runtime: "windows", runtimes: [
      { id: "windows", label: "Windows", platform: "windows", available: true, reason: null, shell: [], supports_workspace: true },
    ] });
  });
  afterEach(cleanup);

  it('applies appearance immediately without submitting unrelated model settings', async () => {
    useAppearance.setState({ textSize: 100, wheelShortcut: true });
    const save = vi.spyOn(worldApi, 'saveModelConnections');
    render(<SettingsPanel />);
    await screen.findByLabelText('Model 1 context window');
    fireEvent.click(screen.getByRole('button', { name: 'Appearance' }));
    fireEvent.change(screen.getByRole('slider', { name: 'Text size' }), { target: { value: '150' } });
    expect(useAppearance.getState().textSize).toBe(150);
    fireEvent.click(screen.getByRole('button', { name: 'Reset text size' }));
    expect(useAppearance.getState().textSize).toBe(100);
    expect(screen.queryByRole('button', { name: 'Save settings' })).toBeNull();
    fireEvent.submit(screen.getByRole('dialog', { name: 'Settings' }));
    expect(save).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: /^Close$/ }));
    expect(useWorldStore.getState().settingsOpen).toBe(false);
  });

  it('keeps personal model settings while hiding host paths and runtime management for hosted users', async () => {
    vi.spyOn(hostedAuth, 'isHosted').mockReturnValue(true);
    render(<SettingsPanel />);
    await screen.findByLabelText('Model 1 context window');
    expect(screen.queryByRole('button', { name: 'Sandbox' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Storage' })).toBeNull();
    expect(worldApi.getSandboxSettings).not.toHaveBeenCalled();
    expect(worldApi.getSandboxRuntimes).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'Save settings' })).toBeTruthy();
  });

  it.each(["folder", "file"] as const)("uses the shared %s picker and saves global permissions", async (kind) => {
    vi.mocked(worldApi.getSandboxSettings).mockResolvedValue({ workspace_root: null, runtime: "auto", environment_variables: {} });
    vi.spyOn(worldApi, kind === "file" ? "pickFile" : "pickFolder").mockResolvedValue({ path: "D:\\Models" });
    vi.spyOn(worldApi, "inspectEnvironmentPath").mockResolvedValue({ path: "D:\\Models", kind });
    const save = vi.spyOn(worldApi, "saveSandboxSettings").mockImplementation(async body => ({ ...body, folder_bindings: body.folders }));
    render(<SettingsPanel />);
    fireEvent.click(screen.getByRole("button", { name: "Sandbox" }));
    await waitFor(() => expect((screen.getByRole("button", { name: "Add variable" }) as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(screen.getByRole("button", { name: "Add variable" }));
    fireEvent.change(screen.getByLabelText("Environment variable 1 name"), { target: { value: "MODELS" } });
    fireEvent.change(screen.getByLabelText("Environment variable 1 type"), { target: { value: "path" } });
    expect((screen.getByLabelText("Environment variable 1 access") as HTMLSelectElement).value).toBe("read_only");
    fireEvent.click(screen.getByLabelText("Browse for Environment variable 1 path"));
    fireEvent.click(screen.getByRole("button", { name: kind === "file" ? "Choose file" : "Choose folder" }));
    await screen.findByDisplayValue("D:\\Models");
    fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
    await waitFor(() => expect(save).toHaveBeenCalledTimes(1));
    const request = save.mock.calls[0][0];
    const reference = (request.environment_variables!.MODELS as Record<string, string>)["path_ref"];
    expect(request.folders).toEqual({ [reference]: { path: "D:\\Models", access: "read_only" } });
    await screen.findByText("Settings saved");
    expect((screen.getByLabelText("Environment variable 1 path") as HTMLInputElement).value).toBe("D:\\Models");
  });

  it("edits global environment values and removes inherited defaults", async () => {
    vi.spyOn(worldApi, "getSandboxSettings").mockResolvedValue({ workspace_root: null, runtime: "auto", environment_variables: { OLD: "remove", REGION: "before" } });
    const save = vi.spyOn(worldApi, "saveSandboxSettings").mockResolvedValue({ workspace_root: null, runtime: "auto", environment_variables: { REGION: " after=change " } });
    render(<SettingsPanel />);
    fireEvent.click(screen.getByRole("button", { name: "Sandbox" }));
    await screen.findByDisplayValue("before");
    fireEvent.click(screen.getByLabelText("Remove environment variable 1"));
    fireEvent.change(screen.getByLabelText("Environment variable 1 value"), { target: { value: " after=change " } });
    fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
    await waitFor(() => expect(save).toHaveBeenCalledWith({ workspace_root: null, runtime: "auto", environment_variables: { REGION: " after=change " } }));
    await screen.findByText("Settings saved");
    expect(useWorldStore.getState().settingsOpen).toBe(true);
    expect((screen.getByLabelText("Environment variable 1 value") as HTMLInputElement).value).toBe(" after=change ");
    fireEvent.change(screen.getByLabelText("Environment variable 1 value"), { target: { value: "another edit" } });
    expect(screen.queryByText("Settings saved")).toBeNull();
  });

  it("shows numeric model defaults and saves edited limits", async () => {
    const save = vi.spyOn(worldApi, "saveModelConnections").mockResolvedValue(savedCatalog());
    render(<SettingsPanel />);
    const windowInput = await screen.findByLabelText("Model 1 context window") as HTMLInputElement;
    const outputInput = screen.getByLabelText("Model 1 maximum output") as HTMLInputElement;
    expect(windowInput.value).toBe("128000");
    expect(outputInput.value).toBe("8192");
    fireEvent.click(screen.getByText("Context & output limits"));
    fireEvent.change(windowInput, { target: { value: "1000000" } });
    fireEvent.change(outputInput, { target: { value: "16384" } });
    fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
    await waitFor(() => expect(save).toHaveBeenCalled());
    expect(save.mock.calls[0][0].connections[0].models[0]).toMatchObject({ context_window: 1000000, max_output_tokens: 16384 });
  });

  it("saves provider default independently and keeps the manual values", async () => {
    const save = vi.spyOn(worldApi, "saveModelConnections").mockImplementation(async draft => {
      vi.mocked(worldApi.getModelConnections).mockResolvedValue(draft);
      return draft;
    });
    render(<SettingsPanel />);
    const windowInput = await screen.findByLabelText("Model 1 context window") as HTMLInputElement;
    const outputInput = screen.getByLabelText("Model 1 maximum output") as HTMLInputElement;
    fireEvent.click(screen.getByText("Context & output limits"));
    fireEvent.change(windowInput, { target: { value: "256000" } });
    fireEvent.change(outputInput, { target: { value: "81920" } });
    fireEvent.click(screen.getByLabelText("Model 1 use provider context window"));
    expect(windowInput.disabled).toBe(true);
    expect(windowInput.value).toBe("256000");
    expect(outputInput.disabled).toBe(false);
    fireEvent.click(screen.getByLabelText("Model 1 use provider maximum output"));
    expect(outputInput.disabled).toBe(true);
    expect(outputInput.value).toBe("81920");
    fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
    await waitFor(() => expect(save).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(useWorldStore.getState().settingsOpen).toBe(false));
    expect(save.mock.calls[0][0].connections[0].models[0]).toMatchObject({
      context_window: 256000, max_output_tokens: 81920,
      use_provider_context_window: true, use_provider_max_output: true,
    });
    useWorldStore.setState({ settingsOpen: true });
    await screen.findByLabelText("Model 1 context window");
    await waitFor(() => expect(screen.getByLabelText("Model 1 use provider context window")).toHaveProperty("checked", true));
    expect(screen.getByLabelText("Model 1 context window")).toMatchObject({ disabled: true, value: "256000" });
    expect(screen.getByLabelText("Model 1 maximum output")).toMatchObject({ disabled: true, value: "81920" });
    fireEvent.click(screen.getByLabelText("Model 1 use provider context window"));
    fireEvent.click(screen.getByLabelText("Model 1 use provider maximum output"));
    expect(screen.getByLabelText("Model 1 context window")).toMatchObject({ disabled: false, value: "256000" });
    expect(screen.getByLabelText("Model 1 maximum output")).toMatchObject({ disabled: false, value: "81920" });
  });

  it("allows clearing numeric drafts and reveals invalid limits", async () => {
    render(<SettingsPanel />);
    const windowInput = await screen.findByLabelText("Model 1 context window") as HTMLInputElement;
    const outputInput = screen.getByLabelText("Model 1 maximum output") as HTMLInputElement;
    fireEvent.change(windowInput, { target: { value: "" } });
    expect(windowInput.value).toBe("");
    expect(windowInput.checkValidity()).toBe(false);
    expect(windowInput.closest("details")!.open).toBe(true);
    fireEvent.change(windowInput, { target: { value: "4096" } });
    expect(outputInput.checkValidity()).toBe(false);
    fireEvent.change(outputInput, { target: { value: "1024" } });
    expect(windowInput.checkValidity()).toBe(true);
    expect(outputInput.checkValidity()).toBe(true);
  });

  it("schedules storage without moving the current location and can cancel", async () => {
    const initial = { current_path: "D:/Data", pending_path: null, previous_path: null, last_error: null, revision: 0, editable: true, managed_by: "settings" };
    vi.spyOn(worldApi, "getStorageSettings").mockResolvedValue(initial);
    const save = vi.spyOn(worldApi, "saveStorageSettings")
      .mockResolvedValueOnce({ ...initial, pending_path: "E:/NewData", revision: 1 })
      .mockResolvedValueOnce({ ...initial, revision: 2 });
    render(<SettingsPanel />);
    fireEvent.click(screen.getByRole("button", { name: "Storage" }));
    const folder = await screen.findByLabelText("New data location");
    fireEvent.change(folder, { target: { value: "E:/NewData" } });
    fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
    await screen.findByText("Scheduled for next start: E:/NewData");
    expect(save).toHaveBeenCalledWith("E:/NewData", 0);
    expect((screen.getByLabelText("Current data location") as HTMLInputElement).value).toBe("D:/Data");
    fireEvent.click(screen.getByRole("button", { name: "Cancel scheduled move" }));
    await waitFor(() => expect(screen.queryByText("Scheduled for next start: E:/NewData")).toBeNull());
    expect(save).toHaveBeenLastCalledWith(null, 1);
  });

  it("respects a storage location supplied at startup", async () => {
    vi.spyOn(worldApi, "getStorageSettings").mockResolvedValue({ current_path: "D:/Data", pending_path: null, previous_path: null, last_error: null, revision: 0, editable: false, managed_by: "startup configuration" });
    render(<SettingsPanel />);
    fireEvent.click(screen.getByRole("button", { name: "Storage" }));
    await screen.findByText(/This location is controlled by startup configuration/);
    expect(screen.queryByLabelText("New data location")).toBeNull();
    expect((screen.getByRole("button", { name: "Save settings" }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("browses into the draft without saving until Save settings is clicked", async () => {
    vi.spyOn(worldApi, "pickFolder").mockResolvedValue({ path: "E:\\Selected" });
    const save = vi.spyOn(worldApi, "saveSandboxSettings");
    render(<SettingsPanel />);
    fireEvent.click(screen.getByRole("button", { name: "Sandbox" }));
    const browse = screen.getByRole("button", { name: "Browse for Default Workspace location" });
    await waitFor(() => expect((browse as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(browse);
    await waitFor(() => expect((screen.getByLabelText("Default Workspace location") as HTMLInputElement).value).toBe("E:\\Selected"));
    expect(save).not.toHaveBeenCalled();
  });

  it("loads and saves Sandbox defaults independently of model settings", async () => {
    const save = vi.spyOn(worldApi, "saveSandboxSettings").mockResolvedValue({ workspace_root: "E:\\Projects", runtime: "windows" });
    const saveModel = vi.spyOn(worldApi, "saveModelConnections");
    render(<SettingsPanel />);
    fireEvent.click(screen.getByRole("button", { name: "Sandbox" }));
    const folder = screen.getByLabelText("Default Workspace location") as HTMLInputElement;
    await waitFor(() => expect(folder.value).toBe("D:\\Workspaces"));
    fireEvent.change(folder, { target: { value: "E:\\Projects" } });
    fireEvent.change(screen.getByLabelText("Default runtime"), { target: { value: "windows" } });
    fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
    await screen.findByText("Settings saved");
    expect(useWorldStore.getState().settingsOpen).toBe(true);
    expect(save).toHaveBeenCalledWith({ workspace_root: "E:\\Projects", runtime: "windows", environment_variables: {} });
    expect(saveModel).not.toHaveBeenCalled();
  });

  it("keeps migrated backup paths visible with manual cleanup instructions and reloads them", async () => {
    const saved = { workspace_root: "E:\\Projects", runtime: "auto", backup_paths: ["D:\\Old\\sandbox-A", "D:\\Old\\codex-workspace"] };
    vi.spyOn(worldApi, "saveSandboxSettings").mockResolvedValue(saved);
    const rendered = render(<SettingsPanel />);
    fireEvent.click(screen.getByRole("button", { name: "Sandbox" }));
    const folder = screen.getByLabelText("Default Workspace location") as HTMLInputElement;
    await waitFor(() => expect(folder.value).toBe("D:\\Workspaces"));
    fireEvent.change(folder, { target: { value: saved.workspace_root } });
    fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
    const notice = await screen.findByText("Settings saved");
    expect(notice.closest("footer")).toBeTruthy();
    expect(screen.getByRole("region", { name: "Old workspace folders" }).contains(notice)).toBe(false);
    expect(useWorldStore.getState().settingsOpen).toBe(true);
    for (const path of saved.backup_paths) expect(screen.getByText(path)).toBeTruthy();
    expect(screen.getByText(/please delete unused backup folders manually/)).toBeTruthy();
    expect(screen.getByRole("button", { name: /^Close$/ })).toBeTruthy();
    rendered.unmount();
    vi.mocked(worldApi.getSandboxSettings).mockResolvedValue(saved);
    render(<SettingsPanel />);
    fireEvent.click(screen.getByRole("button", { name: "Sandbox" }));
    await screen.findByText(saved.backup_paths[0]);
    expect(screen.getByText(/please delete unused backup folders manually/)).toBeTruthy();
  });

  it("keeps the dialog and draft after a rejected path, and supports clearing the default", async () => {
    const save = vi.spyOn(worldApi, "saveSandboxSettings").mockRejectedValue(new Error("Folder is not accessible"));
    render(<SettingsPanel />);
    fireEvent.click(screen.getByRole("button", { name: "Sandbox" }));
    const folder = screen.getByLabelText("Default Workspace location") as HTMLInputElement;
    await waitFor(() => expect(folder.disabled).toBe(false));
    fireEvent.change(folder, { target: { value: "" } });
    fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
    expect((await screen.findByRole("alert")).textContent).toContain("Folder is not accessible");
    expect(useWorldStore.getState().settingsOpen).toBe(true);
    expect(save).toHaveBeenCalledWith({ workspace_root: null, runtime: "auto", environment_variables: {} });
    expect(folder.value).toBe("");
  });

  it("blocks saving until settings load and lets the user retry", async () => {
    vi.spyOn(worldApi, "getSandboxSettings").mockRejectedValueOnce(new Error("Backend unavailable"));
    render(<SettingsPanel />);
    fireEvent.click(screen.getByRole("button", { name: "Sandbox" }));
    await screen.findByRole("alert");
    expect((screen.getByRole("button", { name: "Save settings" }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect((screen.getByRole("button", { name: "Save settings" }) as HTMLButtonElement).disabled).toBe(false));
  });

  it("shows saved-key status without loading the secret into the browser", async () => {

    const saveModel = vi.spyOn(worldApi, "saveModelConnections").mockResolvedValue(savedCatalog());
    render(<SettingsPanel />);

    const key = await screen.findByLabelText("API key") as HTMLInputElement;
    await waitFor(() => expect(key.placeholder).toContain("Saved securely"));
    expect(key.value).toBe("");
    fireEvent.click(screen.getByRole("button", { name: "Save settings" }));

    await waitFor(() => expect(saveModel).toHaveBeenCalled());
    expect(saveModel.mock.calls[0][0].connections[0].api_key).toBeUndefined();
    expect(saveModel.mock.calls[0][0].connections[0].clear_api_key).toBeUndefined();
  });

  it("only removes a persisted key after an explicit user action", async () => {

    const saveModel = vi.spyOn(worldApi, "saveModelConnections").mockResolvedValue(savedCatalog());
    render(<SettingsPanel />);

    fireEvent.click(await screen.findByRole("button", { name: "Remove saved key" }));
    expect(screen.getByText(/The saved key will be removed when you save/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Save settings" }));

    await waitFor(() => expect(saveModel).toHaveBeenCalled());
    expect(saveModel.mock.calls[0][0].connections[0].clear_api_key).toBe(true);
  });

  it("uses preset authentication defaults and keeps deployment authentication in advanced options", async () => {
    render(<SettingsPanel />);
    await screen.findByLabelText("Connection name");
    expect(screen.queryByText("Authentication source")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Advanced connection options" }));
    expect((screen.getByLabelText("Authentication source") as HTMLSelectElement).value).toBe("api_key");
    fireEvent.change(screen.getByLabelText("New connection type"), { target: { value: "local" } });
    fireEvent.click(screen.getByRole("button", { name: "Add connection" }));
    expect((screen.getByLabelText("API key") as HTMLInputElement).disabled).toBe(false);
    expect(screen.getByText(/Optional for this connection/)).toBeTruthy();
    fireEvent.click(screen.getAllByRole("button", { name: "Advanced connection options" }).at(-1)!);
    fireEvent.change(screen.getAllByLabelText("Authentication source").at(-1)!, { target: { value: "environment" } });
    expect((screen.getByLabelText("API key") as HTMLInputElement).disabled).toBe(false);
    expect((screen.getByLabelText("Backend environment variable") as HTMLInputElement).placeholder).toBe("OPENAI_API_KEY");
    expect(screen.getByText("Set this variable on the server before starting OAW.")).toBeTruthy();
  });

  it.each(["none", "environment"] as const)("accepts a key directly from %s without opening advanced options", async (auth_mode) => {
    const initial = savedCatalog();
    vi.mocked(worldApi.getModelConnections).mockResolvedValue({ ...initial, connections: [{ ...initial.connections[0],
      id: "legacy", adapter: "legacy", auth_mode, api_key_configured: false,
    }] });
    const save = vi.spyOn(worldApi, "saveModelConnections").mockResolvedValue(initial);
    render(<SettingsPanel />);
    const key = await screen.findByLabelText("API key") as HTMLInputElement;
    expect(key.disabled).toBe(false);
    expect(screen.queryByLabelText("Authentication source")).toBeNull();
    fireEvent.change(key, { target: { value: "direct-key" } });
    fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
    await waitFor(() => expect(save).toHaveBeenCalled());
    expect(save.mock.calls[0][0].connections[0]).toMatchObject({ auth_mode: "api_key", api_key: "direct-key", clear_api_key: false });
  });

  it("changing credential sources does not delete the saved key", async () => {
    const save = vi.spyOn(worldApi, "saveModelConnections").mockResolvedValue(savedCatalog());
    render(<SettingsPanel />);
    await screen.findByLabelText("API key");
    fireEvent.click(screen.getByRole("button", { name: "Advanced connection options" }));
    fireEvent.change(screen.getByLabelText("Authentication source"), { target: { value: "environment" } });
    fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
    await waitFor(() => expect(save).toHaveBeenCalled());
    expect(save.mock.calls[0][0].connections[0].auth_mode).toBe("environment");
    expect(save.mock.calls[0][0].connections[0].clear_api_key).toBeUndefined();
  });

  it("entering a replacement cancels pending key removal", async () => {
    const save = vi.spyOn(worldApi, "saveModelConnections").mockResolvedValue(savedCatalog());
    render(<SettingsPanel />);
    fireEvent.click(await screen.findByRole("button", { name: "Remove saved key" }));
    const key = screen.getByLabelText("API key") as HTMLInputElement;
    expect(key.disabled).toBe(false);
    fireEvent.change(key, { target: { value: "replacement-key" } });
    fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
    await waitFor(() => expect(save).toHaveBeenCalled());
    expect(save.mock.calls[0][0].connections[0]).toMatchObject({ api_key: "replacement-key", clear_api_key: false });
  });
  it("keeps separate connection drafts and preserves them across tabs", async () => {
    const save = vi.spyOn(worldApi, "saveModelConnections").mockImplementation(async v => v);
    render(<SettingsPanel />);
    await screen.findByLabelText("Connection name");
    fireEvent.click(screen.getByRole("button", { name: "Add connection" }));
    fireEvent.change(screen.getByLabelText("Connection name"), { target: { value: "Personal" } });
    fireEvent.change(screen.getByLabelText("API key"), { target: { value: "personal-secret" } });
    fireEvent.click(screen.getByRole("button", { name: "Add model" }));
    fireEvent.change(screen.getByLabelText("Model 1 display name"), { target: { value: "Personal assistant" } });
    fireEvent.change(screen.getByLabelText("Model 1 ID"), { target: { value: "test-model" } });
    fireEvent.click(screen.getByRole("button", { name: "Sandbox" }));
    fireEvent.click(screen.getByRole("button", { name: "Models" }));
    fireEvent.click(screen.getByRole("button", { name: /Personal 1 models/ }));
    expect((screen.getByLabelText("API key") as HTMLInputElement).value).toBe("personal-secret");
    fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
    await waitFor(() => expect(save).toHaveBeenCalled());
    expect(save.mock.calls[0][0].connections).toHaveLength(2);
    expect(save.mock.calls[0][0].connections[0].api_key).toBeUndefined();
    expect(save.mock.calls[0][0].connections[1].api_key).toBe("personal-secret");
  });

  it("preserves a failed save and supports explicitly discarding a stale draft", async () => {
    vi.spyOn(worldApi, "saveModelConnections").mockRejectedValue(new Error("Model settings changed in another window"));
    render(<SettingsPanel />);
    fireEvent.change(await screen.findByLabelText("Connection name"), { target: { value: "Unsaved name" } });
    fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
    expect((await screen.findByRole("alert")).textContent).toContain("another window");
    expect((screen.getByLabelText("Connection name") as HTMLInputElement).value).toBe("Unsaved name");
    fireEvent.click(screen.getByRole("button", { name: "Discard draft and reload" }));
    await waitFor(() => expect((screen.getByLabelText("Connection name") as HTMLInputElement).value).toBe("Work account"));
  });

});


it("shows unreadable bindings and requires a replacement secret before saving", async () => {
  useWorldStore.setState({ settingsOpen: true });
  vi.spyOn(worldApi, "getModelConnections").mockResolvedValue(savedCatalog());
  vi.spyOn(worldApi, "getSandboxRuntimes").mockResolvedValue({ default_runtime: "auto", runtimes: [] });
  const current = { workspace_root: null, runtime: "auto", environment_variables: { ACCESS_KEY: { secret_ref: "old" } },
    secret_bindings: { old: false }, binding_errors: { ACCESS_KEY: "Re-enter the secret and save." } };
  vi.spyOn(worldApi, "getSandboxSettings").mockResolvedValue(current);
  const save = vi.spyOn(worldApi, "saveSandboxSettings").mockResolvedValue({ ...current, secret_bindings: { old: true }, binding_errors: {} });
  render(<SettingsPanel />);
  fireEvent.click(screen.getByRole("button", { name: "Sandbox" }));
  expect((await screen.findByRole("alert")).textContent).toContain("ACCESS_KEY");
  fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
  expect(save).not.toHaveBeenCalled();
  fireEvent.change(screen.getByLabelText("Environment variable 1 value"), { target: { value: "replacement-secret" } });
  fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
  await waitFor(() => expect(save).toHaveBeenCalledTimes(1));
  expect(save.mock.calls[0][0].secrets).toEqual({ old: "replacement-secret" });
  await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
  cleanup();
});


it("saves global secrets with the shared type selector and retains configured bindings", async () => {
  useWorldStore.setState({ settingsOpen: true });
  vi.spyOn(worldApi, "getModelConnections").mockResolvedValue(savedCatalog());
  vi.spyOn(worldApi, "getSandboxRuntimes").mockResolvedValue({ default_runtime: "auto", runtimes: [] });
  const current = { workspace_root: null, runtime: "auto", environment_variables: { TOKEN: { secret_ref: "existing" }, REGION: "plain" }, secret_bindings: { existing: true } };
  vi.spyOn(worldApi, "getSandboxSettings").mockResolvedValue(current);
  const save = vi.spyOn(worldApi, "saveSandboxSettings").mockResolvedValue(current);
  render(<SettingsPanel />);
  fireEvent.click(screen.getByRole("button", { name: "Sandbox" }));
  await screen.findByDisplayValue("plain");
  expect((screen.getByLabelText("Environment variable 1 value") as HTMLInputElement).type).toBe("password");
  expect((screen.getByLabelText("Environment variable 1 value") as HTMLInputElement).value).toBe("");
  fireEvent.change(screen.getByLabelText("Environment variable 2 type"), { target: { value: "secret" } });
  fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
  await screen.findByRole("alert");
  expect(save).not.toHaveBeenCalled();
  fireEvent.change(screen.getByLabelText("Environment variable 2 value"), { target: { value: "new-private-value" } });
  fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
  await waitFor(() => expect(save).toHaveBeenCalledTimes(1));
  const request = save.mock.calls[0][0];
  const ref = (request.environment_variables!.REGION as { secret_ref: string }).secret_ref;
  expect(request.secrets).toEqual({ [ref]: "new-private-value" });
  expect(request.environment_variables!.TOKEN).toEqual({ secret_ref: "existing" });
  cleanup();
});


describe("Sandbox settings HTTP persistence", () => {
  afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

  it("sends values and secrets through the real API client and restores rows after reopening", async () => {
    vi.restoreAllMocks();
    useWorldStore.setState({ settingsOpen: true });
    vi.spyOn(worldApi, "getModelConnections").mockResolvedValue(savedCatalog());
    vi.spyOn(worldApi, "getSandboxRuntimes").mockResolvedValue({ default_runtime: "auto", runtimes: [] });
    let persisted: SandboxSettings = { workspace_root: null, runtime: "auto", environment_variables: {}, secret_bindings: {} };
    const requests: Record<string, unknown>[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      expect(url).toBe("/api/settings/sandbox");
      if (init?.method === "PUT") {
        const body = JSON.parse(String(init.body));
        requests.push(body);
        persisted = { workspace_root: body.workspace_root, runtime: body.runtime,
          environment_variables: body.environment_variables ?? {},
          secret_bindings: { ...persisted.secret_bindings, ...Object.fromEntries(Object.keys(body.secrets ?? {}).map(ref => [ref, true])) } };
      }
      return new Response(JSON.stringify(persisted), { headers: { "content-type": "application/json" } });
    }));
    let view = render(<SettingsPanel />);
    fireEvent.click(screen.getByRole("button", { name: /^Sandbox$/ }));
    await waitFor(() => expect((screen.getByRole("button", { name: "Add variable" }) as HTMLButtonElement).closest("fieldset")?.disabled).toBe(false));
    fireEvent.click(screen.getByRole("button", { name: "Add variable" }));
    fireEvent.change(screen.getByLabelText("Environment variable 1 name"), { target: { value: "REGION" } });
    fireEvent.change(screen.getByLabelText("Environment variable 1 value"), { target: { value: "west" } });
    fireEvent.click(screen.getByRole("button", { name: "Add variable" }));
    fireEvent.change(screen.getByLabelText("Environment variable 2 name"), { target: { value: "TOKEN" } });
    fireEvent.change(screen.getByLabelText("Environment variable 2 type"), { target: { value: "secret" } });
    fireEvent.change(screen.getByLabelText("Environment variable 2 value"), { target: { value: "private-test-value" } });
    fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
    await screen.findByText("Settings saved");
    const reference = (persisted.environment_variables!.TOKEN as { secret_ref: string }).secret_ref;
    expect(requests[0]).toMatchObject({ environment_variables: { REGION: "west", TOKEN: { secret_ref: reference } }, secrets: { [reference]: "private-test-value" } });
    fireEvent.click(screen.getByRole("button", { name: /^Close$/ }));
    view.unmount();
    useWorldStore.setState({ settingsOpen: true });
    view = render(<SettingsPanel />);
    fireEvent.click(screen.getByRole("button", { name: /^Sandbox$/ }));
    await screen.findByDisplayValue("west");
    expect(screen.getByDisplayValue("TOKEN")).toBeTruthy();
    expect((screen.getByLabelText("Environment variable 2 type") as HTMLSelectElement).value).toBe("secret");
    expect((screen.getByLabelText("Environment variable 2 value") as HTMLInputElement).value).toBe("");
    expect(screen.getByText("Configured", { exact: true })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
    await screen.findByText("Settings saved");
    expect(requests[1]).not.toHaveProperty("secrets");
    expect(requests[1].environment_variables).toEqual(requests[0].environment_variables);
  });
});
