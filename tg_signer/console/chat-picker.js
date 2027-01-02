import { msg, join, setText, errorMessage, displayDate } from "./i18n.js";

function chatTitle(chat) {
  return chat.title || [chat.first_name, chat.last_name].filter(Boolean).join(" ");
}

function chatLabel(chat) {
  return [chatTitle(chat), chat.username && "@" + chat.username, chat.id].filter(Boolean).join(" · ");
}

const CHAT_TYPES = {
  PRIVATE: msg("privateChat"), BOT: msg("bot"), GROUP: msg("group"), SUPERGROUP: msg("supergroup"),
  FORUM: msg("forum"), CHANNEL: msg("channel"), DIRECT: msg("direct"),
};

function cachedChats(api, account) {
  return api("/api/v1/chats?" + new URLSearchParams({ account }));
}

export function createRecentChatsDialog({ $, api, element }) {
  const dialog = $("#recent-chats-dialog");
  const search = $("#recent-chats-search");
  const refresh = $("#recent-chats-refresh");
  const status = $("#recent-chats-status");
  const list = $("#recent-chats-list");
  let current;

  function filter() {
    const { chats, updated_at } = current;
    const query = search.value.trim().toLowerCase();
    const matches = chats.filter((chat) => chatLabel(chat).toLowerCase().includes(query));
    list.replaceChildren(...matches.map((chat) => {
      const type = chat.is_forum ? "FORUM" : String(chat.type).split(".").pop().toUpperCase();
      return element("li", {},
        element("div", {},
          element("strong", {}, chatTitle(chat) || msg("untitledChat")),
          element("small", {}, [chat.username && "@" + chat.username, "ID " + chat.id].filter(Boolean).join(" · "))),
        element("span", {}, CHAT_TYPES[type] || msg("chat")));
    }));
    const summary = matches.length ? msg("chatsFound", matches.length)
      : chats.length ? msg("noMatches") : msg("noRecent");
    setText(status, updated_at
      ? join([summary, msg("lastUpdated", displayDate(updated_at))], " · ")
      : summary);
  }

  search.oninput = filter;
  $(".dialog-close", dialog).onclick = () => dialog.close();
  dialog.onclose = () => {
    current = null;
    list.replaceChildren();
    search.value = "";
  };
  return (account) => {
    let pending;

    async function read(force) {
      if (!force) {
        const cached = await cachedChats(api, account);
        if (cached.updated_at) return cached;
      }
      const chats = await api("/api/v1/chats/refresh", { method: "POST", body: { account } });
      const saved = await cachedChats(api, account);
      return saved.updated_at ? saved : { chats };
    }

    async function load(force) {
      const view = current;
      refresh.disabled = search.readOnly = true;
      setText(status, force ? msg("fetchRecent") : msg("loadingRecent"));
      try {
        pending ??= read(force).finally(() => { pending = null; });
        const snapshot = await pending;
        if (current !== view) return;
        Object.assign(view, snapshot);
        filter();
      } catch (error) {
        if (current !== view) return;
        if (error.status === 401) dialog.close();
        setText(status, msg("fetchFailed", errorMessage(error)));
      } finally {
        if (current === view) {
          refresh.disabled = false;
          search.readOnly = !view.chats.length;
        }
      }
    }

    return () => {
      current = { chats: [] };
      setText($("#recent-chats-title"), join([account, msg("recentChats")], " · "));
      refresh.onclick = () => load(true);
      dialog.showModal();
      load(false);
    };
  };
}

export function createChatPicker({ $, api, element, populateAccounts, folderOptions }) {
  const dialog = $("#chat-dialog");
  const account = $("#chat-account");
  const source = $("#chat-source");
  const search = $("#chat-search");
  const list = $("#chat-list");
  const bulk = $("#chat-bulk");
  const selectAll = $("#chat-select-all");
  const selectedCount = $("#chat-selected");
  const checkList = $("#chat-check-list");
  const topics = $("#chat-topic");
  const status = $("#chat-status");
  const submit = $("#choose-chat");
  const refresh = $("#refresh-chats");
  const folders = $("#refresh-chat-folders");
  let chats = [];
  let selected;
  let picked = new Map();
  let visible = [];
  let multiple = false;
  let initialSelected = [];
  let onPick, withTopics;
  let request = 0;

  function chatKey(chat) {
    return "id:" + String(chat.id);
  }

  function valueKey(value) {
    const text = String(value).trim();
    if (/^-?\d+$/.test(text)) return "id:" + text;
    if (text.startsWith("@")) return "name:" + text.toLowerCase();
    return "raw:" + text.toLowerCase();
  }

  function matchesValue(chat, value) {
    const text = String(value).trim();
    if (!text) return false;
    if (String(chat.id) === text) return true;
    return Boolean(chat.username && ("@" + chat.username).toLowerCase() === text.toLowerCase());
  }

  function resetSelection() {
    selected = null;
    picked = new Map();
    visible = [];
    submit.disabled = true;
    topics.replaceChildren(element("option", { value: "" }, msg("noTopic")));
    $("#topic-field").hidden = true;
    setText(selectedCount, msg("selectedCount", 0));
    checkList.replaceChildren();
  }

  function configureMode() {
    bulk.hidden = !multiple;
    checkList.hidden = !multiple;
    list.hidden = multiple;
    $("#topic-field").hidden = true;
    setText(selectAll, msg("selectAll"));
    setText(selectedCount, msg("selectedCount", picked.size));
  }

  function seedSelection(values) {
    picked = new Map();
    for (const value of values) {
      const text = String(value).trim();
      if (!text) continue;
      const chat = chats.find((item) => matchesValue(item, text));
      if (chat) picked.set(chatKey(chat), { chat });
      else picked.set(valueKey(text), { value: text });
    }
  }

  function remapSelection() {
    const next = new Map();
    for (const item of picked.values()) {
      if (item.chat) {
        const chat = chats.find((candidate) => String(candidate.id) === String(item.chat.id));
        next.set(chatKey(chat || item.chat), { chat: chat || item.chat });
        continue;
      }
      const chat = chats.find((candidate) => matchesValue(candidate, item.value));
      next.set(chat ? chatKey(chat) : valueKey(item.value), chat ? { chat } : { value: item.value });
    }
    picked = next;
  }

  function updateMulti() {
    const all = visible.length > 0 && visible.every((item) => picked.has(item.key));
    selectAll.disabled = !visible.length;
    setText(selectAll, all ? msg("clearSelection") : msg("selectAll"));
    setText(selectedCount, msg("selectedCount", picked.size));
    submit.disabled = !picked.size;
  }

  function renderMulti(query) {
    const queryText = query.toLowerCase();
    const missing = [...picked.values()]
      .filter((item) => {
        const label = item.chat ? chatLabel(item.chat) : item.value;
        const listed = item.chat && chats.some((chat) => String(chat.id) === String(item.chat.id));
        return !listed && (!queryText || label.toLowerCase().includes(queryText));
      })
      .map((item) => ({
        key: item.chat ? chatKey(item.chat) : valueKey(item.value),
        chat: item.chat,
        value: item.value,
        label: item.chat ? chatLabel(item.chat) : item.value,
      }));
    const matched = chats
      .filter((chat) => !queryText || chatLabel(chat).toLowerCase().includes(queryText))
      .map((chat) => ({ key: chatKey(chat), chat, label: chatLabel(chat) }));
    visible = [...missing, ...matched];
    checkList.replaceChildren(...visible.map((item) => {
      const control = element("input", { type: "checkbox" });
      control.checked = picked.has(item.key);
      control.onchange = () => {
        if (control.checked) picked.set(item.key, item.chat ? { chat: item.chat } : { value: item.value });
        else picked.delete(item.key);
        updateMulti();
      };
      return element("label", { className: "chat-check" }, control, element("span", {}, item.label));
    }));
    const summary = visible.length ? msg("chatsFound", visible.length)
      : chats.length ? msg("trySearch") : msg("emptyChatHint");
    setText(status, summary);
    updateMulti();
  }

  function filter() {
    const query = search.value.toLowerCase().trim();
    if (multiple) {
      renderMulti(query);
      return;
    }
    resetSelection();
    const items = chats.map((chat, index) => {
      const text = chatLabel(chat);
      if (text.toLowerCase().includes(query)) return element("option", { value: index }, text);
    }).filter(Boolean);
    list.replaceChildren(...items);
    list.selectedIndex = -1;
    setText(status, items.length ? msg("selectOne", items.length)
      : chats.length ? msg("trySearch")
        : msg("emptyChatHint"));
  }

  async function load({ loadFolders = false, refreshFolders = false, initial = false, clear = false } = {}) {
    const id = ++request;
    const name = account.value;
    const origin = source.value;
    if (!multiple || initial || clear) resetSelection();
    search.value = "";
    if (!multiple) list.replaceChildren();
    checkList.replaceChildren();
    chats = [];
    refresh.disabled = folders.disabled = source.disabled = search.disabled = true;
    if (loadFolders) source.replaceChildren();
    if (!name) {
      setText(status, account.options.length > 1 ? msg("chooseAccount") : msg("signInFirst"));
      return;
    }
    setText(status, msg("loading"));
    try {
      if (loadFolders || refreshFolders) {
        const snapshot = refreshFolders
          ? await api("/api/v1/folders/refresh", { method: "POST", body: { account: name } })
          : await api("/api/v1/folders?" + new URLSearchParams({ account: name }));
        if (id !== request) return;
        source.replaceChildren(element("option", { value: "cache" }, msg("cachedRecent")),
          element("option", { value: "" }, msg("recent50")), ...folderOptions(snapshot.folders));
        if (refreshFolders && [...source.options].some((o) => o.value === origin && !o.disabled)) {
          source.value = origin;
        }
      }
      if (source.value === "cache") {
        const cached = await cachedChats(api, name);
        if (id !== request) return;
        chats = cached.chats;
        if (loadFolders && !cached.updated_at) source.value = "";
      }
      if (source.value !== "cache") {
        setText(status, msg("loadingChats"));
        const result = await api("/api/v1/chats/refresh", {
          method: "POST", body: { account: name, folder: source.value || null },
        });
        if (id !== request) return;
        chats = result;
      }
      if (multiple) {
        if (initial) seedSelection(initialSelected);
        else remapSelection();
      }
      filter();
    } catch (error) {
      if (id === request) setText(status, errorMessage(error));
    } finally {
      if (id === request) refresh.disabled = folders.disabled = source.disabled = search.disabled = false;
    }
  }

  account.onchange = () => load({ loadFolders: true, clear: true });
  source.onchange = () => load();
  folders.onclick = () => load({ refreshFolders: true });
  refresh.onclick = () => {
    if (source.value === "cache") source.value = "";
    load();
  };
  search.oninput = filter;
  selectAll.onclick = () => {
    const all = visible.length > 0 && visible.every((item) => picked.has(item.key));
    for (const item of visible) {
      if (all) picked.delete(item.key);
      else picked.set(item.key, item.chat ? { chat: item.chat } : { value: item.value });
    }
    renderMulti(search.value.toLowerCase().trim());
  };
  list.onchange = async () => {
    if (multiple) return;
    resetSelection();
    const chat = chats[list.value];
    if (!chat) return;
    selected = chat;
    submit.disabled = false;
    status.textContent = "";
    if (!withTopics || (!chat.is_forum && !String(chat.type).toLowerCase().includes("forum"))) return;
    $("#topic-field").hidden = false;
    setText(status, msg("loadTopics"));
    try {
      const query = new URLSearchParams({ account: account.value, chat_id: chat.id, limit: 200 });
      const data = await api("/api/v1/actions/topics?" + query);
      if (selected !== chat) return;
      for (const topic of data.topics) {
        topics.append(element("option", { value: topic.id }, `${topic.name} · ${topic.id}`));
      }
      setText(status, data.topics.length ? "" : msg("noTopics"));
    } catch (error) {
      if (selected === chat) setText(status, errorMessage(error));
    }
  };
  submit.onclick = () => {
    if (multiple) {
      const targets = [...picked.values()].map((item) => item.chat
        ? { chat_id: item.chat.id, name: chatTitle(item.chat), username: item.chat.username || null }
        : { chat_id: /^-?\d+$/.test(item.value) ? Number(item.value) : item.value, name: item.value });
      if (!targets.length) return;
      onPick(targets, { account: account.value, folder: source.value === "cache" ? "" : source.value });
      dialog.close();
      return;
    }
    const target = {
      chat_id: selected.id,
      name: chatTitle(selected),
      message_thread_id: Number(topics.value) || null,
    };
    onPick(target, { account: account.value, folder: source.value === "cache" ? "" : source.value });
    dialog.close();
  };
  $(".dialog-close", dialog).onclick = $("#cancel-chat").onclick = () => dialog.close();
  dialog.onclose = () => { request++; resetSelection(); };

  return async (accounts, previous, callback, options = {}) => {
    multiple = Boolean(options.multiple);
    withTopics = !multiple && (options.topics ?? true);
    initialSelected = Array.isArray(options.selected) ? options.selected : [];
    onPick = callback;
    resetSelection();
    configureMode();
    setText($("#chat-title"), options.title || msg("selectCheckInChat"));
    setText(submit, options.title ? msg("useChat") : msg("addChat"));
    populateAccounts(account, accounts);
    if (accounts.accounts.length === 1) account.value = accounts.accounts[0];
    if (accounts.accounts.includes(previous)) account.value = previous;
    dialog.showModal();
    await load({ loadFolders: true, initial: true });
  };
}
