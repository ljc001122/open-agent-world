// @vitest-environment jsdom

import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { worldApi } from "../api/client";
import { useWorldStore } from "../state/worldStore";
import { useConversationView } from "../state/conversationView";
import { useNodeSurfaceStore } from '../state/nodeSurfaces';
import type {
  ConversationMessage,
  ConversationSession,
  ConversationSummary,
  WorldCard,
} from "../types/world";
import { ConversationWorkspace } from "./ConversationWorkspace";
import { WorkspaceSectionProvider, type WorkspaceSectionRegistration } from "../workspace/WorkspaceSection";

const card: WorldCard = {
  id: "conversation-1",
  type: "conversation",
  name: "Durable room",
  position: { x: 0, y: 0 },
  size: { width: 320, height: 210 },
  expanded: false,
  status: "available",
  config: {},
};

const session: ConversationSession = {
  id: "session-1",
  conversation_id: card.id,
  title: "General",
  participant_ids: [],
  created_at: "2026-09-04T00:00:00Z",
  updated_at: "2026-09-04T00:00:00Z",
  revision: 1,
};

const historicalMessage: ConversationMessage = {
  id: "message-1",
  conversation_id: card.id,
  session_id: session.id,
  sender_kind: "user",
  sender_name: "You",
  content: "Persisted while the socket was offline",
  mention_agent_ids: [],
  created_at: "2026-09-04T00:00:01Z",
};

describe("ConversationWorkspace snapshots", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    vi.spyOn(worldApi, 'fileTransferPolicy').mockResolvedValue({ max_file_bytes: 512 * 1024 * 1024, chunk_bytes: 256 * 1024 });
    Object.defineProperty(HTMLElement.prototype, "scrollIntoView", {
      configurable: true,
      value: vi.fn(),
    });
    useWorldStore.setState({ events: [], socketState: "closed", toasts: [] });
    useConversationView.setState({ sessions: {}, groupSessions: {}, activeConversationId: undefined });
    useNodeSurfaceStore.setState({ drafts: {} });
    vi.spyOn(worldApi, "getConversation").mockResolvedValue({
      conversation_id: card.id,
      sessions: [session],
      agents: [],
    });
    vi.spyOn(worldApi, "getConversationTimeline").mockResolvedValue({ items: [historicalMessage], has_before: false, has_after: false });
  });

  afterEach(() => cleanup());

  it('keeps explicit continuation identity out of editable recovery prose and clears it after send', async () => {
    const agent = { id: 'atlas', name: 'Atlas', status: 'idle', model: 'fixture', connected: true };
    vi.mocked(worldApi.getConversation).mockResolvedValue({ conversation_id: card.id,
      sessions: [{ ...session, participant_ids: [agent.id] }], agents: [agent] });
    vi.mocked(worldApi.getConversationTimeline).mockResolvedValue({ items: [{ ...historicalMessage,
      id: 'failed-message', sender_kind: 'system', content: 'Interrupted', run_id: 'failed-run' }],
      has_before: false, has_after: false, run_summaries: { 'failed-run': {
        run_id: 'failed-run', agent_id: agent.id, status: 'failed', tool_count: 1, tool_trace: [], recovery_kind: 'model_stream_interrupted',
        recovery_classification: 'read_only', confirmed_tool_count: 1,
        recovery_receipts: [{ capability_kind: 'skills.read', target_id: 'skill', state: 'finished', read_only: true }],
      } } });
    const post = vi.spyOn(worldApi, 'postConversationMessage').mockResolvedValue({
      message: { ...historicalMessage, id: 'continued' }, accepted_agent_ids: [agent.id],
    });
    render(<ConversationWorkspace card={card} />);
    fireEvent.click(await screen.findByRole('button', { name: 'Review safe continuation' }));
    const composer = screen.getByLabelText('Conversation message') as HTMLTextAreaElement;
    expect(composer.value).toContain('"target_id": "skill"');
    expect(composer.value).toContain('"capability_kind": "skills.read"');
    expect(composer.value).not.toContain('failed-run');
    expect(screen.getByText('Continuing the original task')).toBeTruthy();
    fireEvent.change(composer, { target: { value: 'Continue, keeping the requested dimensions.' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }));
    await waitFor(() => expect(post).toHaveBeenCalledWith(card.id, session.id, expect.objectContaining({
      continuation_run_id: 'failed-run', mention_agent_ids: ['atlas'], content: 'Continue, keeping the requested dimensions.',
    })));
    expect(screen.queryByText('Continuing the original task')).toBeNull();
    fireEvent.change(composer, { target: { value: 'A new independent task' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }));
    await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
    expect(post.mock.calls[1][2].continuation_run_id).toBeUndefined();
  });

  it('renders system notices as a distinct label above the body without an agent avatar', async () => {
    vi.mocked(worldApi.getConversationTimeline).mockResolvedValue({ items: [{ ...historicalMessage,
      sender_kind: 'system', sender_name: 'System', kind: 'run_outcome', content: 'Monitoring md-run\nExternal ID: remote-123' }],
      has_before: false, has_after: false });
    const view = render(<ConversationWorkspace card={card} />);
    const text = await screen.findByText(/Monitoring md-run/);
    expect(text.closest('.conversation-system-notice')).toBeTruthy();
    expect(view.container.querySelector('.conversation-system-label')?.textContent).toBe('System');
    expect(view.container.querySelector('.workspace-message.is-system > span')).toBeNull();
  });

  it('restarts in a fresh session with an editable draft instead of resending into the old context', async () => {
    const branch = { ...session, id: 'branch', restart_before_message_id: historicalMessage.id };
    const create = vi.spyOn(worldApi, 'createConversationSession').mockResolvedValue(branch);
    const post = vi.spyOn(worldApi, 'postConversationMessage').mockResolvedValue({
      message: { ...historicalMessage, id: 'edited', session_id: branch.id, content: 'edited prompt' }, accepted_agent_ids: [],
    });
    vi.mocked(worldApi.getConversationTimeline).mockImplementation(async (_room, id) => ({
      items: id === session.id ? [historicalMessage] : [], has_before: false, has_after: false,
    }));
    render(<ConversationWorkspace card={card} />);
    fireEvent.click(await screen.findByRole('button', { name: 'Branch in new chat' }));
    await waitFor(() => expect(useConversationView.getState().sessions[card.id]).toBe(branch.id));
    expect(create).toHaveBeenCalledWith(card.id, expect.objectContaining({ restart_before_message_id: historicalMessage.id }), expect.any(String));
    expect(post).not.toHaveBeenCalled();
    const composer = screen.getByLabelText('Conversation message');
    expect((composer as HTMLTextAreaElement).value).toBe(historicalMessage.content);
    fireEvent.change(composer, { target: { value: 'edited prompt' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }));
    await waitFor(() => expect(post).toHaveBeenCalledWith(card.id, branch.id, expect.objectContaining({ content: 'edited prompt' })));
  });

  it.each(['session', 'group'])('does not let a stale canvas copy clear the participant selection after workspace %s creation', async (kind) => {
    const summary = { conversation_id: card.id,
      sessions: [{ ...session, participant_ids: ['atlas'] }],
      agents: [{ id: 'atlas', name: 'Atlas', status: 'idle', model: 'mock', connected: true }],
    };
    vi.mocked(worldApi.getConversation).mockResolvedValue(summary);
    vi.mocked(worldApi.getConversationTimeline).mockResolvedValue({ items: [], has_before: false, has_after: false });
    vi.spyOn(worldApi, 'createConversationSession').mockResolvedValue({ ...session, id: 'new-session', participant_ids: ['atlas'] });
    render(<><ConversationWorkspace card={card} /><ConversationWorkspace card={card} /></>);
    await waitFor(() => expect(screen.getAllByRole('button', { name: 'New session' }).every(button => !(button as HTMLButtonElement).disabled)).toBe(true));
    if (kind === 'session') {
      fireEvent.click(screen.getAllByRole('button', { name: 'New session' })[1]);
    } else {
      fireEvent.click(screen.getAllByRole('button', { name: 'Switch group: General' })[1]);
      fireEvent.click(screen.getByRole('button', { name: 'New group' }));
      fireEvent.click(screen.getByRole('button', { name: 'Create group' }));
    }
    await waitFor(() => expect(useConversationView.getState().sessions[card.id]).toBe('new-session'));
    // The background canvas still has its old REST snapshot until the socket
    // invalidation arrives. Both copies must remain usable during that gap.
    expect(screen.getAllByLabelText('Conversation message')).toHaveLength(2);
    const composer = screen.getAllByLabelText('Conversation message')[1] as HTMLTextAreaElement;
    fireEvent.change(composer, { target: { value: 'A draft in the new session' } });
    expect(composer.value).toBe('A draft in the new session');
  });

  it('keeps the live composer mounted while visiting compact session and participant views', async () => {
    render(<ConversationWorkspace card={card} />);
    await screen.findByText(historicalMessage.content);
    const composer = screen.getByLabelText('Conversation message') as HTMLTextAreaElement;
    fireEvent.change(composer, { target: { value: 'Keep this thought while checking participants' } });
    const navigation = within(screen.getByRole('navigation', { name: 'Conversation views' }));
    fireEvent.click(navigation.getByRole('button', { name: 'Participants' }));
    fireEvent.click(navigation.getByRole('button', { name: 'Sessions' }));
    fireEvent.click(screen.getByRole('button', { name: /^General/ }));
    expect(navigation.getByRole('button', { name: 'Conversation' }).getAttribute('aria-pressed')).toBe('true');
    expect(screen.getByLabelText('Conversation message')).toBe(composer);
    expect(composer.value).toBe('Keep this thought while checking participants');
  });

  it('restores each session composer after switching sessions and viewport unmount', async () => {
    const other = { ...session, id: 'session-b', title: 'Other' };
    vi.mocked(worldApi.getConversation).mockResolvedValue({ conversation_id: card.id, sessions: [session, other], agents: [] });
    const first = render(<ConversationWorkspace card={card} />);
    await screen.findByText(historicalMessage.content);
    fireEvent.change(screen.getByLabelText('Conversation message'), { target: { value: 'Draft A' } });
    act(() => useConversationView.getState().selectSession(card.id, other.id));
    expect((screen.getByLabelText('Conversation message') as HTMLTextAreaElement).value).toBe('');
    fireEvent.change(screen.getByLabelText('Conversation message'), { target: { value: 'Draft B' } });
    first.unmount();
    render(<ConversationWorkspace card={card} />);
    expect((screen.getByLabelText('Conversation message') as HTMLTextAreaElement).value).toBe('Draft B');
    act(() => useConversationView.getState().selectSession(card.id, session.id));
    expect((screen.getByLabelText('Conversation message') as HTMLTextAreaElement).value).toBe('Draft A');
  });

  it('keeps an in-flight outgoing message and the next draft when remounted', async () => {
    let fail!: (error: Error) => void;
    vi.spyOn(worldApi, 'postConversationMessage').mockImplementation(() => new Promise((_resolve, reject) => { fail = reject; }));
    const first = render(<ConversationWorkspace card={card} />);
    await screen.findByText(historicalMessage.content);
    fireEvent.change(screen.getByLabelText('Conversation message'), { target: { value: 'Sending across remount' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }));
    fireEvent.change(screen.getByLabelText('Conversation message'), { target: { value: 'Next unsent draft' } });
    first.unmount();
    render(<ConversationWorkspace card={card} />);
    await screen.findByText('Sending across remount');
    await act(async () => fail(new Error('Connection lost')));
    expect((screen.getByLabelText('Conversation message') as HTMLTextAreaElement).value).toBe('Next unsent draft');
    expect(screen.getByText('Sending across remount')).toBeTruthy();
    expect(screen.getByText('Connection lost')).toBeTruthy();
  });

  it('restores session selection after remount and switches the canvas scope between open conversations', async () => {
    const otherSession = { ...session, id: 'session-2', title: 'Second', group_id: 'group', group_title: 'Research' };
    vi.mocked(worldApi.getConversation).mockResolvedValue({
      conversation_id: card.id, sessions: [{ ...session, group_id: 'group', group_title: 'Research' }, otherSession], agents: [],
    });
    const first = render(<ConversationWorkspace card={card} />);
    fireEvent.click(await screen.findByRole('button', { name: /^Second/ }));
    expect(useConversationView.getState().sessions[card.id]).toBe(otherSession.id);
    first.unmount();
    const restored = render(<ConversationWorkspace card={card} />);
    await waitFor(() => expect(screen.getByRole('button', { name: /^Second/ }).getAttribute('aria-current')).toBe('true'));
    const otherCard = { ...card, id: 'other-room' };
    vi.mocked(worldApi.getConversation).mockResolvedValue({
      conversation_id: otherCard.id, sessions: [{ ...session, conversation_id: otherCard.id }], agents: [],
    });
    const other = render(<ConversationWorkspace card={otherCard} />);
    await waitFor(() => expect(useConversationView.getState().sessions[otherCard.id]).toBe(session.id));
    // A background chat mounting/loading must not take over the active canvas.
    expect(useConversationView.getState().activeConversationId).toBe(card.id);
    fireEvent.pointerDown(other.container.querySelector('.conversation-workspace-grid')!);
    expect(useConversationView.getState().activeConversationId).toBe(otherCard.id);
    fireEvent.pointerDown(restored.container.querySelector('.conversation-workspace-grid')!);
    expect(useConversationView.getState().activeConversationId).toBe(card.id);
    expect(useConversationView.getState().sessions[card.id]).toBe(otherSession.id);
    other.unmount();
  });

  it("creates a named group from the switcher with the only connected agent selected by default", async () => {
    vi.mocked(worldApi.getConversation).mockResolvedValue({
      conversation_id: card.id, sessions: [session],
      agents: [
        { id: "atlas", name: "Atlas", status: "idle", model: "mock", connected: true },
        { id: "offline", name: "Offline", status: "idle", model: "mock", connected: false },
      ],
    });
    const create = vi.spyOn(worldApi, "createConversationSession").mockResolvedValue({
      ...session, id: "new-session", group_id: "new-group", group_title: "Research", participant_ids: ["atlas"],
    });
    render(<ConversationWorkspace card={card} />);
    await screen.findByText(historicalMessage.content);
    fireEvent.click(screen.getByRole("button", { name: "Switch group: General" }));
    fireEvent.click(screen.getByRole("button", { name: "New group" }));
    const input = screen.getByRole("textbox", { name: "Group name" }) as HTMLInputElement;
    expect(input.value).toBe("New group");
    expect(document.activeElement).toBe(input);
    expect(input.selectionEnd).toBe(input.value.length);
    expect((screen.getByRole("checkbox", { name: "Atlas" }) as HTMLInputElement).checked).toBe(true);
    expect(screen.queryByRole("checkbox", { name: "Offline" })).toBeNull();
    expect(screen.queryByText("Create session")).toBeNull();
    fireEvent.change(input, { target: { value: "Research" } });
    fireEvent.submit(input.closest("form")!);
    await waitFor(() => expect(create).toHaveBeenCalledWith(card.id, expect.objectContaining({
      group_title: "Research", participant_ids: ["atlas"],
    })));
    await waitFor(() => expect(screen.queryByRole("textbox", { name: "Group name" })).toBeNull());
  });

  it("requires a group name and agent selection, retaining the draft on failure and allowing cancellation", async () => {
    vi.mocked(worldApi.getConversation).mockResolvedValue({
      conversation_id: card.id, sessions: [session],
      agents: ["Atlas", "Boreal"].map((name) => ({ id: name, name, status: "idle", model: "mock", connected: true })),
    });
    const create = vi.spyOn(worldApi, "createConversationSession").mockRejectedValue(new Error("Unavailable"));
    render(<ConversationWorkspace card={card} />);
    await screen.findByText(historicalMessage.content);
    fireEvent.click(screen.getByRole("button", { name: "Switch group: General" }));
    fireEvent.click(screen.getByRole("button", { name: "New group" }));
    const input = screen.getByRole("textbox", { name: "Group name" }) as HTMLInputElement;
    const confirm = screen.getByRole("button", { name: "Create group" }) as HTMLButtonElement;
    expect(confirm.disabled).toBe(true);
    fireEvent.click(screen.getByRole("checkbox", { name: "Boreal" }));
    fireEvent.change(input, { target: { value: " " } });
    expect(confirm.disabled).toBe(true);
    fireEvent.change(input, { target: { value: "My group" } });
    fireEvent.click(confirm);
    await waitFor(() => expect(confirm.disabled).toBe(false));
    expect(create).toHaveBeenCalledWith(card.id, expect.objectContaining({ group_title: "My group", participant_ids: ["Boreal"] }));
    expect(input.value).toBe("My group");
    fireEvent.keyDown(input, { key: "Escape" });
    expect(screen.queryByRole("textbox", { name: "Group name" })).toBeNull();
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "New group" }));
    fireEvent.click(screen.getByRole("button", { name: "New group" }));
    expect((screen.getByRole("textbox", { name: "Group name" }) as HTMLInputElement).value).toBe("New group");
    expect((screen.getByRole("checkbox", { name: "Boreal" }) as HTMLInputElement).checked).toBe(false);
  });

  it('restores the last session per group after remount and falls back when that session was deleted', async () => {
    const first = { ...session, group_id: 'research', group_title: 'Research' };
    const second = { ...first, id: 'second', title: 'Second topic' };
    const other = { ...session, id: 'other', group_id: 'notes', group_title: 'Notes', title: 'Notes topic' };
    vi.mocked(worldApi.getConversation).mockResolvedValue({ conversation_id: card.id, sessions: [first, second, other], agents: [] });
    const view = render(<ConversationWorkspace card={card} />);
    await screen.findByText(historicalMessage.content);
    fireEvent.click(screen.getByTitle('Second topic'));
    fireEvent.change(screen.getByLabelText('Conversation message'), { target: { value: 'Research draft' } });
    fireEvent.click(screen.getByRole('button', { name: 'Switch group: Research' }));
    fireEvent.click(within(screen.getByRole('dialog', { name: 'Groups' })).getByRole('button', { name: 'Notes' }));
    expect(useConversationView.getState().sessions[card.id]).toBe(other.id);
    expect(screen.queryByRole('dialog', { name: 'Groups' })).toBeNull();
    view.unmount();
    const restored = render(<ConversationWorkspace card={card} />);
    const trigger = await screen.findByRole('button', { name: 'Switch group: Notes' });
    fireEvent.click(trigger);
    fireEvent.click(within(screen.getByRole('dialog', { name: 'Groups' })).getByRole('button', { name: 'Research' }));
    expect(useConversationView.getState().sessions[card.id]).toBe(second.id);
    expect((screen.getByLabelText('Conversation message') as HTMLTextAreaElement).value).toBe('Research draft');
    fireEvent.click(screen.getByRole('button', { name: 'Switch group: Research' }));
    fireEvent.click(within(screen.getByRole('dialog', { name: 'Groups' })).getByRole('button', { name: 'Notes' }));
    restored.unmount();
    vi.mocked(worldApi.getConversation).mockResolvedValue({ conversation_id: card.id, sessions: [first, other], agents: [] });
    render(<ConversationWorkspace card={card} />);
    fireEvent.click(await screen.findByRole('button', { name: 'Switch group: Notes' }));
    fireEvent.click(within(screen.getByRole('dialog', { name: 'Groups' })).getByRole('button', { name: 'Research' }));
    expect(useConversationView.getState().sessions[card.id]).toBe(first.id);
  });

  it('opens groups by keyboard, dismisses with Escape or outside click, and retains an unfinished group draft', async () => {
    render(<ConversationWorkspace card={card} />);
    await screen.findByText(historicalMessage.content);
    const trigger = screen.getByRole('button', { name: 'Switch group: General' });
    fireEvent.keyDown(trigger, { key: 'ArrowDown' });
    const group = within(screen.getByRole('dialog', { name: 'Groups' })).getByRole('button', { name: 'General' });
    expect(document.activeElement).toBe(group);
    fireEvent.keyDown(group, { key: 'Escape' });
    expect(document.activeElement).toBe(trigger);
    expect(screen.queryByRole('dialog', { name: 'Groups' })).toBeNull();
    fireEvent.click(trigger);
    fireEvent.click(screen.getByRole('button', { name: 'New group' }));
    fireEvent.change(screen.getByRole('textbox', { name: 'Group name' }), { target: { value: 'Unfinished research' } });
    fireEvent.pointerDown(screen.getByLabelText('Conversation message'));
    expect(screen.queryByRole('dialog', { name: 'Groups' })).toBeNull();
    act(() => trigger.focus());
    fireEvent.click(trigger);
    expect((screen.getByRole('textbox', { name: 'Group name' }) as HTMLInputElement).value).toBe('Unfinished research');
  });

  it("scopes quiet participant rings to the selected session and refreshes on context events", async () => {
    const participants = ["atlas", "boreal", "plugin"];
    const first = { ...session, participant_ids: participants, group_id: "group" };
    const second = { ...first, id: "session-2", title: "Second topic" };
    const summary: ConversationSummary = {
      conversation_id: card.id, sessions: [first, second],
      agents: participants.map((id) => ({ id, name: id, model: "test", status: "idle", connected: true })),
      context_statuses: {
        [first.id]: {
          atlas: { pressure: .92, state: "high" as const, compaction_count: 1 },
          boreal: { pressure: .3, state: "normal" as const, compaction_count: 0 },
        },
        [second.id]: { atlas: { pressure: .1, state: "normal" as const, compaction_count: 0 } },
      },
    };
    vi.mocked(worldApi.getConversation).mockResolvedValue(summary);
    const view = render(<ConversationWorkspace card={card} />);
    await screen.findByTitle("Context 92% · compacted 1 times");
    expect(view.container.querySelectorAll(".context-pressure-ring")).toHaveLength(2);
    expect(view.container.querySelectorAll(".workspace-message .context-pressure-ring")).toHaveLength(0);
    fireEvent.click(screen.getByTitle("Second topic"));
    expect(screen.getByTitle("Context 10% · compacted 0 times")).toBeTruthy();
    expect(screen.queryByTitle("Context 92% · compacted 1 times")).toBeNull();
    fireEvent.click(screen.getByTitle("General"));
    expect(screen.getByTitle("Context 30% · compacted 0 times")).toBeTruthy();
    vi.mocked(worldApi.getConversation).mockResolvedValue({ ...summary, context_statuses: {
      ...summary.context_statuses, [first.id]: { ...summary.context_statuses![first.id],
        atlas: { pressure: .2, state: "normal", compaction_count: 2 } },
    } });
    const historyCalls = vi.mocked(worldApi.getConversationTimeline).mock.calls.length;
    act(() => useWorldStore.getState().ingestEvent({ id: "context-update", type: "context_status", timestamp: "now",
      conversation_id: card.id, session_id: first.id, agent_id: "atlas", payload: {} }));
    await screen.findByTitle("Context 20% · compacted 2 times");
    expect(screen.getByTitle("Context 30% · compacted 0 times")).toBeTruthy();
    expect(worldApi.getConversationTimeline).toHaveBeenCalledTimes(historyCalls);
    expect(useWorldStore.getState().toasts).toHaveLength(0);
  });

  it("keeps the active conversation and composer alive when detached and returned", async () => {
    const hosts = new Map<string, HTMLDivElement>();
    const register = ({ id, host }: WorkspaceSectionRegistration) => {
      hosts.set(id, host);
      return () => { hosts.delete(id); };
    };
    const noop = () => {};
    const workspace = (detachedSectionIds: Set<string>) => <WorkspaceSectionProvider cardId={card.id}
      editing={false} detachedSectionIds={detachedSectionIds} hiddenSectionIds={new Set()}
      register={register} onSelect={noop} onDragStart={noop} onHide={noop}>
      <ConversationWorkspace card={card} />
    </WorkspaceSectionProvider>;
    const view = render(workspace(new Set()));
    await screen.findByText(historicalMessage.content);
    const composer = screen.getByRole("textbox", { name: "Conversation message" }) as HTMLTextAreaElement;
    fireEvent.change(composer, { target: { value: "Unsent draft" } });
    const historyCalls = vi.mocked(worldApi.getConversationTimeline).mock.calls.length;
    const detached = document.createElement("div");
    view.container.append(detached);

    view.rerender(workspace(new Set(["conversation", "sessions"])));
    detached.append(hosts.get("conversation")!, hosts.get("sessions")!);
    expect(screen.getByRole("textbox", { name: "Conversation message" })).toBe(composer);
    expect(composer.value).toBe("Unsent draft");
    expect(within(detached).getByText(historicalMessage.content)).toBeTruthy();
    expect(within(detached).getByRole("button", { name: "New session" })).toBeTruthy();
    expect(worldApi.getConversationTimeline).toHaveBeenCalledTimes(historyCalls);
    fireEvent.change(composer, { target: { value: "Draft edited outside the card" } });

    view.rerender(workspace(new Set()));
    expect(screen.getByRole("textbox", { name: "Conversation message" })).toBe(composer);
    expect(composer.value).toBe("Draft edited outside the card");
    expect(detached.childElementCount).toBe(0);
  });

  it("shows a live Run, stops that run by id, and avoids REST refresh for streaming activity", async () => {
    vi.mocked(worldApi.getConversation).mockResolvedValue({
      conversation_id: card.id, sessions: [{ ...session, participant_ids: ["atlas"] }],
      agents: [{ id: "atlas", name: "Atlas", status: "idle", model: "mock", connected: true }],
    });
    vi.mocked(worldApi.getConversationTimeline).mockResolvedValue({
      items: [historicalMessage], has_before: false, has_after: false, active_agent_ids: [], active_runs: [],
    });
    const cancel = vi.spyOn(worldApi, "cancelRun").mockResolvedValue({});
    render(<ConversationWorkspace card={card} />);
    await screen.findByText(historicalMessage.content);
    const initialCalls = vi.mocked(worldApi.getConversationTimeline).mock.calls.length;
    vi.mocked(worldApi.getConversationTimeline).mockReturnValue(new Promise(() => {}));
    const started = { id: "start", type: "run_started", run_id: "run-1", agent_id: "atlas", conversation_id: card.id,
      session_id: session.id, timestamp: historicalMessage.created_at, payload: { run_id: "run-1" } };
    act(() => useWorldStore.setState({ events: [started] }));
    expect(screen.getByLabelText("Atlas is responding")).toBeTruthy();
    expect(worldApi.getConversationTimeline).toHaveBeenCalledTimes(initialCalls);

    act(() => useWorldStore.setState({ events: [
      { ...started, id: "stream", type: "agent_message", payload: { run_id: "run-1", text: "Inspecting services.py" } },
      started,
    ] }));
    expect(screen.getByText("Inspecting services.py")).toBeTruthy();
    expect(worldApi.getConversationTimeline).toHaveBeenCalledTimes(initialCalls);

    fireEvent.click(screen.getByRole("button", { name: "Stop" }));
    await waitFor(() => expect(cancel).toHaveBeenCalledWith("run-1"));
    expect(screen.getByRole("button", { name: /Stopping/ })).toBeTruthy();

    act(() => useWorldStore.setState({ events: [{ ...started, id: "stop", type: "run_succeeded" }, started] }));
    expect(screen.queryByLabelText("Atlas is responding")).toBeNull();
    await waitFor(() => expect(worldApi.getConversationTimeline).toHaveBeenCalledTimes(initialCalls + 1));
  });

  it("updates the @ picker when an Agent runs in another session", async () => {
    const atlas = { id: "atlas", name: "Atlas", status: "idle", model: "mock", connected: true };
    const river = { ...atlas, id: "river", name: "River", status: "waiting" };
    const summary = { conversation_id: card.id, sessions: [{ ...session, participant_ids: [atlas.id, river.id] }],
      agents: [atlas, river] };
    vi.mocked(worldApi.getConversation).mockResolvedValue(summary);
    render(<ConversationWorkspace card={card} />);
    await screen.findByText(historicalMessage.content);
    const input = screen.getByRole("textbox", { name: "Conversation message" });
    fireEvent.change(input, { target: { value: "@", selectionStart: 1 } });
    const picker = within(await screen.findByRole("listbox", { name: "Mention an Agent" }));
    expect(picker.getByRole("option", { name: /Atlas idle/ })).toBeTruthy();
    expect(picker.getByRole("option", { name: /River waiting/ })).toBeTruthy();

    vi.mocked(worldApi.getConversation).mockResolvedValue({ ...summary, agents: [{ ...atlas, status: "running" }, river] });
    act(() => useWorldStore.getState().ingestEvent({ id: "atlas-started", type: "agent_started",
      timestamp: historicalMessage.created_at, conversation_id: "other-conversation",
      session_id: "other-session", agent_id: atlas.id, payload: { status: "running" } }));
    await picker.findByRole("option", { name: /Atlas running/ });

    fireEvent.keyDown(input, { key: "ArrowDown" });
    fireEvent.keyDown(input, { key: "Enter" });
    expect((input as HTMLTextAreaElement).value).toBe("@River ");
  });

  it("sends unmatched @ text to the default participant after a cancelled run", async () => {
    vi.mocked(worldApi.getConversation).mockResolvedValue({
      conversation_id: card.id, sessions: [{ ...session, participant_ids: ["atlas"] }],
      agents: [{ id: "atlas", name: "Atlas", status: "idle", model: "mock", connected: true }],
    });
    const send = vi.spyOn(worldApi, "postConversationMessage").mockImplementation(async (_id, _session, request) => ({
      message: { ...historicalMessage, id: request.message_id!, content: request.content, mention_agent_ids: request.mention_agent_ids ?? [] },
      accepted_agent_ids: ["atlas"],
    }));
    render(<ConversationWorkspace card={card} />);
    await screen.findByText(historicalMessage.content);
    const started = { id: "start", type: "run_started", run_id: "run-1", agent_id: "atlas", conversation_id: card.id,
      session_id: session.id, timestamp: historicalMessage.created_at, payload: { run_id: "run-1" } };
    act(() => useWorldStore.setState({ events: [started] }));
    expect(screen.getByLabelText("Atlas is responding")).toBeTruthy();
    act(() => useWorldStore.setState({ events: [{ ...started, id: "cancel", type: "run_cancelled" }, started] }));
    expect(screen.queryByLabelText("Atlas is responding")).toBeNull();

    const content = "npm install -g @dptech-corp/bohr-cli@latest";
    fireEvent.change(screen.getByLabelText("Conversation message"), { target: { value: content } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(send).toHaveBeenCalledWith(card.id, session.id,
      expect.objectContaining({ content, mention_agent_ids: ["atlas"] })));
    await waitFor(() => expect(screen.queryByText("Sending...")).toBeNull());
  });

  it("uploads and sends an attachment without text, then previews its image", async () => {
    const attachment = { version_id: 'version-1', path: 'plot.png', name: 'plot.png', size_bytes: 12, media_type: 'image/png' };
    vi.spyOn(worldApi, 'uploadConversationAttachment').mockResolvedValue(attachment);
    vi.spyOn(worldApi, 'postConversationMessage').mockImplementation(async (_conversation, _session, input) => ({
      message: { ...historicalMessage, id: input.message_id!, content: '', attachments: [attachment] }, accepted_agent_ids: [],
    }));
    render(<ConversationWorkspace card={card} />);
    await screen.findByText(historicalMessage.content);
    fireEvent.change(screen.getByLabelText('Attach files', { selector: 'input' }), { target: { files: [new File(['image'], 'plot.png', { type: 'image/png' })] } });
    await screen.findByRole('button', { name: 'Remove attachment plot.png' });
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }));
    await waitFor(() => expect(worldApi.postConversationMessage).toHaveBeenCalledWith(card.id, session.id,
      expect.objectContaining({ content: '', attachments: [{ version_id: 'version-1', path: 'plot.png' }] })));
    fireEvent.click(await screen.findByRole('button', { name: 'Preview plot.png' }));
    expect(screen.getByRole('dialog', { name: 'Preview plot.png' })).toBeTruthy();
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it("does not put an in-flight upload into a different session", async () => {
    const second = { ...session, id: 'session-2', title: 'Second' };
    vi.mocked(worldApi.getConversation).mockResolvedValue({ conversation_id: card.id, sessions: [session, second], agents: [] });
    let finish!: (value: { version_id: string; path: string; name: string; size_bytes: number; media_type: string }) => void;
    vi.spyOn(worldApi, 'uploadConversationAttachment').mockReturnValue(new Promise((resolve) => { finish = resolve; }));
    render(<ConversationWorkspace card={card} />);
    await screen.findByText(historicalMessage.content);
    fireEvent.change(screen.getByLabelText('Attach files', { selector: 'input' }), { target: { files: [new File(['private'], 'private.txt')] } });
    fireEvent.click(screen.getByRole('button', { name: 'Switch group: General' }));
    fireEvent.click(screen.getByRole('button', { name: 'Second' }));
    await act(async () => finish({ version_id: 'private', path: 'private.txt', name: 'private.txt', size_bytes: 7, media_type: 'text/plain' }));
    expect(screen.queryByRole('button', { name: 'Remove attachment private.txt' })).toBeNull();
    act(() => useConversationView.getState().selectSession(card.id, session.id));
    expect(await screen.findByRole('button', { name: 'Remove attachment private.txt' })).toBeTruthy();
  });

  it('drops attachments anywhere in the thread without submitting and ignores ordinary text drags', async () => {
    const upload = vi.spyOn(worldApi, 'uploadConversationAttachment').mockImplementation(async (_card, _session, file) => ({
      version_id: file.name, path: file.name, name: file.name, size_bytes: file.size, media_type: 'text/plain',
    }));
    const send = vi.spyOn(worldApi, 'postConversationMessage');
    render(<ConversationWorkspace card={card} />);
    await screen.findByText(historicalMessage.content);
    const thread = screen.getByLabelText('Conversation message').closest('main')!;
    fireEvent.drop(thread, { dataTransfer: { types: ['text/plain'], files: [] } });
    expect(upload).not.toHaveBeenCalled();
    const file = new File(['notes'], 'notes.txt');
    fireEvent.dragEnter(thread, { dataTransfer: { types: ['Files'], files: [file] } });
    expect(screen.getByText('Drop files to attach to this conversation')).toBeTruthy();
    fireEvent.drop(thread, { dataTransfer: { types: ['Files'], files: [file] } });
    expect(await screen.findByRole('button', { name: 'Remove attachment notes.txt' })).toBeTruthy();
    expect(upload).toHaveBeenCalledWith(card.id, session.id, file, expect.objectContaining({ signal: expect.any(AbortSignal), onProgress: expect.any(Function) }));
    expect(send).not.toHaveBeenCalled();
  });

  it('accepts a spreadsheet larger than the former 64 MiB limit', async () => {
    const file = new File(['workbook'], 'large.xlsx');
    Object.defineProperty(file, 'size', { value: 135382831 });
    const upload = vi.spyOn(worldApi, 'uploadConversationAttachment').mockResolvedValue({
      version_id: 'large', path: file.name, name: file.name, size_bytes: file.size, media_type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    });
    render(<ConversationWorkspace card={card} />);
    await screen.findByText(historicalMessage.content);
    fireEvent.change(screen.getByLabelText('Attach files', { selector: 'input' }), { target: { files: [file] } });
    expect(await screen.findByRole('button', { name: 'Remove attachment large.xlsx' })).toBeTruthy();
    expect(upload).toHaveBeenCalledWith(card.id, session.id, file, expect.any(Object));
  });

  it('shows oversized-file errors inside the composer and clears them after a valid upload', async () => {
    const file = new File(['workbook'], 'oversized.xlsx');
    Object.defineProperty(file, 'size', { value: 512 * 1024 * 1024 + 1 });
    const upload = vi.spyOn(worldApi, 'uploadConversationAttachment').mockResolvedValue({
      version_id: 'ok', path: 'ok.txt', name: 'ok.txt', size_bytes: 2, media_type: 'text/plain',
    });
    render(<ConversationWorkspace card={card} />);
    await screen.findByText(historicalMessage.content);
    const input = screen.getByLabelText('Attach files', { selector: 'input' });
    fireEvent.change(input, { target: { files: [file] } });
    const error = await screen.findByRole('alert');
    expect(error.closest('.workspace-composer')).toBeTruthy();
    expect(error.textContent).toContain('512 MiB');
    expect(error.textContent).toContain('oversized.xlsx');
    expect(upload).not.toHaveBeenCalled();
    fireEvent.change(input, { target: { files: [new File(['ok'], 'ok.txt')] } });
    await screen.findByRole('button', { name: 'Remove attachment ok.txt' });
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('continues a batch after a failed attachment and prevents simultaneous duplicate intake', async () => {
    let finish!: () => void;
    const upload = vi.spyOn(worldApi, 'uploadConversationAttachment')
      .mockImplementationOnce(() => new Promise((_resolve, reject) => { finish = () => reject(new Error('Upload interrupted')); }))
      .mockResolvedValue({ version_id: 'ok', path: 'ok.txt', name: 'ok.txt', size_bytes: 2, media_type: 'text/plain' });
    render(<ConversationWorkspace card={card} />);
    await screen.findByText(historicalMessage.content);
    const target = screen.getByLabelText('Conversation message');
    const dataTransfer = { types: ['Files'], files: [new File(['bad'], 'bad.txt'), new File(['ok'], 'ok.txt')] };
    fireEvent.drop(target, { dataTransfer });
    fireEvent.drop(target, { dataTransfer });
    await waitFor(() => expect(upload).toHaveBeenCalledTimes(1));
    await act(async () => finish());
    await screen.findByRole('button', { name: 'Remove attachment ok.txt' });
    expect(upload).toHaveBeenCalledTimes(2);
    expect(screen.getByRole('alert').textContent).toContain('Upload interrupted');
    expect(screen.getByRole('button', { name: 'Retry bad.txt' })).toBeTruthy();
  });

  it("loads persisted history while the WebSocket is offline", async () => {
    render(<ConversationWorkspace card={card} />);

    expect(await screen.findByText(historicalMessage.content)).toBeTruthy();
    expect(worldApi.getConversation).toHaveBeenCalledWith(card.id);
    expect(worldApi.getConversationTimeline).toHaveBeenCalledWith(
      card.id,
      session.id,
      {},
    );
  });

  it("refreshes the authoritative snapshot when the socket reconnects", async () => {
    render(<ConversationWorkspace card={card} />);
    await screen.findByText(historicalMessage.content);
    const initialSummaryCalls = vi.mocked(worldApi.getConversation).mock.calls.length;
    const initialMessageCalls = vi.mocked(worldApi.getConversationTimeline).mock.calls.length;

    useWorldStore.getState().setSocketState("live");

    await waitFor(() => {
      expect(worldApi.getConversation).toHaveBeenCalledTimes(initialSummaryCalls + 1);
      expect(worldApi.getConversationTimeline).toHaveBeenCalledTimes(initialMessageCalls + 1);
    });
  });

  it("restores the work log before its final reply with durable tool details collapsed", async () => {
    const archive = vi.spyOn(worldApi, 'getRunActivity').mockResolvedValue({ items: [
      { id: 'read', type: 'tool_completed', name: 'read_file', activity_id: 'read' },
    ], total: 1, next_offset: null });
    const final: ConversationMessage = {
      ...historicalMessage, id: "final", sequence: 2, sender_kind: "agent",
      sender_name: "Atlas", run_id: "run-1", content: "Final answer",
    };
    vi.mocked(worldApi.getConversationTimeline).mockResolvedValue({
      items: [historicalMessage, final], has_before: false, has_after: false,
      run_summaries: {
        "run-1": {
          run_id: "run-1", agent_id: "atlas", status: "succeeded",
          final_message_id: "final",
          tool_count: 1, tool_trace: [{ type: "tool_started", name: "read_file" }],
        },
      },
    });
    render(<ConversationWorkspace card={card} />);
    await screen.findByText("Final answer");
    expect(screen.queryByText("Checking the file")).toBeNull();
    expect(archive).not.toHaveBeenCalled();
    const disclosure = screen.getByText('Work log').closest('details')!;
    const finalArticle = screen.getByText('Final answer').closest('article')!;
    expect(disclosure.compareDocumentPosition(finalArticle) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    act(() => { disclosure.open = true; fireEvent(disclosure, new Event('toggle')); });
    expect(await screen.findByText("read_file")).toBeTruthy();
    expect(disclosure.compareDocumentPosition(finalArticle) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it('restores an Agent-delivered file outside the collapsed work log', async () => {
    const delivered: ConversationMessage = { ...historicalMessage, id: 'delivered', sequence: 2,
      sender_kind: 'agent', sender_name: 'Atlas', run_id: 'run-files', content: '',
      attachments: [{ version_id: 'report-v1', path: 'report.csv', name: 'report.csv', size_bytes: 42, media_type: 'text/csv' }] };
    const narration: ConversationMessage = { ...delivered, id: 'checking', sequence: 3, attachments: [], content: 'Checking the report' };
    const final: ConversationMessage = { ...narration, id: 'final-files', sequence: 4, content: 'Report is ready', is_final: true };
    vi.mocked(worldApi.getConversationTimeline).mockResolvedValue({
      items: [historicalMessage, delivered, narration, final], has_before: false, has_after: false,
      run_summaries: { 'run-files': { run_id: 'run-files', agent_id: 'atlas', status: 'succeeded',
        final_message_id: final.id, tool_count: 1, tool_trace: [] } },
    });
    const archive = vi.spyOn(worldApi, 'getRunActivity');
    render(<ConversationWorkspace card={card} />);
    await screen.findByText(final.content);
    const download = screen.getByRole('link', { name: 'Download report.csv' });
    expect(download.closest('details')).toBeNull();
    expect(screen.getByRole('button', { name: 'Open report.csv' })).toBeTruthy();
    expect(screen.getByText('Work log').closest('details')?.open).toBe(false);
    expect(screen.queryByText(narration.content)).toBeNull();
    expect(archive).not.toHaveBeenCalled();
  });

  it('shows a failed Run notice once after its replies without blaming model settings', async () => {
    const replies: ConversationMessage[] = [
      { ...historicalMessage, id: 'progress-1', sequence: 2, run_id: 'failed-run', sender_kind: 'agent', content: 'Reading materials' },
      { ...historicalMessage, id: 'progress-2', sequence: 3, run_id: 'failed-run', sender_kind: 'agent', content: 'Creating a graph' },
      { ...historicalMessage, id: 'failure', sequence: 4, run_id: 'failed-run', sender_kind: 'system',
        content: 'Tool arguments remained invalid after 5 model request attempts.' },
    ];
    vi.mocked(worldApi.getConversationTimeline).mockResolvedValue({
      items: [historicalMessage, ...replies], has_before: false, has_after: false,
      run_summaries: { 'failed-run': { run_id: 'failed-run', agent_id: 'atlas', status: 'failed', tool_count: 0, tool_trace: [] } },
    });
    const view = render(<ConversationWorkspace card={card} />);
    await screen.findByText(replies[2].content);
    expect(view.container.querySelectorAll('.conversation-recovery')).toHaveLength(1);
    expect(screen.getByText(replies[2].content).closest('article')?.querySelector('.conversation-recovery')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Check model settings' })).toBeNull();
  });

  it('keeps safe continuation and uncertain-write receipts on the single interruption notice', async () => {
    const reply: ConversationMessage = { ...historicalMessage, id: 'interrupted', sequence: 2, run_id: 'interrupted-run',
      sender_kind: 'agent', content: 'Checking saved work' };
    vi.mocked(worldApi.getConversationTimeline).mockResolvedValue({
      items: [historicalMessage, reply], has_before: false, has_after: false,
      run_summaries: { 'interrupted-run': { run_id: 'interrupted-run', agent_id: 'atlas', status: 'interrupted',
        tool_count: 1, tool_trace: [], recovery_kind: 'model_stream_interrupted', recovery_classification: 'reconcile_required',
        confirmed_tool_count: 1, recovery_receipts: [{ capability_kind: 'sandbox', target_id: 'saved-file', state: 'started', read_only: false }] } },
    });
    render(<ConversationWorkspace card={card} />);
    await screen.findByText(reply.content);
    expect(screen.getByText(/At least one write has an unconfirmed outcome/)).toBeTruthy();
    expect(screen.getByText(/saved-file/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Review safe continuation' }));
    expect((screen.getByLabelText('Conversation message') as HTMLTextAreaElement).value).toContain('Do not repeat a completed or uncertain side effect');
  });

  it("creates independent sessions within the selected group and renames them", async () => {
    vi.mocked(worldApi.getConversation).mockResolvedValue({ conversation_id: card.id,
      sessions: [{ ...session, group_id: "group-1", group_title: "Research" }], agents: [] });
    const created = { ...session, id: "session-2", title: "New session", group_id: "group-1", group_title: "Research" };
    vi.spyOn(worldApi, "createConversationSession").mockResolvedValue(created);
    vi.spyOn(worldApi, "renameConversationSession").mockResolvedValue({ ...created, title: "Design review" });
    render(<ConversationWorkspace card={card} />);
    await screen.findByText("Research");
    fireEvent.click(screen.getByRole("button", { name: "New session" }));
    await waitFor(() => expect(worldApi.createConversationSession).toHaveBeenCalledWith(card.id,
      expect.objectContaining({ group_id: "group-1", title: "New session" })));
    fireEvent.click(screen.getByLabelText("Session actions for New session"));
    fireEvent.click(screen.getByRole("button", { name: "Rename session" }));
    fireEvent.change(screen.getByLabelText("Session title"), { target: { value: "Design review" } });
    fireEvent.click(screen.getByRole("button", { name: "Save name" }));
    await waitFor(() => expect(worldApi.renameConversationSession).toHaveBeenCalledWith(card.id, "session-2", "Design review"));
  });
  it("shows a bubble before send and naming finish, reconciles its ID, and preserves the next draft", async () => {
    let finish!: (result: { message: ConversationMessage; accepted_agent_ids: string[] }) => void;
    const send = vi.spyOn(worldApi, "postConversationMessage").mockImplementation(() => new Promise((resolve) => { finish = resolve; }));
    render(<ConversationWorkspace card={card} />);
    await screen.findByText(historicalMessage.content);
    fireEvent.change(screen.getByLabelText("Conversation message"), { target: { value: "Immediate bubble" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    expect(screen.getByText("Immediate bubble")).toBeTruthy();
    expect(screen.getByText("Sending...")).toBeTruthy();
    expect((screen.getByLabelText("Conversation message") as HTMLTextAreaElement).value).toBe("");
    fireEvent.change(screen.getByLabelText("Conversation message"), { target: { value: "Next draft" } });
    const saved: ConversationMessage = { ...historicalMessage, id: send.mock.calls[0][2].message_id!, content: "Immediate bubble", sequence: 2 };
    vi.mocked(worldApi.getConversationTimeline).mockResolvedValue({ items: [historicalMessage, saved], has_before: false, has_after: false });
    // The durable notification can arrive before the POST response.
    act(() => useWorldStore.setState({ events: [{ id: "saved", type: "conversation_message", conversation_id: card.id, session_id: session.id, timestamp: saved.created_at, payload: { message: saved } }] }));
    await waitFor(() => expect(screen.queryByText("Sending...")).toBeNull());
    await act(async () => finish({ message: saved, accepted_agent_ids: [] }));
    expect(screen.getAllByText("Immediate bubble")).toHaveLength(1);
    expect((screen.getByLabelText("Conversation message") as HTMLTextAreaElement).value).toBe("Next draft");
  });

  it("keeps the text with an unconfirmed status when sending fails", async () => {
    vi.spyOn(worldApi, "postConversationMessage").mockRejectedValue(new Error("Offline"));
    render(<ConversationWorkspace card={card} />);
    await screen.findByText(historicalMessage.content);
    fireEvent.change(screen.getByLabelText("Conversation message"), { target: { value: "Keep my text" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    expect(await screen.findByText("Send not confirmed. Your text is kept here.")).toBeTruthy();
    expect(screen.getByText("Keep my text")).toBeTruthy();
  });

  it('shows the stop cleanup failure and lets the user send the retained text after recovery', async () => {
    const send = vi.spyOn(worldApi, 'postConversationMessage').mockRejectedValueOnce(new Error('Agent admission is closed until its pending Run cleanup is resolved'));
    send.mockImplementationOnce(async (_id, _session, request) => ({
      message: { ...historicalMessage, id: request.message_id!, content: request.content }, accepted_agent_ids: [],
    }));
    render(<ConversationWorkspace card={card} />);
    await screen.findByText(historicalMessage.content);
    fireEvent.change(screen.getByLabelText('Conversation message'), { target: { value: 'Continue after Stop' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }));
    expect(await screen.findByText('Agent admission is closed until its pending Run cleanup is resolved')).toBeTruthy();
    fireEvent.change(screen.getByLabelText('Conversation message'), { target: { value: 'Keep the next draft' } });
    expect((screen.getByRole('button', { name: 'Copy back to composer' }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.change(screen.getByLabelText('Conversation message'), { target: { value: '' } });
    fireEvent.click(screen.getByRole('button', { name: 'Copy back to composer' }));
    expect((screen.getByLabelText('Conversation message') as HTMLTextAreaElement).value).toBe('Continue after Stop');
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }));
    await waitFor(() => expect(send).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.queryByText('Sending...')).toBeNull());
    expect(screen.queryByText('Send not confirmed. Your text is kept here.')).toBeNull();
    expect(screen.getAllByText('Continue after Stop')).toHaveLength(1);
  });

});
