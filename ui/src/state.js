const $ = (id) => document.getElementById(id);
const state = {
  devices: [], active: null, session: null, generation: 0, cwdRequest: 0,
  connecting: false, shellToken: null, rawLine: "", cwd: "~", files: [],
  shellTimer: null, polling: false, shellWriteQueue: Promise.resolve(),
  pendingCredentials: new Map(), dragPath: null, firstRunPrompted: false,
  view: "terminal", terminalFocus: false, imeComposing: false, imeCommit: null, imeLastCommit: null, imePendingCommit: "",
  proxy: { active: false, status: "stopped", proxy_id: null, error: null },
  // Each open device owns an independent terminal/file/proxy/session workspace.  The
  // top-level fields above remain aliases for the currently visible tab, which keeps the
  // established single-terminal handlers simple and backwards compatible.
  workspaces: new Map(), activeWorkspace: null, selectedIds: new Set(),
  // null follows the terminal. An empty string clears focus on an unbound desktop.
  desktopFocus: null,
  selectionApiSupported: null, selectionSyncTimer: null, selectionSequence: 0, selectionDirty: false, selectionWriteEpoch: 0, batchConnecting: false,
  // Native browser selection is used for terminal copy/paste.  Keep the hidden IME sink
  // out of the pointer path and temporarily freeze DOM replacement while a drag selection
  // is in progress; otherwise a PTY poll can replace the live row underneath the mouse.
  terminalSelectionActive: false, terminalSelectionMoved: false, terminalSelectionPointerId: null,
  terminalSelectionRenderPending: false, terminalContextSnapshot: null, terminalContextGesture: false, terminalContextMenuOpen: false,
};
function text(value) { return value == null ? "" : String(value); }

export { $, state, text };
