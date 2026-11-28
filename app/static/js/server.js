"use strict";

// Server version only: when the login session has expired, any API request
// returns 401 with a marker header. Send the employee back to the login page
// instead of showing a confusing error.
(() => {
  if (document.body.dataset.serverMode !== "true") return;
  const originalFetch = window.fetch.bind(window);
  let redirecting = false;

  window.fetch = async (...args) => {
    const response = await originalFetch(...args);
    if (
      response.status === 401 &&
      response.headers.get("X-Safe-Cells-Login-Required") === "1" &&
      !redirecting
    ) {
      redirecting = true;
      const next = window.location.pathname + window.location.search;
      window.location.assign("/login?next=" + encodeURIComponent(next));
    }
    return response;
  };
})();
