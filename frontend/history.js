// frontend/history.js
(function () {
  "use strict";

  var STORAGE_KEY = "equipment_chats_v1";
  var VERSION = 1;
  var MAX_CONVERSATIONS = 40;
  var root = typeof window !== "undefined" ? window : globalThis;

  function emptyState() {
    return { version: VERSION, activeId: null, conversations: [] };
  }

  function isFiniteNumber(value) {
    return typeof value === "number" && Number.isFinite(value);
  }

  function isPlainObject(value) {
    return !!value && typeof value === "object" && !Array.isArray(value);
  }

  function isNonEmptyString(value) {
    return typeof value === "string" && value.trim() !== "";
  }

  function normalizeRole(role) {
    return role === "user" || role === "assistant" ? role : null;
  }

  function normalizeMessage(raw) {
    if (!isPlainObject(raw) || !isNonEmptyString(raw.id)) return null;
    var role = normalizeRole(raw.role);
    if (!role) return null;

    if (role === "user") {
      if (typeof raw.text !== "string") return null;
      return { id: raw.id, role: role, text: raw.text };
    }

    if (typeof raw.question !== "string") return null;
    var message = {
      id: raw.id,
      role: "assistant",
      question: raw.question
    };
    if (raw.code !== undefined && raw.code !== null) message.code = raw.code;
    if (raw.response !== undefined) message.response = raw.response;
    if (raw.pending === true) {
      message.pending = false;
      message.error = "上次请求未完成，请重新提问。";
      return message;
    }
    if (raw.pending === false || raw.pending !== undefined) message.pending = false;
    if (raw.generating === true) {
      message.generating = false;
    } else if (raw.generating === false || raw.generating !== undefined) {
      message.generating = false;
    }
    if (raw.error !== undefined) message.error = raw.error === null ? null : raw.error;
    return message;
  }

  function normalizeConversation(raw) {
    if (!isPlainObject(raw) || !isNonEmptyString(raw.id)) return null;
    var rawMessages = Array.isArray(raw.messages) ? raw.messages : [];
    var messages = [];
    for (var i = 0; i < rawMessages.length; i++) {
      var message = normalizeMessage(rawMessages[i]);
      if (message) messages.push(message);
    }
    if (!messages.length) return null;

    var now = Date.now();
    var createdAt = isFiniteNumber(raw.createdAt) ? raw.createdAt : now;
    var updatedAt = isFiniteNumber(raw.updatedAt) ? raw.updatedAt : createdAt;
    var title = isNonEmptyString(raw.title) ? raw.title.trim() : "新对话";

    return {
      id: raw.id,
      title: title,
      createdAt: createdAt,
      updatedAt: updatedAt,
      messages: messages
    };
  }

  function sortByUpdatedDesc(list) {
    list.sort(function (a, b) {
      return b.updatedAt - a.updatedAt;
    });
    return list;
  }

  function normalizeState(raw) {
    if (!isPlainObject(raw) || raw.version !== VERSION) return emptyState();
    var rawConversations = Array.isArray(raw.conversations) ? raw.conversations : [];
    var conversations = [];
    for (var i = 0; i < rawConversations.length; i++) {
      var conversation = normalizeConversation(rawConversations[i]);
      if (conversation) conversations.push(conversation);
    }
    sortByUpdatedDesc(conversations);
    if (conversations.length > MAX_CONVERSATIONS) {
      conversations = conversations.slice(0, MAX_CONVERSATIONS);
    }
    var activeId = typeof raw.activeId === "string" ? raw.activeId : null;
    var activeExists = false;
    for (var j = 0; j < conversations.length; j++) {
      if (conversations[j].id === activeId) {
        activeExists = true;
        break;
      }
    }
    return {
      version: VERSION,
      activeId: activeExists ? activeId : null,
      conversations: conversations
    };
  }

  function load() {
    try {
      if (typeof root.localStorage === "undefined" || root.localStorage === null) {
        return emptyState();
      }
      var rawText = root.localStorage.getItem(STORAGE_KEY);
      if (!rawText) return emptyState();
      var parsed = JSON.parse(rawText);
      return normalizeState(parsed);
    } catch (_error) {
      return emptyState();
    }
  }

  function buildPayload(state) {
    var activeId = typeof state.activeId === "string" ? state.activeId : null;
    var conversations = Array.isArray(state.conversations)
      ? state.conversations
      : [];
    return { version: VERSION, activeId: activeId, conversations: conversations };
  }

  function save(state) {
    try {
      if (typeof root.localStorage === "undefined" || root.localStorage === null) {
        return false;
      }
      if (!isPlainObject(state)) return false;
      var payload = buildPayload(state);
      var list = Array.isArray(payload.conversations)
        ? payload.conversations.slice()
        : [];
      list.sort(function (a, b) {
        var at = isFiniteNumber(a && a.updatedAt) ? a.updatedAt : 0;
        var bt = isFiniteNumber(b && b.updatedAt) ? b.updatedAt : 0;
        return at - bt;
      });
      if (list.length > MAX_CONVERSATIONS) {
        list = list.slice(list.length - MAX_CONVERSATIONS);
      }
      var activeId = payload.activeId;
      while (true) {
        try {
          var candidate = {
            version: VERSION,
            activeId: activeId,
            conversations: list
          };
          root.localStorage.setItem(STORAGE_KEY, JSON.stringify(candidate));
          return true;
        } catch (_writeError) {
          if (!list.length) return false;
          var index = -1;
          for (var i = 0; i < list.length; i++) {
            if (!list[i] || list[i].id !== activeId) {
              index = i;
              break;
            }
          }
          if (index === -1) return false;
          list.splice(index, 1);
        }
      }
    } catch (_error) {
      return false;
    }
  }

  function newId(prefix) {
    var safePrefix =
      typeof prefix === "string" && prefix.replace(/\s+/g, "") !== ""
        ? prefix.replace(/[\s"']+/g, "")
        : "id";
    var unique;
    if (
      typeof root.crypto !== "undefined" &&
      root.crypto &&
      typeof root.crypto.randomUUID === "function"
    ) {
      try {
        unique = root.crypto.randomUUID();
      } catch (_error) {
        unique = null;
      }
    }
    if (!unique) {
      var stamp = Date.now().toString(36);
      var rand = Math.random().toString(36).slice(2, 10) || "0";
      unique = stamp + "-" + rand;
    }
    return safePrefix + "_" + unique;
  }

  function create(state, title) {
    if (!isPlainObject(state)) return null;
    if (!Array.isArray(state.conversations)) state.conversations = [];
    var now = Date.now();
    var cleanTitle = typeof title === "string" ? title.trim() : "";
    var conversation = {
      id: newId("c"),
      title: cleanTitle || "新对话",
      createdAt: now,
      updatedAt: now,
      messages: []
    };
    state.conversations.unshift(conversation);
    state.activeId = conversation.id;
    while (state.conversations.length > MAX_CONVERSATIONS) {
      var removeIndex = -1;
      for (var j = 0; j < state.conversations.length; j++) {
        var item = state.conversations[j];
        if (!item || item.id === state.activeId) continue;
        if (
          removeIndex === -1 ||
          item.updatedAt < state.conversations[removeIndex].updatedAt
        ) {
          removeIndex = j;
        }
      }
      if (removeIndex === -1) break;
      state.conversations.splice(removeIndex, 1);
    }
    return conversation;
  }

  function remove(state, id) {
    if (!isPlainObject(state) || !Array.isArray(state.conversations)) return false;
    var index = -1;
    for (var i = 0; i < state.conversations.length; i++) {
      if (state.conversations[i] && state.conversations[i].id === id) {
        index = i;
        break;
      }
    }
    if (index === -1) return false;
    state.conversations.splice(index, 1);
    if (state.activeId === id) {
      var next = state.conversations.length ? state.conversations[0] : null;
      state.activeId = next ? next.id : null;
    }
    return true;
  }

  root.ChatStore = {
    STORAGE_KEY: STORAGE_KEY,
    load: load,
    save: save,
    create: create,
    remove: remove,
    newId: newId
  };
})();
