(function () {
  "use strict";

  var script = document.currentScript;
  if (!script) {
    return;
  }

  var clientId = Number(script.dataset.clientId);
  var allowedOrigin = script.dataset.websiteOrigin;
  var endpoint = new URL("/api/website-events", script.src).href;
  if (
    !Number.isInteger(clientId) ||
    clientId < 1 ||
    !allowedOrigin ||
    window.location.origin !== allowedOrigin
  ) {
    return;
  }

  function record(eventType) {
    var body = JSON.stringify({
      client_id: clientId,
      event_type: eventType,
      page_path: window.location.pathname
    });
    var payload = new Blob([body], { type: "text/plain;charset=UTF-8" });
    if (navigator.sendBeacon && navigator.sendBeacon(endpoint, payload)) {
      return;
    }

    fetch(endpoint, {
      method: "POST",
      mode: "cors",
      credentials: "omit",
      keepalive: true,
      headers: { "Content-Type": "text/plain;charset=UTF-8" },
      body: body
    }).catch(function () {
      console.warn("LocalSignal could not send a website analytics event.");
    });
  }

  function isDirectionsLink(url) {
    return (
      url.hostname === "maps.app.goo.gl" ||
      url.hostname === "maps.google.com" ||
      (url.hostname === "www.google.com" &&
        url.pathname.startsWith("/maps/") &&
        /\/(dir|directions)(\/|$)/i.test(url.pathname))
    );
  }

  record("page_view");
  document.addEventListener("click", function (event) {
    var link = event.target.closest("a[href]");
    if (!link) {
      return;
    }

    var url;
    try {
      url = new URL(link.href, window.location.href);
    } catch {
      return;
    }
    if (url.protocol === "tel:") {
      record("phone_click");
    } else if (
      link.dataset.localsignalEvent === "directions" ||
      isDirectionsLink(url)
    ) {
      record("directions_click");
    } else if (
      (url.protocol === "http:" || url.protocol === "https:") &&
      url.origin !== window.location.origin
    ) {
      record("outbound_click");
    }
  }, true);
}());
