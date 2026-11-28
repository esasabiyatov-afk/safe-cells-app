"use strict";

// Server version only: after the program on the server was restarted, the
// page holds a token that no longer exists. The server marks such answers,
// and the page simply reloads so the employee picks their name again.
(() => {
  if (document.body.dataset.serverMode !== "true") return;
  const originalFetch = window.fetch.bind(window);
  let reloading = false;

  window.fetch = async (...args) => {
    const response = await originalFetch(...args);
    if (response.headers.get("X-Safe-Cells-Reload-Required") === "1" && !reloading) {
      reloading = true;
      window.location.reload();
    }
    return response;
  };
})();
