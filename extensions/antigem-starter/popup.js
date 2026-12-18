(function () {
  const pad = document.getElementById("pad");
  const stats = document.getElementById("stats");
  const status = document.getElementById("status");
  const STORE_KEY = "antigem_pad_text";

  function updateStats() {
    const val = pad.value || "";
    const words = val.trim() ? val.trim().split(/\s+/).length : 0;
    stats.textContent = `${val.length} chars · ${words} words`;
  }

  function saveText() {
    const val = pad.value || "";
    updateStats();
    try { localStorage.setItem(STORE_KEY, val); } catch (_) {}
    if (typeof chrome !== "undefined" && chrome.storage && chrome.storage.local) {
      chrome.storage.local.set({ [STORE_KEY]: val }, () => {
        status.textContent = "SAVED";
      });
    } else {
      status.textContent = "SAVED";
    }
  }

  function loadText() {
    if (typeof chrome !== "undefined" && chrome.storage && chrome.storage.local) {
      chrome.storage.local.get([STORE_KEY], (res) => {
        if (res && res[STORE_KEY]) {
          pad.value = res[STORE_KEY];
        } else {
          try { pad.value = localStorage.getItem(STORE_KEY) || ""; } catch (_) {}
        }
        updateStats();
      });
    } else {
      try { pad.value = localStorage.getItem(STORE_KEY) || ""; } catch (_) {}
      updateStats();
    }
  }

  pad.addEventListener("input", saveText);
  document.getElementById("open-gemini").addEventListener("click", () => {
    window.open("https://gemini.google.com/", "_blank", "noopener");
  });
  document.getElementById("open-aistudio").addEventListener("click", () => {
    window.open("https://aistudio.google.com/", "_blank", "noopener");
  });
  document.getElementById("tpl-code").addEventListener("click", () => {
    pad.value = "Analyze the root cause cleanly, explain the fix briefly, and apply minimal verified edits:\n\n";
    saveText();
    pad.focus();
  });
  document.getElementById("tpl-summary").addEventListener("click", () => {
    pad.value = "Summarize the key points concisely with action items:\n\n";
    saveText();
    pad.focus();
  });
  document.getElementById("copy-btn").addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(pad.value || "");
      status.textContent = "COPIED";
    } catch (_) {
      status.textContent = "COPY MANUAL";
    }
  });
  document.getElementById("clear-btn").addEventListener("click", () => {
    pad.value = "";
    saveText();
  });

  loadText();
})();
